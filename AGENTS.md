# AGENTS.md — ChatMatch

Project: **chatmatch** — Flask web app for 40C3 that matches participants into discussion groups of 3–5 by topic + 30-minute time slot. Nickname-only privacy (emails never shown to participants), timezone Europe/Berlin, target 100–200 participants. Product requirements live in `spec.md` (F1–F10); license is AGPL-3.0.

> Reinspected 20 Dec 2026 after the HTML-mail rework. The previous version of this file is kept as `AGENTS-previous.md`; a project status report sits alongside it in `REPORT.md`.

## Architecture & Data Flow

Single-file Flask monolith: **`app.py`** (~1320 lines) plus Jinja templates and static favicons. No services, jobs, or background workers — everything runs synchronously inside the HTTP request.

- `create_app()` (L1148) is a factory, but it assigns to **module globals** (`app`, `bootstrap`, `db`, `session`); every function re-declares them with `global db`. There is no import-time app; gunicorn target is `app:create_app()`.
- **Models** (SQLAlchemy 2.0 style, L285–360): `User` (`user_table`), `Topic` (`topic_table`), `Slot` (`slot_table`), `Match` (`match_table`). Plain `int` foreign keys with `UniqueConstraint`s, no ORM relationships. All timestamps are **naive epoch ints** via `datetime.now().timestamp()` — correct only if the host TZ is Europe/Berlin; there is no `zoneinfo` on the hot path (only `_berlin()` uses it, just for the .ics DTSTAMP).
- **Data flow on registration** (`index()`, L424): upsert `User` by nickname+email → diff submitted slot checkboxes against existing `Match` rows → insert/cancel/restore `Match` rows → one batched `db.session.commit()` → send confirmation email + run `recalc_topic(topic.id)` in-request → redirect.
- **Matching** (`recalc_topic()`, L654–723): groups = active (non-cancelled) `Match` rows per slot; slots with `start_time <= now` are skipped; when a slot has ≥ `topic.min_users`, existing confirmed members plus FCFS-pending ones up to `max_users` get confirmed and emailed by `send_slot_mail()`. **No overflow/second-group logic** — surplus beyond `max_users` waits indefinitely (spec F4 "new group in next slot" is not implemented). A match can never be unconfirmed once set, except via cancel-and-resubmit or decline.
- **Emails**: **dual-part (text + HTML) Jinja templates** in `templates/mail/` — `topic_mail`, `slot_mail`, `group_cancelled_mail` each exist as `.txt` (plain) and `.html` (extends `mail_base.html`). `render_mail(name, **ctx)` (L268) renders **both parts** and returns `(text, html)`; the dedicated `jinja2.Environment` (`trim_blocks`/`lstrip_blocks`) exposes `get_config`, `shared_css`, and `get_greeting_name` to templates. `get_mail_footer()` supplies the optional footer line; every template includes it under `{% if mail_footer %}`. `send_mail(recipient, subject, body, html_body=None)` (L1101) builds an `email.message.EmailMessage` with **real RFC 5322 `From`/`To`/`Subject` headers**, `set_content(body)` for UTF-8, and `add_alternative(html_body, subtype="html")` for a `multipart/alternative` message; sends via `SMTP_SSL` + `send_message()` (one connection per recipient). Callers (`send_topic_mail`, `send_slot_mail`, `_notify_group_dissolved`) pass `(user.email, subject, text, html)` and never embed headers, and each wraps its send in try/except so an SMTP failure logs (❎) instead of 500-ing the request. `app.debug` doubles as an email-suppression switch (prints instead of sending) — safe to dev-run locally without configuring SMTP.
- **Self-service (F6)**: `User.magic` is the owner-only token. New users get `new_magic()` (URL-safe base64, no `/`/`+`/`=`); `magic_to_str()` tolerates legacy bytes. Routes (in `create_app()`): `/s/<magic>` (status page), `/s/<magic>/accept`, `/s/<magic>/decline`, `/s/<magic>/calendar.ics`. Accept/decline are **POST-only** (CSRFProtect enforces it) so a link scanner or mail-app preview following the bare URL can't change state; the self-service page submits CSRF-protected POST forms. `self_service_url()` builds the absolute link (external URL when `SERVER_NAME` set, relative `url_for` otherwise, `"/s/<magic>"` fallback) and is embedded in the registration flash, `topic_mail.txt`, and `slot_mail.txt`. Accept confirms the user's pending non-expired matches; decline cancels them, dissolves any group that drops below `topic.min_users` (notifying remaining members via `group_cancelled_mail.{txt,html}`), and re-runs `recalc_topic` to return unexpired availabilities to the pool.
- **Calendar (F7)**: `build_ics(topic, slot, nicknames)` (L185) renders a minimal VCALENDAR with a fixed Europe/Berlin VTIMEZONE (CET/CEST rules), TZID-bound DTSTART/DTEND, CRLF line endings; served at `/s/<magic>/calendar.ics` (`?slot=<id>` pins one conversation).

## Bootstrap & first run

There is no separate bootstrap step — `create_app()` **is** the bootstrap, and it runs the same code path on every process start, not just the first. The full block inside `with app.app_context():` (near the end of `create_app()`):

1. **Optional wipe** — only when `DANGER_DROP_DATABASE` is truthy, `db.drop_all()` runs first.
2. **`db.create_all()`** — creates the four tables if missing (idempotent no-op otherwise). Wrapped in `try: … except IntegrityError, PendingRollbackError:` which can never trigger here (see Known issues 1 & 5).
3. **Seeding** — the system user (`nickname = "system"`, `email = "system"`), the topic list (hidden "Default" + six visible relationship topics, `min_users=3`, `max_users=5`), and the slot grid are *re-attempted on every startup*:
   - **two `Slot` rows per half-hour** for **every topic id in the database** (`for topic in range(1, maxtopic + 1)`) at every 30-minute mark of the hardcoded 40C3 schedule: 27.12.2026 13:00–19:30 (skipping the 19:30 second half), 28./29.12.2026 11:00–18:30, 30.12.2026 11:00–14:30 — 53 slots per topic. **Consequence**: topics added through the UI silently acquire 40C3-slot rows on the next restart; ids ≤ the max are covered, but a manually inserted higher id would be skipped (the loop is bounded by `maxtopic`, not per-topic).
4. **Idempotency is by exception, not detection.** Each seed block is wrapped in `try: … except IntegrityError, PendingRollbackError: rollback()`; on a fresh database the inserts succeed, on subsequent starts they hit the unique constraints (`user_table.nickname`/`email`, `topic_table.topic`, `slot_table(start_time, topic)`) and the exception is swallowed. There is no "does this already exist?" check.
5. **No migration framework** — schema changes require dropping the database (`DANGER_DROP_DATABASE=1`) or manual migration; `db.create_all()` never adds columns or indices to existing tables.

Practical consequences:

- Pointing `DATABASE_URI` at an empty SQLite file is enough for first run — no manual `CREATE TABLE`.
- Seeding re-runs every startup, so UI-added rows are safe *for the known seeds*; but remember slot seeding is per-topic-id-range (see 3 above). `db.session.rollback()` inside an `except` block is the standard recovery pattern used throughout `app.py` for this reason.
- The schedule is hardcoded. For a different event, editing the seed block — and then wiping or pre-seeding the target database — is the intended mechanism.
- After 30.12.2026 every seeded slot is in the past; `recalc_topic()` skips them, so a stale database forms zero groups until the schedule is updated.

## Key Directories

| Path | Purpose |
| --- | --- |
| `app.py` | Everything: config, models, forms, routes, matching, mail, seeding |
| `templates/` | Jinja2 + bootstrap-flask. `base.html` (theme, flash, GDPR footer), `index.html` (landing + registration form), `self_service.html` (per-user status/confirm/decline/.ics page — also links a calendar subscription). `mail/` holds the **dual-part email templates** (`topic_mail.{txt,html}`, `slot_mail.{txt,html}`, `group_cancelled_mail.{txt,html}`, plus `mail_base.html` for the HTML shell + shared CSS) rendered via `render_mail()` into `(text, html)`. `admin.html` is the organizer dashboard (login card + per-topic slot/group tables). `site.webmanifest` is Jinja-processed |
| `static/` | Favicons/webmanifest + **`chatmatch.css.j2`** — the shared stylesheet (theme colors via `CHATMATCH_THEME_COLOR`/`CHATMATCH_BACKGROUND_COLOR`), rendered inline in the web `base.html` and the HTML mail parts via `shared_css()` |
| `spec.md` | Authoritative product requirements; check changes to matching behavior against it |
| `tests/` | pytest suite (41 tests incl. ruff lint + format guards): endpoints incl. recalc auth, build-identifier footers, registration flow (incl. mail-submission status in the result flash), the matching engine incl. a multi-slot confirmation scenario, self-service F6/F7/F8 flows, and the mail pipeline (RFC 5322 headers, dual-part HTML+text, absolute links via `CHATMATCH_BASE_URL`, greeting name, shared CSS, calendar links) |
| `.github/workflows/main.yml` | CI: `test` job (uv sync + ruff + pytest) runs first; `build` job (Docker build + push to ghcr.io, tag `latest`) gated via `needs: test`. Note: PRs from forks and pushes to non-main branches trigger nothing |
| `instance/`, `sessions/` | Local runtime data (gitignored). **Both are also absent from `.dockerignore`**, so a local `docker build .` bakes the dev SQLite database and Flask session cache into the image if present |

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

Re-matching on demand (`/recalc_all_topics` re-matches every visible topic and mass-emails; meant to be hit from a cronjob — `CHATMATCH_RECALC_SECRET` **must be set in the environment**, otherwise the endpoint always returns 401):

```bash
curl -H "Authorization: <secret>" http://localhost:8080/recalc_all_topics
```

**Organizer view** (`/admin`, session-based): set `CHATMATCH_ADMIN_PASSWORD` (empty = feature fully fail-closed), then log in on `/admin` to see every visible topic's upcoming slots with group sizes, confirmed counts and **nicknames only — no emails anywhere**, and trigger a re-match or logout via CSRF-protected POST forms. Password check is constant-time (`hmac.compare_digest`); session state lives under the Flask `session` key `"admin"` (imported as `flask_session` in `app.py`, since the module-global `session` is the flask-session `Session` object). Both re-match paths share `_recalc_all()`.

**Linting & formatting: ruff** (dev dependency in `[dependency-groups].dev`; config under `[tool.ruff]` — rules E/W/F/B, i.e. real-bug pyflakes + flake8-bugbear, *not* style; the built-in ruff formatter handles layout). Run it:

```bash
uv run ruff check        # or: uv run ruff check --fix for safe auto-fixes
uv run ruff format       # apply formatting; `uv run ruff format --check` only verifies
```

CI runs both in the `test` job before pytest, and guard tests (`test_ruff_check_passes`, `test_ruff_format_passes`) run the same commands inside the pytest suite. No type-check tooling.

**Visual template check (ad-hoc, not CI):** `render-preview.py` renders every web page (index, admin, per-user self-service) and all three mail templates through headless Chromium into `preview-out/` — one `.html` + desktop/phone `.png` per artifact, plus the `.txt` mail parts — and prints per-artifact sanity status (`H-OVERFLOW@phone` etc.). It seeds its own throwaway database with demo users/slots and serves pages through a real WSGI server so `/static/...` assets load. Run it after touching templates or CSS:

```bash
uv run --with playwright -- python -m playwright install chromium   # once per machine
uv run --with playwright -- python render-preview.py                # output in preview-out/ (gitignored)
```

Playwright is intentionally **not** a project dependency and the script is **not** part of the pytest suite. Note the three gotchas it works around: `page.set_content()` gives an `about:blank` base URL so all `/static/...` references 404 (web pages must go through the throwaway server; only the self-contained mail HTML may use `set_content`), long raw URLs (`/s/<magic>/...`) need `overflow-wrap: anywhere` in `mail_base.html` or they force horizontal scroll on narrow windows, and **the magic token must never be printed as visible text** (in mails it's always an `<a>` label like "personal page"; the self-service page says "save this page" instead of echoing its URL) — tests assert the magic only appears inside link hrefs.

No local config files — all configuration is environment variables:

| Var | Default | Notes |
| --- | --- | --- |
| `DATABASE_URI` | `sqlite:///dev.sqlite3` | Flask instance dir (`instance/`, gitignored) |
| `SECRET_KEY` | `"dev"` | **fail-closed**: `create_app()` refuses to start with the known default unless `DEBUG` is on — set a random value in any deployment |
| `CHATMATCH_RECALC_SECRET` | `""` | expected `Authorization` header for `/recalc_all_topics`; empty = endpoint always 401 (fail-closed). The whole secret *is* the header value (no `Bearer ` scheme) |
| `CHATMATCH_ADMIN_PASSWORD` | `""` | password for the `/admin` organizer view; empty = admin routes are fully fail-closed (login never succeeds, dashboard shows a "not configured" warning). Compared constant-time against the submitted password |
| `CHATMATCH_BASE_URL` | `""` | base (scheme + host) for **absolute** self-service links in mails and flash messages; falls back to `SERVER_NAME` + `_external`, then the relative `/s/<magic>` path. Set it in production so email links are clickable |
| `CHATMATCH_GREETING_NAME` | `"ChatMatch"` | the name the mail greeting is addressed *from* (`Hi <name>!`). Shared by web pages and mail templates |
| `COMMIT_ID` / `COMMIT_DIRTY` | `""` | build commit id (+ `-dirty` marker) in web/email footers. **Auto-detected by the Dockerfile** from the copied-in `.git` tree; set env or pass `--build-arg` to override/force |
| `CHATMATCH_VERSION_SUFFIX` | `""` | free-form postfix appended to the footer identifier (e.g. a canary tag) |
| `DEBUG` / `TESTING` / `DATABASE_ECHO` | off | Parsed by `_env_flag()`: empty/unset/`0`/`false`/`no`/`off` = off, anything else = on. `DEBUG=1` also **suppresses all mail sending** and enables Flask debug (Werkzeug debugger = RCE if exposed; never in prod) |
| `SMTP_SERVER`, `SMTP_PORT` | `localhost` / 465 | plus `SMTP_USERNAME`, `SMTP_PASSWORD` (placeholder defaults `username@domain`/`password`). Sending is SMTPS-only (`SMTP_SSL`), always attempts `login()` even for unauthenticated relays |
| `SESSION_DIR` | `sessions` | cachelib `FileSystemCache` for Flask-Session — **per-process directory, so flash messages break under multi-worker gunicorn** unless a shared volume/shared store is arranged |
| `THEME` | `pulse` | bootswatch theme name |
| `CHATMATCH_NAME/_SHORT_NAME/_TITLE/_DESCRIPTION/_THEME_COLOR/_BACKGROUND_COLOR` | see L1126–1145 | branding exposed to templates via `get_config()` Jinja global |
| `DANGER_DROP_DATABASE` | off (empty) | **destructive**: any truthy value drops all tables at startup |

## Code Conventions & Common Patterns

- **No types on routes**, type annotations only on model columns (`Mapped[...]`); docstrings appear only on newer helpers (`new_magic`, `build_ics`, `send_mail`, …) — older code has none. Don't introduce style churn in passing edits.
- **Logging is `print()` with ✅/❎ emoji prefixes** plus `pprint` behind `if app.debug`; user-facing errors use `flash(msg, "danger")`.
- **Error handling pattern**: `try: db.session.add/commit except IntegrityError:` → print + flash + `redirect(url_for("index"))`. Mail sends in `index()` follow the same philosophy: a failing SMTP send never aborts the (already committed) registration — it's caught, logged with ❎, and the result flash reports the mail-submission status instead ("confirmation email is on its way" vs. "could not be sent", success vs. warning category). Most other errors are uncaught (500s); retry-on-mail-failure remains open.
- **Config**: inline `os.getenv` inside `app.config.from_mapping(...)` in `create_app()` — no Config class; boolean flags go through `_env_flag()`.
- **Hardcoded seeds in `create_app()`** (see Bootstrap): system user, hidden "Default" topic + 6 relationship topics, and 30-min slots for 2026-12-27…30. For a new event date range, editing the seed block is the intended mechanism.
- **Stale caches**: `fetch_topics()` / `fetch_slots(topic_id)` wrap DB queries in `@lru_cache(maxsize=16)` and are **never invalidated** — form choices go stale until process restart. A FIXME also hardcodes `choices=fetch_slots(1)` in the live form (L485–486): the slot grid is always the hidden "Default" topic's slots, harmless today only because every seeded topic shares one identical schedule.
- **The app is Flask + bootstrap-flask only** — there are no demo/example routes or forms anywhere; don't re-add any (they were removed on purpose). The old one-line theme-list `admin` stub (`list_themes()`) was replaced by the real organizer dashboard. What *is* dormant by design: the dead DB columns `User.newmagic`/`User.lastuse_time` (kept because they are live schema, not pure Python — dropping them needs a DB migration). Most `Match.edit_time`-style audit columns are only partially maintained.

### Known issues to be aware of when editing

1. **`except IntegrityError, PendingRollbackError:`** (in the seed blocks of `create_app()`) is valid only on Python ≥3.14 (PEP 758). Fine on the pinned 3.15 runtime; parenthesized form stays portable. The `db.create_all()` wrapper's except clause can never fire (create_all doesn't raise IntegrityError), so it is misleading but harmless.
2. **`/recalc_all_topics`** is a GET that re-matches everything and mass-emails, guarded by the constant-time-compared `CHATMATCH_RECALC_SECRET`. Unset secret = 401 (fail-closed). The session-authenticated `/admin` dashboard now exists as the human-friendly path (password + CSRF-protected POST), but the cron endpoint itself is still a GET with a shared secret — no rate limiting on either path.
3. **Legacy `User.magic` rows may hold bytes** (old standard base64, possibly with `/`, which breaks the `/s/<magic>/...` routes). `magic_to_str()` normalizes for comparison; pre-existing users should re-register to pick up a URL-safe token. The system user's magic is raw bytes of 32 random bytes and doubles as dead weight.

### Fixed 20 Dec 2026 (don't regress these)

- **Mojibake**: all templates/static files carry proper em-dashes (U+2014); no double-encoded sequences remain anywhere in code or templates.
- **State-changing GETs closed**: `/s/<magic>/accept` and `/decline` are POST-only (CSRFProtect enforces it); bare GET links just land on the status page. Tests exercise POST and assert GET does not change state.
- **Fail-closed `SECRET_KEY`**: `create_app()` raises `RuntimeError` when the key is still the known default `"dev"` and `DEBUG` is off. Set a random `SECRET_KEY` in any deployment.
- **Env flag parsing**: `_env_flag()` replaces `bool(os.getenv(...))` for `DEBUG`/`TESTING`/`DATABASE_ECHO`/`DANGER_DROP_DATABASE` — `"0"`/`"false"`/`"no"`/`"off"` now count as off, not on.
- **SMTP failures no longer 500 requests**: send errors in the registration confirmation, slot mail, and dissolution notice are caught, printed (❎), and skipped; committed data is unaffected.
- **User-input escaping hardened**: the registration flash URL is escaped inside its `Markup(...)` link; .ics SUMMARY/DESCRIPTION run topic/nicknames through `_ics_text()` (RFC 5545 §3.3.11 text escaping: `\` `;` `,` newlines and quotes), verified with adversarial nicknames.
- **Docker**: `ENV TZ=Europe/Berlin` set (naive-local timestamps are only correct in Berlin time); `.dockerignore` now excludes `instance/`, `sessions/`, caches, and `.vscode/` so a dev-machine build can't bake the local database/session cache into a published image.

## Important Files

- `app.py` — single entry point; `if __name__ == "__main__"` at the end of the file. Registration + matching in `index()`/`recalc_topic()`, mail in `send_mail()`/`send_slot_mail()`/`render_mail()`, self-service in `_user_by_magic()`/`_user_matches()`/`self_service()`/`self_service_accept()`/`self_service_decline()`/`self_service_calendar()` + `new_magic()`/`magic_to_str()`/`self_service_url()`/`calendar_url()`/`build_ics()`/`_ics_text()`, env parsing in `_env_flag()`.
- `spec.md` — requirements F1–F10: group size 3–5, overflow into the next slot (**not implemented**), cancellation keeps a group only while ≥3 members remain and returns unexpired slots to the pool, nicknames-only privacy, .ics with Europe/Berlin. Use as the change contract.
- `Dockerfile` — multi-stage with `uv:0.13.16`, runtime `python:3.15-slim-bookworm`, port 8080 hardcoded, gunicorn `--log-level=info --workers=1`, **installs from `requirements.txt` only**. Runs as a dedicated non-root user (`chatmatch`, nologin shell) that owns `/app` including the writable `instance/` and `sessions/` directories. Sets `ENV TZ=Europe/Berlin` (the naive-local timestamps are only correct in Berlin time). Self-identifies at build time: installs `git`, copies in the `.git` tree (`.dockerignore` excludes venv/caches/**instance**/**sessions** but keeps `.git`), detects `COMMIT_ID`/`COMMIT_DIRTY` into `/build.env`, sourced by the CMD.
- `tests/conftest.py` + `tests/test_app.py` — see Testing & QA.

## Runtime/Tooling Preferences

- **Python 3.15** everywhere (`.python-version`, Docker base, CI). Keep PEP 758 syntax consistent if you touch the except clauses.
- **uv** for local envs; Docker is the deployment unit.
- **Dependency changes require updating two files**: `pyproject.toml` (local/uv) and `requirements.txt` (Docker authority — byte-identical runtime set today). Dev-only deps (`pytest`, `ruff`) live in `pyproject.toml` only; run `uv lock` after changing `pyproject.toml`.
- Port 8080 is hardcoded in the Dockerfile; no env var for it.

## Testing & QA

**pytest suite in `tests/`** (41 tests, incl. `test_ruff_check_passes` and `test_ruff_format_passes` guard tests): endpoints (`test_index_renders_form`, `test_recalc_all_topics_requires_secret`, `test_recalc_all_topics_rejects_wrong_secret`, `test_recalc_all_topics_endpoint`), build-identifier footers, registration flow (`test_registration_creates_user_and_match`, footer-in-email; `test_registration_flash_reports_mail_status` + `test_registration_flash_warns_when_mail_fails` — the result flash reports whether the confirmation email actually went out), the matching engine (below/at/above `min_users`, overflow past `max_users`, past-slot skip, multi-slot confirmation `test_multiple_slots_same_pass_confirms_each`), self-service F6/F7/F8 flows (status page, unknown magic, accept, decline with group dissolve/keep, .ics content + TZID), the mail pipeline (`test_send_mail_sets_real_headers_not_body_text` — regression guard for old body-prefixed headers; `test_send_mail_includes_html_part` — `multipart/alternative`; self-service link in both parts; `CHATMATCH_BASE_URL` absolute links; configurable greeting; shared CSS in web + mail; slot-pinned calendar link), and the `/admin` organizer view (login/logout, dashboard contents, re-match via POST). Test users are created with `new_magic()` so tokens are URL-safe.

Run it (from the repo root):

```bash
uv run ruff check        # lint first (same rules CI enforces)
uv run ruff format --check
uv run pytest            # pytest is in [dependency-groups].dev
# or: uv run --with pytest pytest
```

CI runs all of these in a `test` job; the Docker `build` job is gated on it via `needs`.

Config notes for the harness (already wired in `tests/conftest.py`): `create_app()` accepts `test_config=None` but **never reads it** — pass overrides via environment instead, before importing `app`/creating fixtures. A fresh temp `DATABASE_URI` per test session gives a clean database; the seeding block re-runs on every `create_app()` call (try/except makes repeats safe). The slot grid is pinned to the hardcoded 2026-12-27…30 schedule, so all seeded slots are past and `recalc_topic()` skips them — **tests that need a match must insert future-dated `Slot` rows themselves**. Sessions use `SESSION_DIR` (point tests at a tmp dir). Tests patch `send_mail` before `create_app()` and require `DEBUG` unset, because `send_slot_mail` only persists `confirmed=True` in the non-debug branch. `CHATMATCH_RECALC_SECRET` is set to a known value so the recalc-endpoint tests exercise both 401 and 200 paths. The calendar form submits per-cell checkboxes named `slots-<day>-<slot>` (read via `if slotname in formdict`), not a `form.slots` field — POST tests must submit under that key.