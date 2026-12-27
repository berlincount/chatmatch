#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Render every web page and mail template to HTML + PNG for visual inspection.

Ad-hoc tooling — deliberately NOT part of the pytest suite (needs playwright +
a chromium download; run `uv sync --group dev` state aside, invoke as:

    uv run --with playwright -- python -m playwright install chromium   # once
    uv run --with playwright -- python render-preview.py [output-dir]

Outputs per artifact under <output-dir>:
    <name>.html  — the exact document that was screenshotted (open/diff-able)
    <name>.png   — full-page screenshot at desktop and phone widths
"""

import os
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(_ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="chatmatch-preview-"))
os.environ["DATABASE_URI"] = "sqlite:///" + (_TMP / "preview.sqlite3").as_posix()
# SESSION_DIR must be absolute: Flask resolves relative config paths against the
# app root, so a bare "sessions" would leak flash state from other checkouts.
os.environ["SESSION_DIR"] = (_TMP / "sessions").as_posix()
os.environ.pop("DEBUG", None)
os.environ["SECRET_KEY"] = "preview-secret"
os.environ["CHATMATCH_BASE_URL"] = "http://localhost:8080"
os.environ["COMMIT_ID"] = "deadbee"  # make the footer identifier visible

import datetime  # noqa: E402

from playwright.sync_api import sync_playwright  # noqa: E402

import app as cm  # noqa: E402

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else _ROOT / "preview-out"
OUT.mkdir(parents=True, exist_ok=True)


def make_app():
    a = cm.create_app()
    a.config["WTF_CSRF_ENABLED"] = False
    return a


def seed(a):
    """Create demo data: topic + future slots (so the registration calendar shows
    enabled checkboxes) and two confirmed matched users with magic tokens."""
    now = int(datetime.datetime.now().timestamp())
    magics = []
    with a.app_context():
        db = cm.db.session
        select = cm.db.select
        sysu = db.execute(select(cm.User).where(cm.User.nickname == "system")).scalars().first()
        sys_id = sysu.id

        topic = (
            db.execute(select(cm.Topic).where(cm.Topic.topic == "Cohabitation")).scalars().first()
        )
        # A couple of future slots so the form's checkbox grid isn't all-disabled.
        for off in (1, 2):
            s = cm.Slot()
            s.topic = topic.id
            s.start_time = now + off * 86400
            s.duration = 1800
            s.creator = sys_id
            s.create_time = now
            db.add(s)
        db.commit()

        for i, (nick, email) in enumerate(
            [("alice", "alice@example.com"), ("bob", "bob@example.com")]
        ):
            u = cm.User()
            u.nickname = nick
            u.email = email
            u.magic = cm.new_magic()
            u.create_time = now
            db.add(u)
            db.commit()
            m = cm.Match()
            m.slot = _latest_slot(db, topic.id).id
            m.user = u.id
            m.create_time = now + i
            m.confirmed = True
            m.confirm_time = now
            m.cancel_time = None
            db.add(m)
            magics.append((cm.magic_to_str(u.magic), nick))
        db.commit()
    # The lru_cache on fetch_slots would serve the pre-seed (all-past) grid.
    cm.fetch_topics.cache_clear()
    cm.fetch_slots.cache_clear()
    return magics


def _latest_slot(db, topic_id):
    return (
        db.execute(
            cm.db.select(cm.Slot)
            .where(cm.Slot.topic == topic_id)
            .order_by(cm.Slot.start_time.desc())
        )
        .scalars()
        .first()
    )


def mail_contexts(a, magics):
    """Render all three mails (text + html) with realistic demo content."""
    ctx = {}
    with a.app_context():
        db = cm.db.session
        topic = (
            db.execute(cm.db.select(cm.Topic).where(cm.Topic.topic == "Cohabitation"))
            .scalars()
            .first()
        )
        slot = _latest_slot(db, topic.id)
        start = datetime.datetime.fromtimestamp(slot.start_time)
        end = start + datetime.timedelta(seconds=slot.duration)
        timeslot = "%s-%s" % (start.strftime("%d.%m.%Y %H:%M"), end.strftime("%H:%M"))
        magic, nick = magics[0]

        class FakeUser:
            def __init__(self, magic, nickname):
                self.magic = magic
                self.nickname = nickname
                self.email = "%s@example.com" % nickname

        u = FakeUser(magic, nick)
        ss_url = "http://localhost:8080/s/%s" % magic
        footer = cm.get_mail_footer() or "ChatMatch (deadbee)"
        ctx["topic"] = cm.render_mail(
            "topic_mail",
            user=u,
            topic=topic,
            slot_lines=[timeslot],
            ss_url=ss_url,
            cal_url=ss_url + "/calendar.ics",
            mail_footer=footer,
        )
        ctx["slot"] = cm.render_mail(
            "slot_mail",
            topic=topic,
            timeslot=timeslot,
            nicknames=["alice", "bob"],
            ss_url=ss_url,
            cal_url=ss_url + "/calendar.ics?slot=%d" % slot.id,
            mail_footer=footer,
        )
        ctx["group-cancelled"] = cm.render_mail(
            "group_cancelled_mail",
            user=u,
            topic=topic,
            timeslot=timeslot,
            ss_url=ss_url,
            mail_footer=footer,
        )
    return ctx


class Server:
    """Throwaway WSGI server on a free port so pages load /static/... assets.

    page.set_content() documents have an about:blank base URL and every static
    reference 404s — web pages would render unstyled, hiding real bugs."""

    def __init__(self, flask_app):
        import socket
        import threading
        from wsgiref.simple_server import make_server, WSGIRequestHandler

        class Quiet(WSGIRequestHandler):
            def log_message(self, *args):
                pass

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = make_server("127.0.0.1", self.port, flask_app.wsgi_app, handler_class=Quiet)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.port


def capture(page, name, url=None, html=None):
    """Save <name>.html + desktop/phone PNGs; return sanity metrics."""
    if url:
        page.goto(url, wait_until="networkidle")
        doc = page.content()
    else:
        page.set_content(html, wait_until="load")
        doc = html
    (OUT / ("%s.html" % name)).write_text(doc, encoding="utf-8")

    facts = {}
    for width in (900, 390):
        page.set_viewport_size({"width": width, "height": 800})
        try:
            facts["h%d" % width] = page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth + 1"
            )
        except Exception as e:  # metrics are best-effort
            facts["error"] = str(e)

    for width, suffix in ((900, ""), (390, "-phone")):
        page.set_viewport_size({"width": width, "height": 800})
        page.screenshot(path=str(OUT / ("%s%s.png" % (name, suffix))), full_page=True)

    status = []
    if facts.get("h900"):
        status.append("H-OVERFLOW@desktop")
    if facts.get("h390"):
        status.append("H-OVERFLOW@phone")
    print("%-28s %s" % (name, " ".join(status) or "ok"))
    return facts


def main():
    a = make_app()
    magics = seed(a)
    mails = mail_contexts(a, magics)

    with Server(a) as srv:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 900, "height": 800})

            # --- web pages (through the real server so assets load) ---
            capture(page, "web-index", url=srv.base + "/")
            capture(page, "web-admin", url=srv.base + "/admin")
            for magic, nick in magics:
                capture(page, "web-selfservice-%s" % nick, url=srv.base + "/s/%s" % magic)

            # --- mail HTML parts (self-contained; inline CSS only) ---
            for name, (_text, html) in mails.items():
                capture(page, "mail-%s" % name, html=html)

            browser.close()

    # Dump the plain-text parts next to the HTML for wording review.
    for name, (text, _html) in mails.items():
        (OUT / ("%s.txt" % ("mail-%s" % name))).write_text(text, encoding="utf-8")

    print("\nOutput in %s — open the .html/.png files to inspect." % OUT)


if __name__ == "__main__":
    main()
