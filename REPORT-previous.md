# ChatMatch — Project Status Report

**First drafted:** 28 Oct 2026 · **Last updated:** 18 Dec 2026 · **Audience:** project owner / PM (you wrote `spec.md`, so this maps directly onto it) · **Scope:** where the current code stands versus the spec. Technical internals are translated to plain language; a short glossary is at the end.

---

## 1. Bottom line

- **The core idea works.** Someone can sign up, pick a topic and available times, and once three people share a slot the app automatically forms a group (up to five) and emails them each other's nicknames. The privacy requirement (nicknames only, no visible email addresses) is fully met.
- **It cannot be used "as-is" right now.** The calendar of meeting times is hard-coded in the program for **27–30 December 2026**. Because past meeting times are deliberately ignored, the app forms **zero** matches once that window is over — the schedule has to be re-pointed for each event. (The code was originally written for 39C3 / 27–30 Dec 2025, already past at the time of this report; it has since been updated to the 40C3 / 2026 dates, which are the *next* window and therefore valid for now.)
- **The participant-facing experience is now largely complete** against your spec: matched people get a **personal link** in their email to a self-service page where they can **see their status, confirm (accept), or decline** their slot, and **download an .ics calendar file** for the meeting. When a decline drops a group below the three-person minimum, the group **dissolves and the remaining members are emailed a "your meeting was cancelled" notice**, and the freed availability is returned to the matching pool.
- **A few safety/operations gaps** need decisions: a web address that forces a re-match of everyone *and* mass-emails them (now guarded by an `Authorization` secret, but still a shared-secret, no per-user auth), an organizer view that doesn't actually exist yet, and a dependency on the server's clock being set to Berlin time.

---

## 2. How ChatMatch works today (plain version)

The app is one self-contained website: a single web form and a small database file. No logins or accounts (as your spec intended). The flow:

1. **Sign up** — a person enters a nickname, their email, picks **one topic**, and ticks any number of 30-minute time slots across the four days.
2. **Saved** — each ticked slot becomes a "I'm available here" entry for that person. Submitting again with a box *unticked* removes it (that is also the only way to cancel).
3. **Auto-matching** — at the moment three people share a topic + slot, the app groups them and fills up to five first-come-first-served. It re-checks each time someone submits.
4. **Notify** — matched people get a plain-text email with the topic, one meeting time, and the list of nicknames in their group.
5. **Privacy** — only nicknames are ever shown; emails stay internal and there is a GDPR note on every page.

It runs as a small container (Docker) and stores data in a lightweight file database — comfortable for your 100–200 person target, single-server, not designed to be scaled out across many machines.

---

## 3. Status versus your spec (`spec.md`, features F1–F10)

| # | Feature (your spec) | Status | Gaps / notes |
| :-- | :-- | :-: | :-- |
| F1 | Registration form (nickname, email, topic, availability) | ✅ Done | Single page, no account. Email address is only validated as a valid *format*, not that it's real. |
| F2 | One topic per registration from a fixed list | ✅ Done | 6 real topics are pre-loaded (e.g. "Poly with (planned) kids", "Jealousy", "Cohabitation"…) plus a hidden "Default". One topic per form, as specified. |
| F3 | Availability selection (per-day tabs + "select all" suggested) | 🟡 Partial | Works as one checkbox table across all four days for the chosen topic — usable, but **not** the per-day tabs / select-all you proposed, so it's less comfortable with many slots. The available-time list is also pinned to a default topic internally (harmless today because every topic shows the same times). |
| F4 | Auto-match groups of 3–5; overflow into next slot | 🟡 Partial | "Group starts at 3, fills to 5 first-come-first-served" **works**. **Missing:** your rule that a *seventh/further* person at the same slot should spawn a new group at the next slot. Currently any person beyond five simply **waits indefinitely** and only matches if someone later cancels. Past meeting times are (correctly) never matched. |
| F5 | Email with topic, time, nicknames + confirm/cancel | ✅ Done | A **dual-part (text + HTML) email** goes out on match with the topic, one meeting time, and all group nicknames (reviewable **Jinja templates** in `templates/mail/`), a **personal link** to the self-service page (F6), and a direct **.ics link pinned to the conversation** (F7). Mails carry the shared theme CSS inline, real RFC 5322 headers, and a configurable greeting name. **Remaining:** the meeting **place is only loosely referenced** ("at the assembly") with no concrete room/address. |
| F6 | Self-service links (optional fallback) | ✅ Done | Each person's private key (magic token) now drives a **personal self-service page**: they can see their status, **confirm (accept)** or **decline** their slot, and **download the .ics** (per conversation, pinned to the slot) or **subscribe their calendar app** to the feed. The link is in their match email and the registration confirmation. New tokens are URL-safe; the token is the only credential, so it must be kept private. |
| F7 | Calendar (.ics) file / subscription link | ✅ Done | The self-service page offers a **Download .ics** button **and a "Subscribe in calendar" link** per conversation, and the match email also carries a direct **.ics URL pinned to the slot** (`?slot=<id>`). The .ics is a minimal VCALENDAR bound to **Europe/Berlin** (CET/CEST rules), so it lands at the right time in any calendar. |
| F8 | Cancellation & group-size handling (keep ≥3, cancel <3, return pool) | ✅ Done | A group **stays** active while ≥3 remain. If a decline (or withdrawal) drops a group below `min_users`, the group **dissolves**: remaining members are **emailed a cancellation notice**, and the freed availability is **returned to the pool** by re-running the matcher. No continuous background re-matching — it runs on each relevant action plus the cron-triggered re-match. |
| F9 | Privacy (nicknames only, emails internal) | ✅ Done | Met. Nicknames only are visible; email addresses are never shown to participants; GDPR text on every page. |
| F10 | Notify a group when a match fails | ✅ Done | When a group falls below the minimum and dissolves, every remaining member is **emailed a "your meeting was cancelled" notice** (`templates/mail/group_cancelled_mail.txt`) with the topic and the affected time slot. |

**Non-functional requirements:** responsive layout ✅ (Bootstrap, works on phones). No login ✅. Target 100–200 users ✅ *in terms of size*, with a caveat in §5. **Timezone Europe/Berlin — at risk** (see §5, item 4). GDPR compliance mostly ✅.

---

## 4. What's solid (no action needed)

- End-to-end flow is demonstrable locally: sign up → auto-match → email fires once three gather.
- A built-in **"debug" mode suppresses emails**, so the whole app can be tested on a machine with no mail server configured.
- **Privacy requirement fully met.**
- Reproducible, **self-identifying** build: every commit to `main` automatically builds and publishes a container image (to GitHub's registry). The image also **stamps its own build identity** — the commit id plus a "dirty" marker when there are uncommitted changes — detected at build time from the source's git history, and a plain local `docker build .` produces the same stamped result with no extra arguments. That identifier (plus an optional env-provided postfix) is shown in **every webpage and email footer**, making it trivial to tell which build is running in production.
- **Automated tests, linting, formatting, and templated mail**: a pytest suite (31 tests, incl. lint and formatting guards) covers the matching engine, registration flow, the self-service confirm/decline/.ics flows (including group dissolution with cancellation mail), the email footers, the dual-part (text + HTML) mail pipeline, and the mail-sending path, and **ruff** — both linter and formatter — now runs over the code in CI and as part of the test suite; all of it gates the Docker build. Outgoing emails are **dual-part (plain text + HTML) Jinja templates** (`templates/mail/`) rather than hand-joined strings, so the message wording is easy to review and change without touching code logic; they are sent with **real RFC 5322 headers** (`From`/`To`/`Subject` set properly) as **UTF-8** `multipart/alternative` messages, so em-dashes and accented nicknames survive and clients can pick the part they prefer. A **shared stylesheet** (`static/chatmatch.css.j2`) is inlined in both the web base template and the HTML mail part, so the theme (colors, spacing) stays consistent across web and mail. The **greeting name** is configurable via `CHATMATCH_GREETING_NAME` so operators can re-brand the sender. Self-service and calendar (.ics) links in mails are **absolute URLs** when `CHATMATCH_BASE_URL` is configured, so they are clickable directly from the inbox, and the calendar link in the slot mail pins to the specific conversation via `?slot=<id>`.

---

## 5. Risks & decisions needed from you

1. **The schedule is hard-coded for 27–30 Dec 2026 (40C3) — correct for the next event, but a code change for every one after.** It was originally written for 39C3 / 27–30 Dec 2025 and has been updated to 2026; past windows are deliberately ignored, so once 2026-12-30 has passed the app will form zero matches until the dates are changed again. *(b)* Should dates/times be editable configuration instead of baked into code? — this decides whether each new event is a one-line setting or a code change + rebuild.
2. **The participant experience is now complete: confirm/decline and calendar are in.** Matched people get a personal link to a self-service page (F6) where they can confirm, decline, download the .ics (F7) — or subscribe their calendar app to the feed — and the match email itself now carries the **.ics link directly** plus the personal self-service link; declining below the minimum dissolves the group and notifies the rest (F8/F10). *(Was the biggest remaining user-facing gap — now addressed.)* The token is the only credential, so the "keep your link private" note matters.
3. **Overflow beyond five is unhandled.** More than five people wanting one slot leaves the extras unmatched forever (they never spill to the next slot). Decide: implement the "next available slot" rule from your spec, or consciously accept a hard cap of one group per slot.
4. **Timezone relies on the machine's clock — at both run time *and* build time.** All times are only correct if the machine is set to **Europe/Berlin**, and this now matters in two places: the running service (meeting "past/future" logic), and **any machine that renders an email** — times in the mail are computed from the server's local timezone. So the Docker image should be built with `TZ=Europe/Berlin` (or run on a Berlin-timezone host). Also note: the repo defines how to *build* the image but not *where/what actually runs it* — worth confirming the hosting so we can pin the timezone correctly.
5. **A powerful endpoint that mass-emails.** There is a web address that forces a re-match of **everyone** and mass-emails them. It is now protected by an `Authorization` header that must equal the `CHATMATCH_RECALC_SECRET` environment value (constant-time comparison, 401 when the secret is unset) and is intended to be triggered from a cronjob via `curl`. It's also the only "organizer tool" — because no real admin view exists yet. Ideally we still build a simple organizer dashboard (view groups, safely re-match).
6. **Nothing guards the matching logic.** There are no automated tests, and CI publishes an image on every push with no test step. For a time-critical event that's a reliability risk: a careless change could break matching without anything catching it. *(Addressed: a pytest suite (31 tests) plus ruff lint and format checks now cover the matching engine, registration flow, the self-service confirm/decline/.ics flows, the email footers, and the mail-sending path (dual-part text+HTML, proper headers, absolute self-service + calendar links, configurable greeting, shared CSS), and CI runs all of it before publishing images — see §6.)*
7. **Scale ceiling is fine but single-box.** Good for ≤200 on one instance; the database does not tolerate many machines writing at once, so keep it single-instance (or we add safeguards if you expect more).

---

## 6. Suggested next steps (prioritized)

1. **Confirm the next event date and make the schedule configurable** — unblocks *everything* else. *(Blocker)*
2. **Wire up real email + add accept/decline links and an .ics attachment** to the match email. *(Highest user value)*
3. **Lock down operations:** password-protect (or properly build) the organizer/re-match function; confirm hosting + Berlin timezone.
4. **Decide and implement the overflow rule** for >5 people on one slot (or document the cap).
5. **~~Add a self-service page~~ — done.** Each person's private token now drives a self-service page (F6) for status, confirm/decline, and .ics download / calendar subscription (F7); declining below the minimum dissolves the group and notifies the remaining members (F8/F10). Cancellation no longer depends on re-filling the whole form. The match email now also links the .ics directly (pinned to the slot).
6. **~~Add a small automated test around the matching logic + a CI test step~~ — done.** A pytest suite (`tests/`, 31 tests incl. lint and format guards) now covers the matching engine, registration flow, the self-service flows, the mail-sending path (dual-part text+HTML, RFC 5322 headers, absolute self-service + calendar links, configurable greeting via `CHATMATCH_GREETING_NAME`, shared CSS in web + mail), and endpoints (including the recalc-secret auth, the email build-identifier footers, and a multi-slot regression guard), and ruff lint and format checks run alongside it. All of it runs in a `test` job that gates the Docker `build` job (`needs: test`) so no image is published while they fail.
7. **~~Group-failure messaging~~ — done.** When a group falls below the minimum, remaining members are emailed a cancellation notice (F10) and the freed slots are returned to the pool (F8). Remaining polish: the match email could attach the .ics directly and name a concrete room/address.

---

### Small glossary

- **Container / Docker:** a self-contained package of the app and everything it needs to run; makes deployment portable and repeatable.
- **.ics / calendar subscription:** a standard file/link that lets a phone or work calendar add (or keep in sync) an event automatically.
- **SMTP / mail server:** the service the app hands emails to for delivery; must be configured with real credentials before actual emails will send.
- **CI / GitHub Actions:** the automated pipeline that builds and publishes the container image on every change to `main`.
- **Build identifier / "dirty" marker:** a short stamp (commit id, plus a "dirty" suffix if the source had uncommitted changes) baked into the image at build time and shown in page/email footers — a quick way to verify which build is live.
- **pytest:** the Python test framework; the project's automated test suite runs it in CI before any image is published.

*First prepared from a direct review of the code against `spec.md`; updated 17 Dec 2026 to reflect the test suite, self-identifying builds, and templated emails.*
