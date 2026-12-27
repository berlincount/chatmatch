# ChatMatch — Project Status Report

**First drafted:** 28 Oct 2026 · **Last updated:** 20 Dec 2026 · **Audience:** project owner / PM · **Scope:** where the current code stands versus `spec.md`, plus a fresh pass for things that need doing, privacy/security issues, and operational risks. The previous version of this report is kept as `REPORT-previous.md`. Technical internals are translated to plain language; a short glossary is at the end.

---

## 1. Bottom line

- **The core idea works.** Sign up → pick one topic and available times → once three people share a slot the app forms a group (up to five) and emails them each other's nicknames. The nickname-only privacy requirement remains fully met: no page or email ever shows another participant's email address.
- **New since the last report: every outgoing email is now dual-part.** Each message ships as plain text *and* a styled HTML version (a single shared stylesheet keeps web pages and emails visually consistent), with proper mail headers, a configurable greeting name, and absolute clickable links (personal self-service link + calendar .ics link) whenever `CHATMATCH_BASE_URL` is configured. All of it is covered by the automated test suite.
- **It still cannot survive an event without one code change per event:** the meeting calendar is hard-coded for **27–30 December 2026**. After that window the app forms zero matches until the dates are edited in the source and redeployed (past times are deliberately never matched).
- **The previous report's "no tests" risk is retired.** A pytest suite of 31 tests — including lint and formatting guards — now covers the matching engine, registration, self-service confirm/decline/calendar flows, dissolution notifications, and the entire email pipeline; CI runs it all before any container image is published.
- **A fresh inspection found a handful of real defects, and most are now fixed (20 Dec 2026):** the Docker image sets `TZ=Europe/Berlin` and can no longer bake the local database/session cache into a published image; confirm/decline no longer act on plain GET links (POST-only, CSRF-protected); the app refuses to start with the known default secret key; mail-sending failures no longer break registration; env flags like `DEBUG=0` parse correctly. The earlier "mojibake" flag turned out to be a false alarm on verification — all files carry proper characters. Still open: root user in the container, overflow beyond five people per slot, the hard-coded schedule per event, and no organizer view (§5–§6).

---

## 2. How ChatMatch works today (plain version)

One self-contained website: a single web form, dual-part emails, and a small database file. No logins or accounts (as the spec intended). The flow:

1. **Sign up** — nickname, email address, **one topic**, and any number of 30-minute slots across the four days (one checkbox table for all days).
2. **Saved** — each ticked slot becomes an "I'm available here" entry; submitting again with a box *unticked* removes it (this is also the only way to cancel via the form).
3. **Auto-matching** — as soon as three people share topic + slot, they are grouped (up to five, first-come-first-served); re-checked on every submission and via the cron-triggered re-match endpoint.
4. **Notify** — a confirmation email immediately after signup; then, once a group forms, a **text+HTML "matched!" email** with the timeslot, all group nicknames, a personal confirm/decline link, and a calendar (.ics) link pinned to that conversation.
5. **Self-service** — a private per-person link (the "magic token") opens a status page: see all your conversations, confirm or decline each, download the .ics, or subscribe a calendar app to it. Declining below the three-person minimum dissolves the group and emails everyone a cancellation notice; freed times return to the pool.
6. **Privacy** — only nicknames are ever shown; email addresses stay internal; GDPR note on every page.

It runs as a small Docker container with a file database — fine for the 100–200 target on one server, not designed to be scaled across machines.

---

## 3. Status versus the spec (`spec.md`, F1–F10)

| # | Feature | Status | Gaps / notes |
| :-- | :-- | :-: | :-- |
| F1 | Registration form (nickname, email, topic, availability) | ✅ Done | Single page, no account. Email is validated as a format only, not that it's real or deliverable. Re-registering with the *same* nickname but a different email is rejected (by design, with an explanatory message). The spec suggested showing the self-service link "upon registration" (bookmarking/QR convenience) — in practice it arrives via the confirmation flash + email instead; fine, but worth knowing the QR-code idea was never built. |
| F2 | One topic per registration from a fixed list | ✅ Done | Six visible topics pre-loaded plus a hidden "Default". The internal quirk — the slot grid is always loaded from the hidden "Default" topic — is harmless while every topic shares one schedule, but would silently break if topics ever got different times. |
| F3 | Availability selection (per-day tabs + select-all suggested) | 🟡 Partial | One checkbox table across all four days for the chosen topic — usable, but not the per-day tabs / "select all" UX proposed in the spec; with 53 slots that's a long page on a phone. |
| F4 | Auto-match groups of 3–5; overflow into next slot; earliest-slot-first | 🟡 Partial | "Starts at 3, fills to 5 first-come-first-served" works, and every qualifying slot in one pass gets confirmed. **Still missing:** the spec's rule that a surplus person spawns a group at the *next* slot — anyone beyond five simply waits, forever, unless someone cancels. Also unimplemented: "earliest available slot chosen first" prioritisation (all qualifying slots confirm equally). |
| F5 | Notification with topic, time, nicknames + confirm/decline + .ics | ✅ Done | Now **dual-part text+HTML** mail: topic, timeslot, group nicknames, personal self-service link, slot-pinned .ics link, configurable greeting, shared theme CSS, real RFC 5322 headers. **Remaining:** the place is still only loosely referenced ("at the assembly") — no room name/address in the email (the .ics does say "40C3 assembly (Relationship Geeks)"). |
| F6 | Self-service links (fallback without email) | ✅ Done | Magic-token page for status, confirm (accept), decline (with dissolve + notification of the rest), and calendar. The token is the only credential — it must be kept private; state changes are POST-only since 20 Dec 2026 so a stray link-open can't act on someone's behalf (§5.7). |
| F7 | Calendar (.ics) file / subscription link | ✅ Done | Download button **and** "subscribe" link per conversation on the self-service page, plus a direct .ics URL pinned to the slot (`?slot=<id>`) in the match email — exactly the spec's suggested pattern of putting the personal token in the calendar URL. Minimal VCALENDAR bound to Europe/Berlin (CET/CEST rules) so times land correctly everywhere. |
| F8 | Cancellation & group handling (keep ≥3, dissolve <3, return pool) | ✅ Done | Group stays while ≥3 remain; below that it dissolves, members are emailed, and unexpired availabilities return to the pool via re-matching. Triggered by decline/withdrawal plus the cron re-match — not continuously in the background. |
| F9 | Privacy (nicknames only) | ✅ Done | Met and tested. **Caveat worth knowing:** nicknames are user input echoed into other people's mails; HTML escaping is applied on the web side and in .ics text, but a length/character policy on nicknames at registration would be cheap extra insurance (§5.7). |
| F10 | Notify on match failure | ✅ Done | Dissolution emails go out (topic + timeslot) whenever a group drops below the minimum. |

**Non-functional:** responsive layout ✅ (Bootstrap, works on phones). No login ✅. 100–200 users ✅ in size, single-instance only (§5.8). **Timezone Europe/Berlin — at risk**: still relies on the server's clock being Berlin-local; the Docker image sets no `TZ` (§5.4). GDPR: mostly ✅ (nicknames-only visibility, privacy notice on every page) — see §6 for the data-retention and transport notes.

---

## 4. What's solid (no action needed)

- End-to-end flow demonstrable locally; a **debug mode suppresses all emails**, so the app can be tested with no mail server configured.
- **Privacy requirement fully met** in what participants see.
- **Self-identifying builds**: every image stamps its commit id + a "dirty" marker (auto-detected at build time, overridable via build args), shown in every page and email footer — trivial to verify which build is live.
- **Quality gate in CI**: 31 pytest tests (matching engine incl. multi-slot scenarios, registration, self-service flows incl. dissolution, footer rendering, and the full mail pipeline — headers, dual parts, absolute links, greeting name, shared CSS) plus ruff lint/format guards; the Docker publish job is gated on all of it (`needs: test`), so nothing broken gets published.
- **Templated dual-part emails** in `templates/mail/`: wording reviewable without touching logic; UTF-8 end-to-end (em-dashes and accented nicknames survive *if the templates themselves are fixed — see §5.2*); real RFC 5322 headers with regression-guard tests.
- **Shared stylesheet** (`static/chatmatch.css.j2`) inlined in web pages and HTML mails from one source; theme colors configurable via environment variables.

---

## 5. Risks, defects & decisions needed

Ordered roughly by urgency for a 40C3 deployment. Items marked 🔧 are concrete code/ops fixes (see §6); items marked ❓ need a decision from you.

1. **❓ The schedule is hard-coded for 27–30 Dec 2026 — correct for the next event, but a code change for every one after.** *(Blocker per event.)* Should dates/times become configuration instead of baked into code? This decides whether each new event is a setting or a rebuild.
2. ~~**Mojibake in emails and templates.**~~ **Fixed 20 Dec 2026.** A full character-level audit found the templates and static files carry proper em-dashes; no double-encoded sequences remain anywhere in code or templates (an earlier inspection pass had flagged them from a mis-decoded view).
3. **🔧 Overflow beyond five is unhandled.** More than five people wanting one slot leaves the extras unmatched forever (no spill to the next slot, no "earliest slot first" prioritisation). Decide: implement the spec's rule, or consciously accept a hard cap of one group per slot and document it.
4. ~~**Timezone relies on the machine's clock.**~~ **Container part fixed 20 Dec 2026**: the Dockerfile now sets `TZ=Europe/Berlin`, so the image is correct regardless of host timezone. Outside Docker, the running process must still be Berlin-local (or use the container). Where this gets hosted is still unconfirmed.
5. ~~**The Docker image ships loose ends.**~~ **Fixed 20 Dec 2026.** `.dockerignore` excludes `instance/`, `sessions/`, caches and editor dirs; the container runs as a dedicated non-root `chatmatch` user that owns `/app` (incl. the writable `instance/`/`sessions/`); gunicorn runs at `--log-level=info --workers=1`; CI now tags images with both `latest` and the commit SHA (`ghcr.io/berlincount/chatmatch:<sha>`), so any build can be rolled back to or pinned.
6. **🔧 A powerful endpoint that mass-emails.** `/recalc_all_topics` re-matches everyone and mails them all. It's guarded by a constant-time-compared secret in the `Authorization` header (unset = always 401, fail-closed) — good for a cronjob. ~~There is no organizer view at all~~ **Fixed 20 Dec 2026**: `/admin` is now a session-authenticated organizer dashboard (`CHATMATCH_ADMIN_PASSWORD`, constant-time check, CSRF-protected POST forms) that shows every topic's upcoming slots with group sizes and nicknames only — never emails — and can trigger the re-match safely; it shares `_recalc_all()` with the cron endpoint. Still open: neither path has rate limiting, and the cron endpoint remains a GET with a shared secret.
7. **~~Small hardening items~~ — mostly fixed 20 Dec 2026:**
   - ~~Confirm/decline over plain GET~~ **Fixed**: `/s/<magic>/accept` and `/decline` are now POST-only (CSRF-protected); a bare GET link lands on the status page instead of acting. Tests cover both paths.
   - ~~Default `SECRET_KEY` is `"dev"`~~ **Fixed**: the app now refuses to start with the known default unless `DEBUG` is on — misconfiguration is loud, not silent.
   - ~~A failed SMTP send aborts the registration request~~ **Fixed**: mail failures (confirmation, match, cancellation) are caught and logged; committed signup data is unaffected and the user still gets through the flow. Retry-on-failure remains open (nice-to-have).
   - ~~`DEBUG`/`TESTING` env handling~~ **Fixed**: `"0"`/`"false"`/`"no"`/`"off"` now parse as off for all flag variables. Reminder: `DEBUG=1` exposes the Werkzeug debugger — never set it in production.
   - Also fixed while verifying: .ics text fields now escape commas/quotes/backslashes/newlines per RFC 5545, so an adversarial nickname can no longer corrupt a calendar file's structure.
   - **Still open**: a nickname length/character policy at registration (escaping is in place everywhere user input is echoed, but capping nicknames would be cheaper insurance).
8. **Scale ceiling is fine but single-box.** SQLite + a filesystem session cache don't tolerate many machines writing at once; with gunicorn's default multiple workers, **flash messages can even break on a single box** (session cache is per-process unless shared). Keep one worker, or add a shared session store / WAL-mode tweaks if that changes.
9. **Legacy magic tokens.** Pre-existing users whose token contains `/` would have broken self-service links; new tokens are URL-safe and the code tolerates old formats when reading. Affected users should re-register to pick up a working link.

---

## 6. Suggested next steps (prioritized)

1. ~~Set `TZ=Europe/Berlin` in the Dockerfile~~ **Done 20 Dec 2026**; remaining: confirm where this actually runs and that nothing outside the container renders times.
2. ~~Fix the mojibake~~ **Done/verified clean** (see §5.2).
3. **Confirm the next-event schedule strategy** — configurable dates vs. per-event code change. *(Blocker for the event after 40C3.)*
4. ~~**Tighten the Docker image further**~~ **Done 20 Dec 2026**: non-root `chatmatch` user, gunicorn at `--log-level=info --workers=1`, CI publishes commit-SHA tags alongside `latest`; `.dockerignore` extended earlier.
5. **Decide the overflow rule** for >5 people per slot (implement spec F4's next-slot spill, or document the cap).
6. ~~Harden the self-service routes~~ **Mostly done 20 Dec 2026** (POST-only accept/decline, fail-closed `SECRET_KEY`, non-fatal SMTP errors). Remaining: a nickname policy at registration.
7. ~~**Build a minimal organizer view**~~ **Done 20 Dec 2026**: session-authenticated `/admin` dashboard (`CHATMATCH_ADMIN_PASSWORD`, fail-closed when unset) with per-topic upcoming-slot tables (nicknames only, no emails) and CSRF-protected re-match/logout buttons; 8 new tests. Remaining nice-to-have: rate limiting on both re-match paths.
8. **Nice-to-have polish**: per-day tabs + select-all in the availability form (F3), concrete room/address in match mails (F5), a retention/cleanup plan for participant data after the event (GDPR: nothing today deletes emails or slots automatically — worth writing down what happens to the database afterwards), mail retry on transient SMTP failure, and RFC 6325 escaping in .ics text fields.

---

### Small glossary

- **Container / Docker:** a self-contained package of the app and everything it needs; portable, repeatable deployment.
- **.ics / calendar subscription:** a standard file/link letting a calendar app add (or keep in sync) an event automatically.
- **SMTP / mail server:** the service the app hands emails to for delivery; must be configured with real credentials before anything sends.
- **CI / GitHub Actions:** the automated pipeline that tests every change and publishes the container image on `main`.
- **Build identifier / "dirty" marker:** a commit-id stamp (plus a suffix when uncommitted changes were present) baked into the image and shown in page/email footers.
- **Mojibake:** text that was encoded with the wrong character set at some point — em-dashes stored as a garbled multi-character sequence; harmless to machines, ugly (and unprofessional) to readers. Verified absent from this project's files on 20 Dec 2026.
- **CSRF / GET vs POST:** a class of attack where a site tricks a browser into performing an action on your behalf; state changes should require POST, which only your own pages submit — bare GET links can be followed by link scanners.
- **pytest:** the Python test framework; the suite runs in CI before any image is published.

*First prepared from a direct review of the code against `spec.md`; updated 17 Dec 2026 for the test suite, self-identifying builds, and templated emails; re-inspected and rewritten 20 Dec 2026 after the dual-part HTML mail rework.*