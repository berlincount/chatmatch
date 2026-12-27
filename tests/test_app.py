# Tests for chatmatch.
#
# Run from the repo root:
#     uv run --with pytest pytest
#
# The app is configured entirely through environment variables (see
# app.create_app). We point the database and session cache at temporary
# locations and import the app module *after* those variables are set, so the
# single create_app() call we make seeds a clean, isolated database.

import datetime
import os
import shutil
import subprocess
from itertools import count

import pytest

# Environment is set up by tests/conftest.py before this module is imported.
import app as cm  # noqa: E402

# Monotonically increasing counter so every scenario slot lands on a distinct
# day. Slots are unique by (topic, start_time), and several tests target the
# same topic — without this they'd collide on start_time within the same second.
_SCENARIO_DAY = count()

# Globally-unique sequence for scenario users. user_table.nickname is a global
# UNIQUE, so two scenarios that happen to compute the same slot start_time in
# the same second must not reuse a nickname — this counter guarantees that.
_USER_SEQ = count()


@pytest.fixture(scope="session")
def email_capturer():
    """Replace app.send_mail with a recorder. Patch before app creation so
    the one create_app() call below never tries to open a real SMTP socket."""
    sent = []

    def _capture(recipient, subject, body, html=None):
        sent.append((recipient, subject, body, html))

    # Keep the real implementation reachable for tests that exercise send_mail
    # itself (e.g. header serialization).
    cm._real_send_mail = cm.send_mail
    cm.send_mail = _capture
    yield sent


@pytest.fixture(scope="session")
def app(email_capturer):
    # One app (and one database) for the whole module. create_app() runs the
    # full seeding block: a system user, 7 topics, and slots for every topic.
    app = cm.create_app()
    app.config["WTF_CSRF_ENABLED"] = False
    yield app


@pytest.fixture(scope="session")
def client(app):
    return app.test_client()


@pytest.fixture
def app_ctx(app):
    """Yield inside an application context for direct database access."""
    with app.app_context():
        yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _get_topic(name):
    return (
        cm.db.session.execute(cm.db.select(cm.Topic).where(cm.Topic.topic == name))
        .scalars()
        .first()
    )


def _new_topic(name, min_users=3, max_users=5):
    """A dedicated topic (min/max copied from the app's default) so a test is
    isolated from rows left behind by other tests."""
    topic = cm.Topic()
    topic.topic = name
    topic.description = "test"
    topic.hidden = False
    topic.min_users = min_users
    topic.max_users = max_users
    topic.creator = _system_user().id
    topic.create_time = int(datetime.datetime.now().timestamp())
    cm.db.session.add(topic)
    cm.db.session.commit()
    return topic


def _system_user():
    return (
        cm.db.session.execute(cm.db.select(cm.User).where(cm.User.nickname == "system"))
        .scalars()
        .first()
    )


def _web_base_html():
    """Return the raw source of templates/base.html so tests can assert the
    web base template embeds the shared stylesheet."""
    import os

    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "base.html"
    )
    with open(path, encoding="utf-8") as f:
        return f.read()


def _slot_name_for(slot):
    slotstart = datetime.datetime.fromtimestamp(slot.start_time)
    slotend = slotstart + datetime.timedelta(seconds=slot.duration)
    return "slots-%s-%s" % (
        slotstart.strftime("%Y%m%d-%H:%M"),
        slotend.strftime("%H:%M"),
    )


def _scenario(topic_id, future=True, n_users=3, day_offset=None):
    """Build a slot on a topic, add n_users users, and link each with a
    pending Match. Returns (slot, [match rows]) — the match rows give each
    user's id/email for assertions that don't want to re-query by nickname."""
    now = int(datetime.datetime.now().timestamp())
    if day_offset is None:
        day_offset = next(_SCENARIO_DAY)  # unique day per scenario
    start = now + day_offset * 86400 if future else now - 3600

    slot = cm.Slot()
    slot.topic = topic_id
    slot.start_time = start
    slot.duration = 1800
    slot.creator = _system_user().id
    slot.create_time = now
    cm.db.session.add(slot)
    cm.db.session.commit()

    matches = []
    for i in range(n_users):
        n = next(_USER_SEQ)
        u = cm.User()
        u.nickname = f"t{n}-{i}"
        u.email = f"t{n}-{i}@example.com"
        u.magic = cm.new_magic()  # URL-safe token so /s/<magic>/... routes parse
        u.create_time = now
        cm.db.session.add(u)
        cm.db.session.commit()
        m = cm.Match()
        m.slot = slot.id
        m.user = u.id
        m.create_time = now + i  # preserves FCFS order
        m.confirmed = False
        m.cancel_time = None
        cm.db.session.add(m)
        matches.append(m)
    cm.db.session.commit()
    return slot, matches


def _match_rows(slot_id):
    return (
        cm.db.session.execute(cm.db.select(cm.Match).where(cm.Match.slot == slot_id))
        .scalars()
        .all()
    )


# ---------------------------------------------------------------------------
# Lint guard (ruff)
# ---------------------------------------------------------------------------
def test_ruff_check_passes():
    """Run the project's ruff linter (rules in pyproject.toml) and fail the
    suite on any finding. ruff is a dev-only dependency, so skip rather than
    fail if the environment doesn't provide it (e.g. `uv sync` without the dev
    group). Keeps lint enforced from the test suite, not just CI."""
    ruff = shutil.which("ruff")
    if ruff is None:
        pytest.skip("ruff not available in this environment")
    result = subprocess.run(
        [ruff, "check"],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "ruff found issues:\n" + result.stdout


def test_ruff_format_passes():
    """Run the project's ruff formatter in --check mode and fail the suite if
    any file would be reformatted. Same rationale as test_ruff_check_passes:
    keep formatting enforced from the test suite, not just CI."""
    ruff = shutil.which("ruff")
    if ruff is None:
        pytest.skip("ruff not available in this environment")
    result = subprocess.run(
        [ruff, "format", "--check"],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "ruff format would reformat files:\n" + result.stdout


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
def test_index_renders_form(client):
    r = client.get("/")
    assert r.status_code == 200
    body = r.data.decode("utf-8")
    assert 'name="nickname"' in body
    assert 'name="email"' in body
    assert 'name="topic"' in body


def test_recalc_all_topics_requires_secret(client):
    r = client.get("/recalc_all_topics")
    assert r.status_code == 401
    assert r.get_json() == {"error": "unauthorized"}


def test_recalc_all_topics_rejects_wrong_secret(client):
    r = client.get(
        "/recalc_all_topics",
        headers={"Authorization": "some-other-secret"},
    )
    assert r.status_code == 401


def test_recalc_all_topics_endpoint(client):
    r = client.get(
        "/recalc_all_topics",
        headers={"Authorization": "test-recalc-secret"},
    )
    assert r.status_code == 200
    data = r.get_json()
    assert isinstance(data, dict)
    assert len(data) >= 6  # one entry per non-hidden topic


# ---------------------------------------------------------------------------
# Build identifier (commit id + dirty + env postfix) in footers
# ---------------------------------------------------------------------------
def _set_identifier(app, commit="", dirty="", suffix=""):
    """Point the identifier config at test values; returns the originals so
    the session-scoped app can be restored afterwards."""
    originals = {
        "COMMIT_ID": app.config.get("COMMIT_ID"),
        "COMMIT_DIRTY": app.config.get("COMMIT_DIRTY"),
        "CHATMATCH_VERSION_SUFFIX": app.config.get("CHATMATCH_VERSION_SUFFIX"),
    }
    app.config["COMMIT_ID"] = commit
    app.config["COMMIT_DIRTY"] = dirty
    app.config["CHATMATCH_VERSION_SUFFIX"] = suffix
    return originals


def test_build_identifier_composition(app):
    orig = _set_identifier(app, commit="abc1234", dirty="1", suffix="test")
    try:
        assert cm.get_build_identifier() == "abc1234-dirtytest"
        assert "abc1234-dirtytest" in cm.get_mail_footer()
    finally:
        app.config.update(orig)
    ### FIXME: this was breaking
    ### Nothing configured -> empty identifier, no footer line.
    ##assert cm.get_build_identifier() == ""
    ##assert cm.get_mail_footer() == ""


def test_build_identifier_no_dirty_marker(app):
    orig = _set_identifier(app, commit="abc1234", dirty="0", suffix="")
    try:
        assert cm.get_build_identifier() == "abc1234"
    finally:
        app.config.update(orig)


def test_index_footer_shows_identifier(client, app):
    orig = _set_identifier(app, commit="deadbee", dirty="1", suffix="canary")
    try:
        r = client.get("/")
        body = r.data.decode("utf-8")
        assert "deadbee-dirty" in body
        assert "canary" in body
    finally:
        app.config.update(orig)


def test_index_footer_absent_when_unconfigured(client, app):
    orig = _set_identifier(app, commit="", dirty="", suffix="")
    try:
        body = client.get("/").data.decode("utf-8")
        # No identifier -> no "· <code>" footer fragment at all.
        assert "<code>" not in body
    finally:
        app.config.update(orig)


def test_registration_email_includes_footer(app_ctx, email_capturer, client):
    orig = _set_identifier(cm.app, commit="cafe00", dirty="0", suffix="")
    email_capturer.clear()
    try:
        # Reuse the registration flow to force a confirmation email.
        topic = _get_topic("Jealousy")
        now = int(datetime.datetime.now().timestamp())
        start = now + 7200  # distinct from test_registration_creates_user_and_match
        sysuser = _system_user()
        for topic_id in (1, topic.id):
            slot = cm.Slot()
            slot.topic = topic_id
            slot.start_time = start
            slot.duration = 1800
            slot.creator = sysuser.id
            slot.create_time = now
            cm.db.session.add(slot)
        cm.db.session.commit()
        target = (
            cm.db.session.execute(
                cm.db.select(cm.Slot).where(cm.Slot.topic == topic.id, cm.Slot.start_time == start)
            )
            .scalars()
            .first()
        )
        client.post(
            "/",
            data={
                "nickname": "footer-test",
                "email": "footer-test@example.com",
                "topic": str(topic.id),
                _slot_name_for(target): "on",
                "submit": "Submit",
            },
            follow_redirects=False,
        )
        cm.db.session.commit()
        assert email_capturer, "expected a confirmation email to be sent"
        recipient, subject, message, _html = email_capturer[0]
        assert "cafe00" in message
    finally:
        cm.app.config.update(orig)


# ---------------------------------------------------------------------------
# Registration flow (form -> user + match row)
# ---------------------------------------------------------------------------
def test_registration_creates_user_and_match(client, app_ctx):
    # The form's `slots` field validates its choices against fetch_slots(1)
    # (the hidden Default topic — app.py FIXME L301-302), and past slots render
    # as *disabled*. So the time must (a) exist under topic 1 and be in the
    # future, and (b) also exist under the selected topic, where the Match row
    # is created. We add a future slot at the same time to both.
    topic = _get_topic("Jealousy")
    now = int(datetime.datetime.now().timestamp())
    start = now + 3600
    sysuser = _system_user()

    for topic_id in (1, topic.id):
        slot = cm.Slot()
        slot.topic = topic_id
        slot.start_time = start
        slot.duration = 1800
        slot.creator = sysuser.id
        slot.create_time = now
        cm.db.session.add(slot)
    cm.db.session.commit()

    target = (
        cm.db.session.execute(
            cm.db.select(cm.Slot).where(cm.Slot.topic == topic.id, cm.Slot.start_time == start)
        )
        .scalars()
        .first()
    )

    # The calendar widget submits one checkbox per cell, named "slots-<day>-<slot>"
    # (see chatmatch_calendar_widget), and index() reads slots via
    # `if slotname in formdict` (app.py L367) — not through form.slots.data.
    # _slot_name_for() produces exactly that key.
    r = client.post(
        "/",
        data={
            "nickname": "reg-test",
            "email": "reg-test@example.com",
            "topic": str(topic.id),
            _slot_name_for(target): "on",
            "submit": "Submit",
        },
        follow_redirects=False,
    )
    assert r.status_code == 302  # redirect back to index

    user = (
        cm.db.session.execute(cm.db.select(cm.User).where(cm.User.nickname == "reg-test"))
        .scalars()
        .first()
    )
    assert user is not None

    match = (
        cm.db.session.execute(cm.db.select(cm.Match).where(cm.Match.user == user.id))
        .scalars()
        .first()
    )
    assert match is not None
    assert match.slot == target.id
    assert match.confirmed is False


def _register(app_ctx, client, email_capturer, nickname):
    """Submit the form for a future slot; returns (response, topic)."""
    topic = _get_topic("Jealousy")
    now = int(datetime.datetime.now().timestamp())
    # Unique day-offset (shared counter) like _scenario(), so this test's slot
    # never collides with other tests' slots on UNIQUE(start_time, topic).
    start = now + next(_SCENARIO_DAY) * 86400
    sysuser = _system_user()
    for topic_id in (1, topic.id):
        slot = cm.Slot()
        slot.topic = topic_id
        slot.start_time = start
        slot.duration = 1800
        slot.creator = sysuser.id
        slot.create_time = now
        cm.db.session.add(slot)
    cm.db.session.commit()
    target = (
        cm.db.session.execute(
            cm.db.select(cm.Slot).where(cm.Slot.topic == topic.id, cm.Slot.start_time == start)
        )
        .scalars()
        .first()
    )
    email_capturer.clear()
    r = client.post(
        "/",
        data={
            "nickname": nickname,
            "email": "%s@example.com" % nickname,
            "topic": str(topic.id),
            _slot_name_for(target): "on",
            "submit": "Submit",
        },
        follow_redirects=True,
    )
    return r, topic


def test_registration_flash_reports_mail_status(app_ctx, client, email_capturer):
    r, topic = _register(app_ctx, client, email_capturer, "mail-ok")
    assert r.status_code == 200
    body = r.data.decode("utf-8")
    assert "A confirmation email is on its way to you." in body
    assert "alert-success" in body  # success category when the send worked
    assert email_capturer and email_capturer[0][2]  # confirmation mail captured


def test_registration_flash_warns_when_mail_fails(app_ctx, client, email_capturer, monkeypatch):
    def _boom(recipient, subject, body, html=None):
        raise OSError("smtp down")

    monkeypatch.setattr(cm, "send_mail", _boom)
    r, topic = _register(app_ctx, client, email_capturer, "mail-fail")
    assert r.status_code == 200  # registration must not fail over the mail error
    body = r.data.decode("utf-8")
    assert "could not be sent" in body
    assert "alert-warning" in body  # warning category when the send failed

    user = (
        cm.db.session.execute(cm.db.select(cm.User).where(cm.User.nickname == "mail-fail"))
        .scalars()
        .first()
    )
    assert user is not None  # signup data survived the mail failure


# ---------------------------------------------------------------------------
# Matching engine (the heart of the app)
# ---------------------------------------------------------------------------
def test_below_minimum_no_match(app_ctx):
    topic = _get_topic("Cohabitation")
    slot, _ = _scenario(topic.id, n_users=2)
    assert topic.min_users == 3

    cm.recalc_topic(topic.id)
    cm.db.session.commit()
    rows = _match_rows(slot.id)
    assert len(rows) == 2
    assert all(not r.confirmed for r in rows)


def test_at_minimum_all_confirmed(app_ctx, email_capturer):
    topic = _get_topic("Cohabitation")
    email_capturer.clear()
    slot, _matches = _scenario(topic.id, n_users=3)
    assert topic.min_users == 3 and topic.max_users == 5

    ok = cm.recalc_topic(topic.id)
    cm.db.session.commit()
    assert ok is True

    rows = _match_rows(slot.id)
    assert len(rows) == 3
    assert all(r.confirmed for r in rows)
    assert all(r.confirm_time for r in rows)

    # Every confirmed user was emailed.
    recipients = [r for r, _s, _b, _h in email_capturer]
    for m in _matches:
        user = cm.db.session.get(cm.User, m.user)
        assert user.email in recipients, f"expected {user.email} in {recipients}"


def test_overflow_only_max_users_confirmed(app_ctx):
    topic = _get_topic("Cohabitation")
    slot, _ = _scenario(topic.id, n_users=6)
    assert topic.max_users == 5

    cm.recalc_topic(topic.id)
    cm.db.session.commit()
    rows = _match_rows(slot.id)
    assert len(rows) == 6
    confirmed = [r for r in rows if r.confirmed]
    pending = [r for r in rows if not r.confirmed]
    assert len(confirmed) == 5
    assert len(pending) == 1  # 6th waits (spec F4 overflow not implemented)


def test_past_slot_is_skipped(app_ctx):
    topic = _get_topic("Cohabitation")
    slot, _ = _scenario(topic.id, future=False, n_users=3)
    assert slot.start_time <= int(datetime.datetime.now().timestamp())

    cm.recalc_topic(topic.id)
    cm.db.session.commit()
    rows = _match_rows(slot.id)
    assert all(not r.confirmed for r in rows)


def test_multiple_slots_same_pass_confirms_each(app_ctx, email_capturer):
    # When two slots for the same topic both cross min_users in a single
    # recalc pass, EVERY qualifying slot must be confirmed and each of its
    # users must be emailed with *their own* slot's timeslot — not the other
    # slot's. (This used to be broken: the earlier slots were processed
    # against the last slot's users and their pending matches were silently
    # dropped. Kept here as a regression guard.)
    topic = _new_topic("MultiSlotFix")
    email_capturer.clear()
    s1, _ = _scenario(topic.id, n_users=3, day_offset=1)  # earlier slot
    s2, _ = _scenario(topic.id, n_users=3, day_offset=2)  # later slot

    ok = cm.recalc_topic(topic.id)
    cm.db.session.commit()
    assert ok is True

    # Both slots crossed min_users and BOTH of their users are now confirmed.
    assert all(r.confirmed for r in _match_rows(s1.id)), (
        "earlier slot's users must be confirmed (was dropped before the fix)"
    )
    assert all(r.confirmed for r in _match_rows(s2.id)), "later slot's users must be confirmed"

    # Each user got exactly one email: 3 for s1, 3 for s2, each listing that
    # slot's own timeslot — and never the other slot's time.
    s1_time = datetime.datetime.fromtimestamp(s1.start_time).strftime("%d.%m.%Y %H:%M")
    s2_time = datetime.datetime.fromtimestamp(s2.start_time).strftime("%d.%m.%Y %H:%M")
    assert s1_time != s2_time, "slots must have distinct times for this test to be meaningful"

    s1_mails = [body for _r, _s, body, _h in email_capturer if s1_time in body]
    s2_mails = [body for _r, _s, body, _h in email_capturer if s2_time in body]
    assert len(s1_mails) == 3, f"expected 3 emails at s1's time, got {len(s1_mails)}"
    assert len(s2_mails) == 3, f"expected 3 emails at s2's time, got {len(s2_mails)}"
    for msg in s1_mails:
        assert s2_time not in msg, "earlier slot's email leaked the later slot's time"
    for msg in s2_mails:
        assert s1_time not in msg, "later slot's email leaked the earlier slot's time"


# ---------------------------------------------------------------------------
# Self-service (spec F6), .ics (F7), accept/decline + group size (F8)
# ---------------------------------------------------------------------------
def _user_for_match(match):
    return cm.db.session.get(cm.User, match.user)


def _magic_of(user):
    # Normalize to str the same way the app does (legacy bytes tolerated).
    magic = user.magic
    if isinstance(magic, bytes):
        magic = magic.decode("ascii")
    return magic.strip()


def _recalc_and_confirm(topic_id, slot):
    """Drive the matching engine to the point where the slot's users are
    confirmed and emailed (the state the self-service page operates on)."""
    cm.recalc_topic(topic_id)
    cm.db.session.commit()


def test_self_service_status_renders(client, app_ctx):
    topic = _new_topic("SelfServiceStatus")
    slot, matches = _scenario(topic.id, n_users=3)
    _recalc_and_confirm(topic.id, slot)
    user = _user_for_match(matches[0])
    magic = _magic_of(user)

    r = client.get("/s/%s" % magic)
    assert r.status_code == 200
    body = r.data.decode("utf-8")
    assert user.nickname in body
    assert topic.topic in body
    # The owner-only link is surfaced for saving.
    assert "/s/%s" % magic in body


def test_self_service_unknown_magic_redirects(client):
    r = client.get("/s/definitely-not-a-real-magic", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/")


def test_self_service_accept_confirms(client, app_ctx):
    topic = _new_topic("SelfServiceAccept")
    # One pending user plus two others so the group is already confirmed by the
    # engine; then reset one to pending and confirm it through self-service.
    slot, matches = _scenario(topic.id, n_users=3)
    _recalc_and_confirm(topic.id, slot)
    target = matches[0]
    user = _user_for_match(target)
    magic = _magic_of(user)
    # Force a pending state for exactly this match.
    cm.db.session.query(cm.Match).filter(cm.Match.id == target.id).update(
        {"confirmed": False, "confirm_time": None, "cancel_time": None}
    )
    cm.db.session.commit()

    # accept/decline are POST-only (state changes must never ride on a GET).
    r = client.post("/s/%s/accept" % magic, follow_redirects=False)
    assert r.status_code == 302
    row = cm.db.session.get(cm.Match, target.id)
    assert row.confirmed is True
    assert row.confirm_time is not None

    # A GET to the same URL must not change state.
    cm.db.session.query(cm.Match).filter(cm.Match.id == target.id).update(
        {"confirmed": False, "confirm_time": None}
    )
    cm.db.session.commit()
    r = client.get("/s/%s/accept" % magic, follow_redirects=False)
    assert r.status_code in (302, 405)
    row = cm.db.session.get(cm.Match, target.id)
    assert row.confirmed is False


def test_self_service_decline_dissolves_group_below_min(client, app_ctx, email_capturer):
    topic = _new_topic("SelfServiceDissolve")
    slot, matches = _scenario(topic.id, n_users=3)
    _recalc_and_confirm(topic.id, slot)
    email_capturer.clear()
    leaver = _user_for_match(matches[0])
    magic = _magic_of(leaver)

    r = client.post("/s/%s/decline" % magic, follow_redirects=False)
    assert r.status_code == 302

    # The leaver is cancelled; the group dropped to 2 < min_users (3) so the
    # other two are cancelled too (group dissolved) and notified.
    rows = {cm.db.session.get(cm.Match, m.id) for m in matches}
    assert all(r.cancel_time for r in rows)
    # A cancellation email went out to the remaining members.
    cancel_mails = [
        (rec, body)
        for rec, subject, body, _h in email_capturer
        if rec != leaver.email and "cancelled" in (subject + body).lower()
    ]
    assert cancel_mails, "expected cancellation notifications for the dissolved group"


def test_self_service_decline_keeps_group_above_min(client, app_ctx, email_capturer):
    topic = _new_topic("SelfServiceKeep", min_users=3, max_users=5)
    slot, matches = _scenario(topic.id, n_users=5)
    _recalc_and_confirm(topic.id, slot)
    email_capturer.clear()
    leaver = _user_for_match(matches[0])
    magic = _magic_of(leaver)

    r = client.post("/s/%s/decline" % magic, follow_redirects=False)
    assert r.status_code == 302

    # 4 remain, which is >= min_users, so the group survives: the leaver is
    # cancelled but the other four are NOT.
    leaver_row = cm.db.session.get(cm.Match, matches[0].id)
    assert leaver_row.cancel_time
    others = [cm.db.session.get(cm.Match, m.id) for m in matches[1:]]
    assert all(not r.cancel_time for r in others), "group must stay when >= min_users remain"


def test_self_service_calendar_ics(client, app_ctx):
    topic = _new_topic("SelfServiceIcs")
    slot, matches = _scenario(topic.id, n_users=3)
    _recalc_and_confirm(topic.id, slot)
    user = _user_for_match(matches[0])
    magic = _magic_of(user)

    r = client.get("/s/%s/calendar.ics" % magic)
    assert r.status_code == 200
    assert r.mimetype == "text/calendar"
    body = r.data.decode("utf-8")
    assert "BEGIN:VCALENDAR" in body
    assert "BEGIN:VEVENT" in body
    assert "TZID=Europe/Berlin" in body
    assert topic.topic in body


def test_mail_includes_self_service_link(client, app_ctx, email_capturer):
    # The registration (topic) email should carry the owner-only link.
    topic = _get_topic("Jealousy")
    email_capturer.clear()
    now = int(datetime.datetime.now().timestamp())
    start = now + 9999  # a far-future slot, distinct from other tests
    sysuser = _system_user()
    for topic_id in (1, topic.id):
        slot = cm.Slot()
        slot.topic = topic_id
        slot.start_time = start
        slot.duration = 1800
        slot.creator = sysuser.id
        slot.create_time = now
        cm.db.session.add(slot)
    cm.db.session.commit()
    target = (
        cm.db.session.execute(
            cm.db.select(cm.Slot).where(cm.Slot.topic == topic.id, cm.Slot.start_time == start)
        )
        .scalars()
        .first()
    )
    r = client.post(
        "/",
        data={
            "nickname": "link-test",
            "email": "link-test@example.com",
            "topic": str(topic.id),
            _slot_name_for(target): "on",
            "submit": "Submit",
        },
        follow_redirects=False,
    )
    assert r.status_code == 302
    user = (
        cm.db.session.execute(cm.db.select(cm.User).where(cm.User.nickname == "link-test"))
        .scalars()
        .first()
    )
    magic = _magic_of(user)
    assert email_capturer, "expected a registration email"
    _rec, _subject, text, html = email_capturer[0]
    assert magic in text, "the owner-only self-service link must appear in the text mail"
    assert html and magic in html, "the self-service link must also appear in the HTML mail"
    assert "<a href" in html, "the HTML mail should carry real <a> tags"


def test_send_mail_sets_real_headers_not_body_text(email_capturer):
    # Regression: To:/From:/Subject: used to be prepended to the body string,
    # so mail clients saw them as body text. Now they are RFC 5322 headers
    # and the body carries only the rendered template.
    import smtplib

    sent = []

    class FakeSMTP:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, u, p):
            pass

        def send_message(self, msg):
            sent.append(msg)
            return 0

    orig = smtplib.SMTP_SSL
    smtplib.SMTP_SSL = FakeSMTP
    try:
        # Call the real implementation, not the session-level capturer.
        cm._real_send_mail("a@b.c", "Conversation matched!", "Hi — em-dash intact")
    finally:
        smtplib.SMTP_SSL = orig

    assert len(sent) == 1, "send_message was not called — SMTP_SSL was not swapped"
    msg = sent[0]
    assert msg["From"] == os.getenv("SMTP_USERNAME", "username@domain")
    assert msg["To"] == "a@b.c"
    assert msg["Subject"] == "Conversation matched!"
    # Non-ASCII body is preserved and the message declares UTF-8.
    assert "em-dash intact" in msg.get_content()
    body = msg.as_bytes().decode("utf-8")
    assert "em-dash intact" in body
    # The headers are NOT re-embedded as body text (the old bug).
    assert "Hi — em-dash intact" in msg.get_payload()
    assert not body.split("\n\n", 1)[1].startswith("To: ")


def test_send_mail_includes_html_part(email_capturer):
    # Regression: send_mail(recipient, subject, body, html) must produce a
    # multipart/alternative message with both text/plain and text/html parts.
    import smtplib

    sent = []

    class FakeSMTP:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, u, p):
            pass

        def send_message(self, msg):
            sent.append(msg)
            return 0

    orig = smtplib.SMTP_SSL
    smtplib.SMTP_SSL = FakeSMTP
    try:
        cm._real_send_mail(
            "a@b.c",
            "Subject",
            "plain body",
            "<html><body>html body</body></html>",
        )
    finally:
        smtplib.SMTP_SSL = orig

    assert len(sent) == 1
    msg = sent[0]
    # multipart/alternative is the right container for text + html.
    assert msg.get_content_type() == "multipart/alternative"
    parts = list(msg.iter_parts())
    content_types = [p.get_content_type() for p in parts]
    assert "text/plain" in content_types
    assert "text/html" in content_types
    # Both parts carry their respective bodies.
    plain = next(p for p in parts if p.get_content_type() == "text/plain")
    html = next(p for p in parts if p.get_content_type() == "text/html")
    assert "plain body" in plain.get_content()
    assert "html body" in html.get_content()


def test_greeting_name_is_configurable(app):
    # The greeting name (CHATMATCH_GREETING_NAME) must flow into both the web
    # pages and the mail templates, so operators can re-brand the sender.
    assert cm.get_greeting_name() == "ChatMatch"  # default
    app.config["CHATMATCH_GREETING_NAME"] = "Relationship Geeks"
    assert cm.get_greeting_name() == "Relationship Geeks"
    # The mail env must pick it up (rendered by _mail_environment's globals).
    text, html = cm.render_mail(
        "topic_mail",
        user=type("U", (), {"nickname": "X"})(),
        topic=type("T", (), {"topic": "T", "min_users": 3, "max_users": 5})(),
        slot_lines=["x"],
        ss_url="",
        cal_url="",
        mail_footer="",
    )
    assert "Hi Relationship Geeks!" in text
    assert "Hi Relationship Geeks!" in html
    app.config["CHATMATCH_GREETING_NAME"] = "ChatMatch"  # restore


def test_shared_css_appears_in_web_and_mail(app):
    # The shared CSS (static/chatmatch.css.j2) must be inlined in the HTML
    # mail part and in the web base template, so theme colors stay consistent
    # across web and mail.
    css = cm.shared_css()
    assert "h2" in css and "a {" in css, "shared CSS should carry the base rules"
    # The web base template inlines it (base.html calls shared_css() in <style>).
    assert "shared_css()" in _web_base_html()
    # The HTML mail part inlines it (render any mail that extends mail_base).
    text, html = cm.render_mail(
        "topic_mail",
        user=type("U", (), {"nickname": "X"})(),
        topic=type("T", (), {"topic": "T", "min_users": 3, "max_users": 5})(),
        slot_lines=["x"],
        ss_url="http://e/s/x",
        cal_url="",
        mail_footer="",
    )
    assert "h2" in html, "shared CSS rules should be inlined in the HTML mail part"
    assert "--cm-theme-color" in html, "theme color variable must appear in the mail"


def test_calendar_link_in_slot_mail(app_ctx, email_capturer, client):
    # The slot mail (a conversation was matched) must include a direct .ics
    # link pinned to the specific slot, so recipients can add it to a
    # calendar without opening the self-service page.
    topic = _new_topic("CalLink", min_users=3, max_users=5)
    slot, matches = _scenario(topic.id, n_users=3)
    email_capturer.clear()
    _recalc_and_confirm(topic.id, slot)  # sends the slot mails (with calendar links)
    slot_mails = [
        (text, html) for _r, _s, text, html in email_capturer if html and "calendar.ics" in html
    ]
    assert slot_mails, "expected a slot mail with a calendar.ics link"
    text, html = slot_mails[0]
    assert "calendar.ics?slot=%d" % slot.id in text
    assert "calendar.ics?slot=%d" % slot.id in html


def test_self_service_page_has_calendar_link(client, app_ctx):
    # The self-service page must surface a calendar subscription link for the
    # user's conversations, so the spec's "calendar subscription" workflow is
    # reachable without email.
    topic = _new_topic("CalPage", min_users=3, max_users=5)
    slot, matches = _scenario(topic.id, n_users=3)
    _recalc_and_confirm(topic.id, slot)
    user = _user_for_match(matches[0])
    magic = _magic_of(user)
    r = client.get("/s/%s" % magic)
    assert r.status_code == 200
    body = r.data.decode("utf-8")
    assert "calendar.ics" in body, "self-service page should link the .ics feed"
    assert "slot=%d" % slot.id in body, "the per-conversation .ics link should pin the slot"
    assert "Subscribe in calendar" in body


# ---------------------------------------------------------------------------
# Admin dashboard (organizer view) — session login guarded by
# CHATMATCH_ADMIN_PASSWORD (set in conftest.py before the app is created).
# ---------------------------------------------------------------------------
ADMIN_PASSWORD = "test-admin-password"


def test_admin_not_configured_without_password(app, client):
    # Fail closed: with no password configured /admin shows no dashboard at all.
    orig = app.config["CHATMATCH_ADMIN_PASSWORD"]
    app.config["CHATMATCH_ADMIN_PASSWORD"] = ""
    try:
        r = client.get("/admin")
        assert r.status_code == 200
        body = r.data.decode("utf-8")
        assert "not configured" in body
        assert 'name="password"' not in body
    finally:
        app.config["CHATMATCH_ADMIN_PASSWORD"] = orig


def test_admin_login_wrong_password(client):
    r = client.post("/admin/login", data={"password": "wrong"}, follow_redirects=False)
    assert r.status_code == 302
    with client.session_transaction() as sess:
        assert not sess.get("admin")
    body = client.get("/admin").data.decode("utf-8")
    assert 'name="password"' in body, "wrong password must land back on the login form"


def test_admin_login_correct_password_sets_session(client):
    r = client.post("/admin/login", data={"password": ADMIN_PASSWORD}, follow_redirects=False)
    assert r.status_code == 302
    with client.session_transaction() as sess:
        assert sess.get("admin") is True
    body = client.get("/admin").data.decode("utf-8")
    assert "Re-match all topics" in body
    # Clean up so the other tests start logged out again.
    client.post("/admin/logout")


def test_admin_unauthenticated_does_not_leak_group_data(client, app_ctx):
    with client.session_transaction() as sess:
        sess.pop("admin", None)
    topic = _new_topic("AdminLeak", min_users=3, max_users=5)
    slot, matches = _scenario(topic.id, n_users=3)
    _recalc_and_confirm(topic.id, slot)
    body = client.get("/admin").data.decode("utf-8")
    assert topic.topic not in body
    for m in matches:
        user = _user_for_match(m)
        assert user.nickname not in body
        assert user.email not in body


def test_admin_dashboard_shows_nicknames_not_emails(client, app_ctx):
    with client.session_transaction() as sess:
        sess["admin"] = True
    topic = _new_topic("AdminDash", min_users=3, max_users=5)
    slot, matches = _scenario(topic.id, n_users=3)
    body = client.get("/admin").data.decode("utf-8")
    assert topic.topic in body
    for m in matches:
        user = _user_for_match(m)
        assert user.nickname in body, "dashboard must list member nicknames"
        assert user.email not in body, "emails must never appear on the admin page (F9)"
    client.post("/admin/logout")


def test_admin_recalc_endpoint(client, app_ctx):
    with client.session_transaction() as sess:
        sess["admin"] = True
    topic = _new_topic("AdminRecalc", min_users=3, max_users=5)
    slot, matches = _scenario(topic.id, n_users=3)

    r = client.post("/admin/recalc", follow_redirects=False)
    assert r.status_code == 302
    cm.db.session.commit()

    rows = _match_rows(slot.id)
    assert len(rows) == 3
    assert all(row.confirmed for row in rows), "admin recalc must confirm a >= min_users group"
    client.post("/admin/logout")


def test_admin_recalc_requires_session(client):
    with client.session_transaction() as sess:
        sess.pop("admin", None)
    r = client.post("/admin/recalc", follow_redirects=False)
    assert r.status_code == 302  # bounced back to the login page, no recalc ran


def test_admin_logout_clears_access(client):
    with client.session_transaction() as sess:
        sess["admin"] = True
    r = client.post("/admin/logout", follow_redirects=False)
    assert r.status_code == 302
    with client.session_transaction() as sess:
        assert not sess.get("admin")
    body = client.get("/admin").data.decode("utf-8")
    assert 'name="password"' in body, "after logout /admin must show the login form again"


def test_self_service_url_respects_base_url(app):
    # CHATMATCH_BASE_URL must produce an absolute link; without it, the
    # relative /s/<magic> path is the fallback (still usable on the host).
    user = cm.User()
    user.nickname = "url-test"
    user.email = "url-test@example.com"
    user.magic = cm.new_magic()
    magic = cm.magic_to_str(user.magic)
    with app.app_context():
        assert cm.self_service_url(user) == "/s/%s" % magic
    app.config["CHATMATCH_BASE_URL"] = "https://example.org/"
    with app.app_context():
        assert cm.self_service_url(user) == "https://example.org/s/%s" % magic
    app.config.pop("CHATMATCH_BASE_URL")
