# Repository Guidelines

Project: **chatmatch** — Flask web app for 40C3 that matches participants into discussion groups of 3–5 by topic + 30-minute time slot. Nickname-only privacy (emails never shown), timezone Europe/Berlin, target 100–200 participants. Product requirements live in `spec.md` (F1–F10); license is AGPL-3.0.

## Architecture & Data Flow

Single-file Flask monolith: **`app.py`** (~1160 lines) plus Jinja templates and static favicons. No services, jobs, or background workers — everything runs synchronously inside the HTTP request.

- `create_app()` (L922) is a factory, but it assigns to **module globals** (`app`, `bootstrap`, `db`, `session`); every function re-declares them with `global db`. There is no import-time app; gunicorn target is `app:create_app()`.
- **Models** (SQLAlchemy 2.0 style, L73–139): `User` (`user_table`), `Topic` (`topic_table`), `Slot` (`slot_table`), `Match` (`match_table`). Plain `int` foreign keys with `UniqueConstraint`s, no ORM relationships. All timestamps are **naive epoch ints** via `datetime.now().timestamp()` — correct only if the host TZ is Europe/Berlin; there is no `zoneinfo`.
- **Data flow on registration** (`index()`, L228): upsert `User` by nickname+email → diff submitted slot checkboxes against existing `Match` rows → insert/cancel/restore `Match` rows → one batched `db.session.commit()` → send confirmation email + run `recalc_topic(topic.id)` in-request → redirect.
- **Matching** (`recalc_topic()`, L482–553): groups = active (non-cancelled) `Match` rows per slot; slots with `start_time <= now` are skipped; when a slot has ≥ `topic.min_users`, existing confirmed members plus FCFS-pending ones up to `max_users` get confirmed and emailed by `send_slot_mail()`. **No overflow/second-group logic** — surplus beyond `max_users` waits indefinitely (spec F4 "new group in next slot" is not implemented). A match can never be unconfirmed once set.
- **Emails**: **dual-part (text + HTML) Jinja templates** in `templates/mail/` — `topic_mail`, `slot_mail`, `group_cancelled_mail` each exist as `.txt` (plain) and `.html` (extends `mail_base.html`). `render_mail(name, **ctx)` (app.py) renders **both parts** and returns `(text, html)`; the dedicated `jinja2.Environment` (`trim_blocks`/`lstrip_blocks`) exposes `get_config`, `shared_css`, and `get_greeting_name` to templates. `get_mail_footer()` supplies the optional footer line; every template includes it under `{% if mail_footer %}`. `send_mail(recipient, subject, body, html_body=None)` builds an `email.message.EmailMessage` with **real RFC 5322 `From`/`To`/`Subject` headers**, `set_content(body)` for UTF-8, and `add_alternative(html_body, subtype="html")` for a `multipart/alternative` message; sends via `SMTP_SSL` + `send_message()` (one connection per recipient). Callers (`send_topic_mail`, `send_slot_mail`, `_notify_group_dissolved`) pass `(user.email, subject, text, html)` and never embed headers. `app.debug` doubles as an email-suppression switch (prints instead of sending) — safe to dev-run locally without configuring SMTP.
- **Self-service (F6)**: `User.magic` is the owner-only token. New users get `new_magic()` (URL-safe base64, no `/`/`+`/`=`); `magic_to_str()` tolerates legacy bytes. Routes (in `create_app()`): `/s/<magic>` (status page), `/s/<magic>/accept`, `/s/<magic>/decline`, `/s/<magic>/calendar.ics`. `self_service_url()` builds the absolute link (external URL when `SERVER_NAME` set, relative `url_for` otherwise, `"/s/<magic>"` fallback) and is embedded in the registration flash, `topic_mail.txt`, and `slot_mail.txt`. Accept confirms the user's pending non-expired matches; decline cancels them, dissolves any group that drops below `topic.min_users` (notifying remaining members via `group_cancelled_mail.txt`), and re-runs `recalc_topic` to return unexpired availabilities to the pool.
- **Calendar (F7)**: `build_ics(topic, slot, nicknames)` renders a minimal VCALENDAR with a fixed Europe/Berlin VTIMEZONE (CET/CEST rules), TZID-bound DTSTART/DTEND, CRLF line endings; served at `/s/<magic>/calendar.ics`.
- **Not implemented relative to spec**: group-failure messaging beyond the below-minimum dissolution notice (F10 is partly covered); `lastuse_time` and most `edit_time` columns are still dead.

## Bootstrap & first run

There is no separate bootstrap step — `create_app()` (L925) **is** the bootstrap, and it runs the same code path on every process start, not just the first. The full block inside `with app.app_context():` (L987–1122):

1. **Optional wipe** — only when `DANGER_DROP_DATABASE` is truthy, `db.drop_all()` runs first.
2. **`db.create_all()`** — SQLAlchemy creates the four tables (`user_table`, `topic_table`, `slot_table`, `match_table`) from the model classes. Idempotent: on an existing database it's a no-op.
3. **Seeding** — the system user, the topic list, and the slot grid are *re-attempted on every startup*:
   - one `User` (`nickname = "system"`, `email = "system"`);
   - one hidden "Default" topic plus six visible relationship topics (`min_users=3`, `max_users=5`) — the hidden "Default" is the topic id 1 that the form's `slots` field validates against (see FIXME at L301–302);
   - **two `Slot` rows per half-hour** (HH:00 and HH:30) for every topic in the database (i.e. for the 7 seeded topics, plus any topic added since), at every 30-minute mark in the hardcoded 40C3 schedule: 27.12.2026 13:00–19:30 (with a special case skipping the 19:30 second half), 28./29.12.2026 11:00–18:30, 30.12.2026 11:00–14:30 — 53 slots per topic.
4. **Idempotency is by exception, not detection.** Each seed block is wrapped in `try: ... except IntegrityError, PendingRollbackError: rollback()`; on a fresh database the inserts succeed, on subsequent starts they hit the unique constraints (`user_table.nickname`, `topic_table.topic`, `slot_table(start_time, topic)`) and the exception is swallowed. There is no "does this already exist?" check.
5. **No migration framework** — schema changes require dropping the database (`DANGER_DROP_DATABASE=1`) or a manual migration; `db.create_all()` only creates missing tables, it does not add columns or indices.

Practical consequences:

- Pointing `DATABASE_URI` at an empty SQLite file (or a fresh directory) is enough for first run — no manual `CREATE TABLE` step.
- Because seeding re-runs on every startup, **topic/slot rows added through the UI are safe** (the seed block only re-inserts the known rows), but **`db.session.rollback()` inside an `except` block is the standard pattern used throughout `app.py`** for this reason.
- The schedule is hardcoded (see `Hardcoded seeds in create_app()` under Code Conventions). For a different event, editing the seed block — and then wiping or pre-seeding the target database — is the intended mechanism.
- The seeded slots fall in the past as of any run after 31.12.2026, which means the seeded database has *zero future slots* and `recalc_topic()` skips them. Until the schedule is updated (or slots are inserted some other way), a fresh bootstrap will form zero groups regardless of registration.

## Key Directories

| Path | Purpose |
| --- | --- |
| `app.py` | Everything: config, models, forms, routes, matching, mail, seeding |
| `templates/` | Jinja2 + bootstrap-flask. `base.html` (theme, flash, GDPR footer), `index.html` (landing + registration form), `self_service.html` (per-user status/confirm/decline/.ics page — also links a calendar subscription). `mail/` holds the **dual-part email templates** (`topic_mail.{txt,html}`, `slot_mail.{txt,html}`, `group_cancelled_mail.{txt,html}`, plus `mail_base.html` for the HTML shell + shared CSS) rendered via `render_mail()` into `(text, html)`. `admin.html` is a theme-list stub; `site.webmanifest` is Jinja-processed |
| `static/` | Favicons/webmanifest + **`chatmatch.css.j2`** — the shared stylesheet (theme colors via `CHATMATCH_THEME_COLOR`/`CHATMATCH_BACKGROUND_COLOR`), rendered inline in the web `base.html` and the HTML mail parts via `shared_css()` |
| `spec.md` | Authoritative product requirements; changes to matching behavior should be checked against it |
| `tests/` | pytest suite (31 tests incl. ruff lint + format guards): endpoints incl. recalc auth, the build-identifier footer (commit id + dirty + postfix) in web/email, registration flow, the matching engine incl. a multi-slot confirmation scenario, the self-service F6/F7/F8 flows (status page, accept, decline with group dissolve/keep, .ics, link in mails), and the mail-sending path (real RFC 5322 headers, dual-part HTML+text via `multipart/alternative`, absolute-link fallback via `CHATMATCH_BASE_URL`, configurable greeting via `CHATMATCH_GREETING_NAME`, shared CSS in web + mail, calendar links in mails + self-service page). See Testing & QA |
| `.github/workflows/main.yml` | CI: `test` job (uv sync + pytest) runs first; `build` job (Docker build + push) is gated on `test` passing via `needs` |

## Development Commands

Environment manager is **uv** (`uv.lock` committed, `.python-version` = 3.15).

```bash
uv sync                 # install deps into .venv from pyproject/lock
DEBUG=1 python app.py   # dev server (flask run; DEBUG=1 also suppresses mail)
# or: uv run python app.py
```

Production (matches `Dockerfile` CMD):

```bash
gunicorn --bind 0.0.0.0:8080 "app:create_app()"
docker build -t ghcr.io/berlincount/chatmatch:latest .   # CI does this automatically for push+PR to main
```

Re-matching on demand (`/recalc_all_topics` re-matches every topic and mass-emails;
it's meant to be hit from a cronjob — `CHATMATCH_RECALC_SECRET` **must be set in the
environment**, otherwise the endpoint always returns 401):

```bash
curl -H "Authorization: <secret>" http://localhost:8080/recalc_all_topics
```

**Linting & formatting: ruff** (dev dependency in `[dependency-groups].dev`; config under `[tool.ruff]` in `pyproject.toml` — lint rules E/W/F/B, i.e. real-bug pyflakes + flake8-bugbear, *not* style; formatting is the built-in ruff formatter). Run it:

```bash
uv run ruff check        # or: uv run ruff check --fix for safe auto-fixes
uv run ruff format       # apply formatting; `uv run ruff format --check` only verifies
```

CI runs both in the `test` job before pytest, and guard tests (`test_ruff_check_passes`, `test_ruff_format_passes`) run the same commands inside the pytest suite. No type-check tooling. Tests run with pytest (see Testing & QA). No local config files — all configuration is environment variables:

| Var | Default | Notes |
| --- | --- | --- |
| `DATABASE_URI` | `sqlite:///dev.sqlite3` | Flask instance dir (`instance/`, gitignored) |
| `SECRET_KEY` | `"dev"` | set in any non-local deployment |
| `CHATMATCH_RECALC_SECRET` | `""` | expected `Authorization` header for `/recalc_all_topics`; empty = endpoint always 401 (fail-closed) |
| `CHATMATCH_BASE_URL` | `""` | base (scheme + host, no trailing slash needed) for **absolute** self-service links in mails and flash messages; falls back to `SERVER_NAME` + `_external`, then the relative `/s/<magic>` path. Set it in production so email links are clickable. |
| `CHATMATCH_GREETING_NAME` | `"ChatMatch"` | the name the mail greeting is addressed *from* (`Hi <name>!`). Shared by the web pages and all mail templates; change it to re-brand the sender without touching code. |
| `COMMIT_ID` | `""` | build commit id shown in webpage + email footers. **Auto-detected by the Dockerfile** from the copied-in `.git` tree (`git log -1 --format=%h`) — a plain local `docker build .` is already stamped. Set the env var (e.g. tests, `uv run`) or pass `--build-arg COMMIT_ID=...` to override. |
| `COMMIT_DIRTY` | `""` | truthy (`1`/`true`/…) adds a `-dirty` marker to the footer identifier. **Auto-detected by the Dockerfile** via `git update-index -q --refresh` + `git diff-index --quiet HEAD -- --ignore-cr-line-endings` (exit 0 = clean, 1 = dirty; ignores untracked files and CRLF/LF-only differences). Pass `--build-arg COMMIT_DIRTY=...` to force a value. |
| `CHATMATCH_VERSION_SUFFIX` | `""` | free-form postfix appended to the footer identifier (e.g. a canary tag) |
| `DEBUG` / `TESTING` / `DATABASE_ECHO` | off | **`bool(os.getenv(...))` pitfall**: `"0"`, `"false"`, etc. are truthy — use empty vs set, not false-like strings |
| `SMTP_SERVER`, `SMTP_PORT` | `localhost` / 465 | plus `SMTP_USERNAME`, `SMTP_PASSWORD` (placeholder defaults) |
| `SESSION_DIR` | `sessions` | cachelib `FileSystemCache` for Flask-Session |
| `THEME` | `pulse` | bootswatch theme name |
| `CHATMATCH_NAME/_TITLE/_THEME_COLOR/...` | see L938–948 | branding exposed to templates via `get_config()` Jinja global |
| `DANGER_DROP_DATABASE` | off (empty) | **destructive**: any set value drops all tables at startup |

## Code Conventions & Common Patterns

- **No types on routes**, type annotations only on model columns (`Mapped[...]`); no docstrings anywhere. Match this baseline; don't introduce style churn in passing edits.
- **Logging is `print()` with ✅/❎ emoji prefixes** plus `pprint` behind `if app.debug`; user-facing errors use `flash(msg, "danger")`.
- **Error handling pattern**: `try: db.session.add/commit except IntegrityError:` → print + flash + `redirect(url_for("index"))`. This is the only guarded path; most other errors are uncaught (see known issues).
- **Config**: inline `os.getenv` inside `app.config.from_mapping(...)` at L926 — no Config class.
- **Hardcoded seeds in `create_app()`** (L987–1122): system user, hidden "Default" topic + 6 relationship topics (`min_users=3`, `max_users=5`), and 30-min slots for 2026-12-27…30 with per-day hour ranges (see Bootstrap & first run for the full schedule). For a new event date range, editing this seed block is the intended mechanism.
- **Stale caches**: `fetch_topics()` / `fetch_slots(topic_id)` wrap DB queries in `@lru_cache(maxsize=16)` and are **never invalidated** — form choices can go stale until process restart. A FIXME also hardcodes `choices=fetch_slots(1)` in the live form (L301–302).
- **Dead code was removed**: the unrouted bootstrap-flask demo functions (`register()`, `test_table()`, `view_message()`, `slot_form()`, `edit_message()`, `delete_message()`, `like_message()`, `new_message()`, `topics()`, `calendar()`), the unused forms `RegisterButtonForm`/`HelloForm`, and their commented-out route registrations no longer exist. What remains dormant by design: the `admin` route (prints the theme list via `list_themes()` in `admin.html`) and the dead DB columns `User.newmagic`/`User.lastuse_time` (kept because they are live schema, not pure Python).

### Known issues to be aware of when editing

1. `except IntegrityError, PendingRollbackError:` (L992, 1004, 1075, 1120) is **valid only on Python ≥3.14** (PEP 758 allows dropped parentheses). `pyproject.toml` claims `>=3.14` and the runtime everywhere is 3.15 — adding such clauses is fine on the pinned runtime, but parenthesized form stays portable if you want it.
2. `/recalc_all_topics` is a **GET** (CSRF cannot protect GET) that re-matches everything and mass-emails. It's guarded by `CHATMATCH_RECALC_SECRET` compared constant-time against the `Authorization` header — the whole secret *is* the header value (no `Bearer ` scheme), and an unset/empty secret always yields 401 (fail-closed). Intended to be triggered via curl from a cronjob. There is still no admin auth anywhere (`/admin` only prints the theme list).
3. Legacy `User.magic` rows may hold **bytes** (old standard-base64, possibly with `/`); new users get `new_magic()` (URL-safe, no path-unfriendly chars). `magic_to_str()` normalizes both when resolving links. A magic containing `/` breaks the `/s/<magic>/...` routes, so pre-existing users with legacy tokens should re-register to pick up a URL-safe one.

## Important Files

- `app.py` — single entry point; `if __name__ == "__main__"` at L1156. Registration + matching in `index()`/`recalc_topic()`, mail in `send_mail()`/`send_slot_mail()`, self-service in `_user_by_magic()`/`_user_matches()`/`self_service()`/`self_service_accept()`/`self_service_decline()`/`self_service_calendar()` + `new_magic()`/`magic_to_str()`/`self_service_url()`/`build_ics()`.
- `spec.md` — requirements F1–F10: group size 3–5, cancellation keeps a group only while ≥3 members remain and returns unexpired slots to the pool, nicknames-only privacy, .ics with Europe/Berlin. Use as the change contract.
- `Dockerfile` — multi-stage with `uv:0.13.16`, runtime `python:3.15-slim-bookworm`, runs as root, port 8080 hardcoded, **installs from `requirements.txt` only** (never reads `pyproject.toml`/`uv.lock`). **Self-identifies at build time**: it installs `git`, copies in the `.git` tree (not in `.dockerignore`), and detects `COMMIT_ID` (`git log -1 --format=%h`) + `COMMIT_DIRTY` (`git update-index -q --refresh` then `git diff-index --quiet HEAD -- --ignore-cr-line-endings`, so CRLF/LF churn never marks a clean tree dirty) into `/build.env`, which the `CMD` sources before launching gunicorn. So a plain local `docker build .` produces a stamped image with no build args; `COMMIT_ID` / `COMMIT_DIRTY` are optional `--build-arg` overrides.
- `.github/workflows/main.yml` — build+push to `ghcr.io/berlincount/chatmatch:latest` on push and PR.

## Runtime/Tooling Preferences

- **Python 3.15** everywhere (`.python-version`, Docker base, CI). Don't downgrade assumptions in `pyproject.toml` without fixing the PEP 758 syntax above.
- **uv** for local envs; Docker is the deployment unit.
- **Dependency changes require updating two files**: `pyproject.toml` (local/uv) and `requirements.txt` (Docker authority). The `[project].dependencies` set is currently byte-identical in both — keep them in sync, and run `uv lock` after changing `pyproject.toml`. **Dev-only dependencies** (e.g. `pytest` in `[dependency-groups].dev`) live in `pyproject.toml` only and are *not* added to `requirements.txt` — the Dockerfile installs runtime deps from `requirements.txt` and never sees the dev group.
- Port 8080 is hardcoded in the Dockerfile; there is no env var for it.

## Testing & QA

There is a **pytest suite in `tests/`** (31 tests, incl. `test_ruff_check_passes` and `test_ruff_format_passes` guards that shell out to ruff): endpoints (`test_index_renders_form`, `test_recalc_all_topics_requires_secret`, `test_recalc_all_topics_rejects_wrong_secret`, `test_recalc_all_topics_endpoint`), the build-identifier footer (`test_build_identifier_composition`, `test_build_identifier_no_dirty_marker`, `test_index_footer_shows_identifier`, `test_index_footer_absent_when_unconfigured`, `test_registration_email_includes_footer`), the registration form flow, the matching engine (below/at/above `min_users`, overflow past `max_users`, past-slot skip, and `test_multiple_slots_same_pass_confirms_each`, which verifies that every qualifying slot in a single pass is confirmed and its users emailed with that slot's own timeslot), and the **self-service F6/F7/F8 flows** (`test_self_service_status_renders`, `test_self_service_unknown_magic_redirects`, `test_self_service_accept_confirms`, `test_self_service_decline_dissolves_group_below_min` [group drops below `min_users` → all cancelled + cancellation mails sent], `test_self_service_decline_keeps_group_above_min` [group ≥ `min_users` stays], `test_self_service_calendar_ics` [VCALENDAR/VEVENT/TZID=Europe/Berlin], `test_mail_includes_self_service_link` [link appears in both text and HTML parts], `test_self_service_url_respects_base_url` [absolute links via `CHATMATCH_BASE_URL`, relative fallback], `test_send_mail_sets_real_headers_not_body_text` [RFC 5322 headers, not body-prefixed `To:`/`From:`/`Subject:` — regression guard for the old bug], `test_send_mail_includes_html_part` [`multipart/alternative` with `text/plain` + `text/html` parts], `test_greeting_name_is_configurable` [`CHATMATCH_GREETING_NAME` flows into web + mail], `test_shared_css_appears_in_web_and_mail` [`static/chatmatch.css.j2` inlined in the web base template and the HTML mail part], `test_calendar_link_in_slot_mail` [slot mail links a `.ics` URL pinned to the specific `?slot=<id>`], and `test_self_service_page_has_calendar_link` [the self-service page surfaces the per-conversation `.ics` link + a calendar-subscribe button]. Test users are created with `new_magic()` so their tokens are URL-safe (legacy standard-base64 tokens contain `/` and would break the `/s/<magic>/...` routes). Ruff is configured in `pyproject.toml` (`[tool.ruff]`, rules E/W/F/B); there is no mypy config.

Run it (from the repo root):

```bash
uv run ruff check        # lint first (same rules CI enforces)
uv run ruff format --check
uv run pytest            # pytest is in the [dependency-groups] dev group (pyproject.toml)
# or: uv run --with pytest pytest
```

CI runs all of these in a `test` job (`uv sync` then `uv run ruff check` then `uv run ruff format --check` then `uv run pytest`); the Docker `build` job is gated on `test` via `needs`.

Config notes for the harness (already wired in `tests/conftest.py`): `create_app()` accepts `test_config=None` but **never reads it** — pass overrides via environment instead, e.g. `DATABASE_URI` pointed at a temp dir before importing `app`. Because the seeding block inside `create_app()` re-runs on **every** call (see Bootstrap & first run), a fresh `DATABASE_URI` per test session is the simplest way to get a clean database; if you share one, the `try/except IntegrityError` seed blocks make repeated calls safe but the slot grid is pinned to the hardcoded 2026-12-27…30 schedule, so all seeded slots are past and `recalc_topic()` skips them — create future-dated slots in tests that need a match. Sessions use `SESSION_DIR` (point tests at a tmp dir). Tests patch `send_mail` before `create_app()` and require `DEBUG` unset, because `send_slot_mail` only persists `confirmed=True` in the non-debug branch. `CHATMATCH_RECALC_SECRET` is set to a known value so the recalc-endpoint tests can exercise both the 401 and 200 paths. The calendar form submits per-cell checkboxes named `slots-<day>-<slot>` (read via `if slotname in formdict`), not a `form.slots` field — POST tests must submit under that key.
