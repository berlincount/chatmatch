#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from collections import OrderedDict

from flask import (
    Flask,
    Response,
    render_template,
    send_from_directory,
    session as flask_session,
    url_for,
    flash,
    redirect,
    request,
    jsonify,
)
from markupsafe import Markup, escape
import flask_bootstrap
from flask_sqlalchemy import SQLAlchemy
from flask_session import Session
from flask_wtf import FlaskForm, CSRFProtect
from wtforms.fields import (
    EmailField,
    SelectField,
    SelectMultipleField,
    StringField,
    SubmitField,
)
from wtforms.widgets import html_params
from sqlalchemy import ForeignKey, UniqueConstraint, func
from sqlalchemy.exc import IntegrityError, PendingRollbackError
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.orm import Mapped, mapped_column
from cachelib.file import FileSystemCache
from jinja2 import Environment, FileSystemLoader
from functools import lru_cache
import hmac
import os
import json
import base64
import pprint
import datetime
import smtplib
import ssl
from email.message import EmailMessage


def get_config(key):
    global app
    return app.config[key]


def _env_flag(name, default=""):
    """Read an environment variable as a boolean flag. Unlike bool(os.getenv(...))
    — where "0" and "false" are truthy — only the empty/unset state counts as off;
    anything else is on."""
    value = os.getenv(name, default)
    if value is None:
        return False
    return str(value).strip().lower() not in ("", "0", "false", "no", "off")


def get_build_identifier():
    """Build a short identifier for footers: the commit id (with a "-dirty"
    marker when the build had uncommitted changes) plus any env-provided
    postfix. Returns "" when neither is set, so callers can skip the footer."""
    global app
    commit = (app.config.get("COMMIT_ID") or "").strip()
    dirty = (app.config.get("COMMIT_DIRTY") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "y",
        "dirty",
    }
    suffix = (app.config.get("CHATMATCH_VERSION_SUFFIX") or "").strip()
    parts = []
    if commit:
        parts.append(commit + ("-dirty" if dirty else ""))
    if suffix:
        parts.append(suffix)
    return "".join(parts)


def get_mail_footer():
    """Plain-text footer line for outgoing email, built from the same identifier.
    Returns "" when no identifier is configured so callers can omit the line."""
    ident = get_build_identifier()
    return "You are receiving this from ChatMatch (%s)." % ident if ident else ""


def get_greeting_name():
    """The name the greeting line is addressed *from* (e.g. 'Hi ChatMatch!').
    Configurable via CHATMATCH_GREETING_NAME; shared by the web pages and the
    mail templates."""
    global app
    return app.config.get("CHATMATCH_GREETING_NAME", "ChatMatch")


def shared_css():
    """Render the shared CSS (static/chatmatch.css.j2) with the current theme
    colors. Used inline in <style> blocks: in the web base template and in the
    HTML part of every mail, so web and mail stay visually consistent from one
    source."""
    from jinja2 import Environment, FileSystemLoader

    template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    env = Environment(loader=FileSystemLoader(template_dir))
    return env.get_template("chatmatch.css.j2").render(
        theme_color=app.config.get("CHATMATCH_THEME_COLOR", "#ff5555"),
        background_color=app.config.get("CHATMATCH_BACKGROUND_COLOR", "#5555ff"),
    )


# --- Self-service links (spec F6), calendar files (F7), accept/decline (F8) ---
#
# Each participant carries an opaque "magic" token (User.magic) that authorizes
# a passwordless self-service link: the participant can open their status page,
# confirm/decline their group, and download their .ics without logging in. The
# token is random and only ever exposed to its owner (flash message, email, and
# the URL of their own page), so it doubles as the calendar-URL token the spec
# suggests for subscribing to a live calendar.


def new_magic():
    """Generate a fresh random magic token. Stored as a *string* so it can be
    compared against / embedded in URLs without base64 bytes leaking in."""
    return base64.urlsafe_b64encode(os.urandom(24)).decode("ascii").rstrip("=")


def magic_to_str(value):
    """Normalize a stored magic value (str or base64 bytes) to a clean str, so
    existing rows written as bytes still work. Returns "" for None."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return value.hex()
    return value.strip()


def self_service_url(user):
    """The owner-only self-service link for a user, derived from their magic
    token. Returns "" when no token is set. Builds an absolute URL so it reads
    well in emails: CHATMATCH_BASE_URL wins (scheme + host), then SERVER_NAME
    (host only, scheme inferred from the request), then a relative /s/<magic>
    path so it still works in contexts without either configured."""
    magic = magic_to_str(user.magic)
    if not magic:
        return ""
    path = "/s/%s" % magic
    base_url = (app.config.get("CHATMATCH_BASE_URL") or "").strip().rstrip("/")

    if base_url:
        return base_url + path
    try:
        if app.config.get("SERVER_NAME"):
            return url_for("self_service", magic=magic, _external=True)
        return path
    except Exception:
        return path


def calendar_url(user, slot_id=None):
    """The direct .ics URL for a user's calendar subscription — the self-service
    link plus the /calendar.ics path. Same absolute-URL logic as
    self_service_url() (CHATMATCH_BASE_URL, then SERVER_NAME, then relative).
    When slot_id is given the link pins to that conversation (the .ics route
    accepts ?slot=<id>), so mails can link one specific meeting."""
    ss = self_service_url(user)
    if not ss:
        return ""
    url = ss + "/calendar.ics"
    if slot_id is not None:
        url += "?slot=%d" % slot_id
    return url


def _berlin(dt):
    """A tz-aware datetime in Europe/Berlin from a naive local one. We store and
    compute times as naive local (Europe/Berlin) throughout, so we only need the
    zone for the UTC offset used in the .ics file."""
    try:
        from zoneinfo import ZoneInfo

        if dt.tzinfo is None:
            return dt.replace(tzinfo=ZoneInfo("Europe/Berlin"))
        return dt.astimezone(ZoneInfo("Europe/Berlin"))
    except Exception:
        return dt


def _ics_text(value):
    """Escape a string for use inside an .ics TEXT value (RFC 5545 §3.3.11 /
    RFC 6325): backslash first, then the characters with special meaning."""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def build_ics(topic, slot, nicknames):
    """Render a minimal VCALENDAR/VEVENT (UTF-8, Europe/Berlin) for a matched
    group. Times use the app's local (Berlin) clock; the fixed VTIMEZONE block
    defines the CET/CEST DST rules so calendar clients resolve them correctly."""
    start = datetime.datetime.fromtimestamp(slot.start_time)
    end = start + datetime.timedelta(seconds=slot.duration)
    tzid = "Europe/Berlin"
    ics_dt = "%Y%m%dT%H%M%S"
    dtstamp = _berlin(datetime.datetime.now(datetime.timezone.utc)).strftime(ics_dt)
    uid = "slot-%d-topic-%d@chatmatch" % (slot.id, topic.id)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ChatMatch//40C3//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VTIMEZONE",
        "TZID:%s" % tzid,
        "BEGIN:STANDARD",
        "DTSTART:19701025T030000",
        "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
        "TZOFFSETFROM:+0200",
        "TZOFFSETTO:+0100",
        "TZNAME:CET",
        "END:STANDARD",
        "BEGIN:DAYLIGHT",
        "DTSTART:19700329T020000",
        "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
        "TZOFFSETFROM:+0100",
        "TZOFFSETTO:+0200",
        "TZNAME:CEST",
        "END:DAYLIGHT",
        "END:VTIMEZONE",
        "BEGIN:VEVENT",
        "UID:%s" % uid,
        "DTSTAMP:%sZ" % dtstamp,
        "DTSTART;TZID=%s:%s" % (tzid, start.strftime(ics_dt)),
        "DTEND;TZID=%s:%s" % (tzid, end.strftime(ics_dt)),
        # HTML-escaping would corrupt .ics text; only backslashes/commas/quotes/newlines
        # need escaping there (RFC 5545 / 6325 text values).
        "SUMMARY:%s" % _ics_text(topic.topic),
        "DESCRIPTION:%s at the assembly. Participants: %s"
        % (_ics_text(topic.topic), _ics_text(", ".join(nicknames))),
        "LOCATION:40C3 assembly (Relationship Geeks)",
        "STATUS:CONFIRMED",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(lines) + "\r\n"


# Plain-text email templates live in templates/mail/ and are rendered with a
# dedicated Jinja environment (trim/lstrip blocks) so the loop and conditional
# tags don't leave stray blank lines in the message body.
_MAIL_ENV = None


def _mail_environment():
    global _MAIL_ENV
    if _MAIL_ENV is None:
        _MAIL_ENV = Environment(
            loader=FileSystemLoader(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "mail")
            ),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        # Shared helpers so mail templates stay consistent with the web: config
        # access, the greeting name, and the shared CSS (with theme colors).
        _MAIL_ENV.globals["get_config"] = get_config
        _MAIL_ENV.globals["shared_css"] = shared_css
        _MAIL_ENV.globals["get_greeting_name"] = get_greeting_name
    return _MAIL_ENV


def render_mail(template_name, **context):
    """Render an email as (text, html) parts from templates/mail/. The plain-text
    template is the canonical body; the HTML variant (.html) extends mail_base.html
    so the shared stylesheet and theme colors apply to mails as well as the web.
    Callers pass both to send_mail()."""
    env = _mail_environment()
    # template_name may be given with or without an extension
    base = template_name.rsplit(".", 1)[0] if "." in template_name else template_name
    text = env.get_template(base + ".txt").render(**context)
    html = env.get_template(base + ".html").render(**context)
    return text, html


def list_themes():
    base = os.path.join(
        os.path.dirname(flask_bootstrap.__file__),
        "static",
        "bootstrap5",
        "css",
        "bootswatch",
    )

    themes = OrderedDict()
    themes["default"] = "none"

    for directory in sorted(os.listdir(base)):
        with open(f"{base}/{directory}/_bootswatch.scss") as scss:
            for line in scss:
                name = line.strip()[3:]
                break
        themes[directory] = name

    return json.dumps(themes)


class ChatMatch(DeclarativeBase):
    pass


class User(ChatMatch):
    __tablename__ = "user_table"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str]
    nickname: Mapped[str]
    magic: Mapped[str]
    newmagic: Mapped[str | None]
    create_time: Mapped[int]
    edit_time: Mapped[int | None]
    lastuse_time: Mapped[int | None]

    __table_args__ = (
        UniqueConstraint("email"),
        UniqueConstraint("nickname"),
    )


class Topic(ChatMatch):
    __tablename__ = "topic_table"

    id: Mapped[int] = mapped_column(primary_key=True)
    topic: Mapped[str] = mapped_column(unique=True)
    description: Mapped[str | None]
    hidden: Mapped[bool]
    min_users: Mapped[int]
    max_users: Mapped[int]
    creator: Mapped[int] = mapped_column(ForeignKey("user_table.id"))
    create_time: Mapped[int]
    editor: Mapped[int | None] = mapped_column(ForeignKey("user_table.id"))
    edit_time: Mapped[int | None]

    __table_args__ = (UniqueConstraint("topic"),)


class Slot(ChatMatch):
    __tablename__ = "slot_table"

    id: Mapped[int] = mapped_column(primary_key=True)
    topic: Mapped[int] = mapped_column(ForeignKey("topic_table.id"))
    start_time: Mapped[int]
    duration: Mapped[int]
    creator: Mapped[int] = mapped_column(ForeignKey("user_table.id"))
    create_time: Mapped[int]
    editor: Mapped[int | None] = mapped_column(ForeignKey("user_table.id"))
    edit_time: Mapped[int | None]

    __table_args__ = (UniqueConstraint("start_time", "topic"),)


class Match(ChatMatch):
    __tablename__ = "match_table"

    id: Mapped[int] = mapped_column(primary_key=True)
    slot: Mapped[int] = mapped_column(ForeignKey("slot_table.id"))
    user: Mapped[int] = mapped_column(ForeignKey("user_table.id"))
    create_time: Mapped[int]
    confirmed: Mapped[bool]
    edit_time: Mapped[int | None]
    confirm_time: Mapped[int | None]
    cancel_time: Mapped[int | None]

    __table_args__ = (UniqueConstraint("slot", "user"),)


@lru_cache(maxsize=16)
def fetch_topics():
    global db
    topics = db.session.execute(db.select(Topic).where(Topic.hidden.is_(False)).order_by(Topic.id))

    choices = []
    for row in topics:
        choices.append((row.Topic.id, row.Topic.topic))

    return choices


@lru_cache(maxsize=16)
def fetch_slots(topic_id):
    # fetch Slots and Topic
    slot_rows = db.session.execute(
        db.select(Slot, Topic).where(Slot.topic == Topic.id, Topic.id == topic_id)
    )

    # collect data for calendar view
    days = dict()
    slots = dict()
    for row in slot_rows:
        now = datetime.datetime.now()
        start_time = datetime.datetime.fromtimestamp(row.Slot.start_time)
        end_time = start_time + datetime.timedelta(seconds=row.Slot.duration)
        day = start_time.strftime("%Y%m%d")

        if day not in days:
            days[day] = dict()
        slot = "%s-%s" % (start_time.strftime("%H:%M"), end_time.strftime("%H:%M"))
        if slot not in slots:
            slots[slot] = 0
        else:
            slots[slot] += 1

        days[day][slot] = True if start_time > now else False

    # pivot data into calendar structure
    calendar = []
    for slot in dict(sorted(slots.items())):
        entry = dict()
        entry["slot"] = slot
        for day, dayslots in days.items():
            if slot in dayslots:
                entry[day] = dayslots[slot]
        calendar.append(entry)

    # row headings
    titles = [("slot", "Slot")]
    for day in days.keys():
        titles.append((day, datetime.datetime.strptime(day, "%Y%m%d").strftime("%d.%m.")))

    # convert to choices structure
    choices = [(titles, "titles")]
    for entry in calendar:
        slot = entry["slot"]
        del entry["slot"]
        choices.append((entry, slot))

    return choices


def index():
    global db

    def chatmatch_calendar_widget(field, ul_class="", **kwargs):
        kwargs.setdefault("type", "checkbox")
        field_id = kwargs.pop("id", field.id)
        html = [
            '<div class="tables-responsive-sm">\n<table class="table table-striped" %s>\n'
            % html_params(id=field_id, class_=ul_class)
        ]
        titles = None
        body = None
        for values, label, _, _ in field.iter_choices():
            if not titles and label == "titles":
                titles = values
                html.append('<thead class="thead-dark">\n <tr>\n')
                for title in titles:
                    html.append('  <th scope="col">%s</th>\n' % title[1])
                html.append(" </tr>\n</thead>")
                continue
            if not body:
                body = True
                html.append('<tbody class="table-group-divider">\n')

            html.append(" <tr>\n")
            for idx, title in enumerate(titles):
                if idx == 0:
                    html.append("  <td>%s</td>\n" % label)
                else:
                    if title[0] in values.keys():
                        choice_id = "%s-%s-%s" % (field_id, title[0], label)
                        if "class" in kwargs:
                            del kwargs["class"]
                        if not values[title[0]]:
                            kwargs["disabled"] = "disabled"
                        else:
                            if "disabled" in kwargs:
                                del kwargs["disabled"]
                        options = dict(kwargs, name=choice_id, id=choice_id)
                        html.append("  <td><input %s /></td>\n" % html_params(**options))
                    else:
                        html.append("  <td></td>\n")
            html.append(" </tr>\n")
        if body:
            html.append("</tbody>\n")
        html.append("</table>\n</div>")
        return "".join(html)

    class MainForm(FlaskForm):
        """Our main form."""

        nickname = StringField(description="Your nickname. Will be visible to others")
        email = EmailField(
            description="Your email address. Will be used to send you notifications, and nothing else"
        )

        # Topics
        topic = SelectField(choices=fetch_topics())

        # Slots
        slots = SelectMultipleField(
            # FIXME slots are loaded from first, hidden topic
            choices=fetch_slots(1),
            widget=chatmatch_calendar_widget,
        )

        submit = SubmitField()

    form = MainForm()
    if form.validate_on_submit():
        formdict = request.form.to_dict()
        # try to load user
        users = db.session.execute(
            db.select(User)
            .where(User.nickname == formdict["nickname"])
            .where(User.email == formdict["email"])
        ).all()
        # create user if it doesn't exist
        if not len(users):
            try:
                user = User()
                user.nickname = formdict["nickname"]
                user.email = formdict["email"]
                user.magic = new_magic()
                user.create_time = int(datetime.datetime.now().timestamp())
                db.session.add(user)
                db.session.commit()
            except IntegrityError:
                print("❎ DUPLICATE USER %s" % formdict["nickname"])
                flash(
                    "Either the nickname or the email address exist already - and don't match! Sorry.",
                    "danger",
                )
                return redirect(url_for("index"))
            print("✅ ADD USER %s" % formdict["nickname"])

        # load users again
        users = db.session.execute(
            db.select(User)
            .where(User.nickname == formdict["nickname"])
            .where(User.email == formdict["email"])
        ).all()
        user = users[0].User
        if not len(users):
            print("❎ COULD NOT (RE)LOAD USER %s" % formdict["nickname"])
            flash(
                "Loading user failed for some odd reason. Sorry.",
                "danger",
            )
            return redirect(url_for("index"))

        # try to load topic
        topics = db.session.execute(
            db.select(Topic).where(Topic.id == int(formdict["topic"]))
        ).all()
        if len(topics) != 1:
            flash(
                "Something went wrong finding the topic! Sorry.",
                "danger",
            )
            return redirect(url_for("index"))
        topic = topics[0].Topic

        # try to load user's slots
        matches = db.session.execute(db.select(Match).where(Match.user == user.id)).all()
        matchslots = dict()
        for row in matches:
            matchslots[row.Match.slot] = row.Match

        # try to load all slots (ordered by id so a hypothetical duplicate
        # start_time row — possible if slot names collide across different
        # durations — resolves deterministically instead of by DB order)
        slots = db.session.execute(
            db.select(Slot).where(Slot.topic == topic.id).order_by(Slot.id)
        ).all()

        # Do we need to recalc the Matches?
        recalc = False
        # check all slots
        if app.debug:
            print("FORMDICT")
            pprint.pp(formdict)
        for row in slots:
            slotstart = datetime.datetime.fromtimestamp(row.Slot.start_time)
            slotend = slotstart + datetime.timedelta(seconds=row.Slot.duration)
            slotname = "slots-%s-%s" % (
                slotstart.strftime("%Y%m%d-%H:%M"),
                slotend.strftime("%H:%M"),
            )

            if slotname in formdict:
                if row.Slot.id in matchslots.keys():
                    if not matchslots[row.Slot.id].cancel_time:
                        print("✅ EXISTING MATCH %s" % slotname)
                    else:
                        print("✅ UNCANCEL MATCH %s" % slotname)
                        db.session.query(Match).filter(
                            Match.id == matchslots[row.Slot.id].id
                        ).update(
                            {
                                "confirmed": False,
                                "confirm_time": None,
                                "edit_time": int(datetime.datetime.now().timestamp()),
                                "cancel_time": None,
                            }
                        )
                        recalc = True
                else:
                    print("✅ ADD MATCH %s" % slotname)
                    match = Match()
                    match.slot = row.Slot.id
                    match.user = user.id
                    match.create_time = int(datetime.datetime.now().timestamp())
                    match.confirmed = False
                    match.cancel_time = None
                    db.session.add(match)
                    recalc = True

            elif row.Slot.id in matchslots.keys():
                print("✅ CANCEL MATCH %s" % slotname)
                db.session.query(Match).filter(Match.id == matchslots[row.Slot.id].id).update(
                    {
                        "confirmed": False,
                        "edit_time": int(datetime.datetime.now().timestamp()),
                        "cancel_time": int(datetime.datetime.now().timestamp()),
                    }
                )
                recalc = True

        db.session.commit()

        try:
            send_topic_mail(user, topic)
            mail_status = (
                "A confirmation email is on its way to you."
                if not app.debug
                else "(Debug mode — emails are suppressed, none was sent.)"
            )
            mail_ok = True
        except Exception as e:
            # Don't 500 the registration over a mail failure — the signup data
            # is already committed; log it loudly and tell the user.
            print("❎ CONFIRMATION MAIL FAILED for %s: %r" % (user.email, e))
            mail_ok = False
            mail_status = (
                "Your confirmation email could not be sent — your sign-up is saved, but you may not "
                "receive further messages about this conversation."
            )

        flash_category = "success" if mail_ok else "warning"
        ss_url = self_service_url(user)
        if ss_url:
            # Markup(...): the flash renderer ({{ msg }}) auto-escapes, so the
            # embedded <a> link would show as bare HTML unless marked safe. The
            # href and text are our own url_for-built value, so it's safe to embed.
            flash(
                Markup(
                    "Form submitted! Thanks! %s "
                    'Track, confirm, or decline your conversations any time at: <a href="%s">%s</a> '
                    "(this link is yours alone — save it!). You can also submit another form."
                    % (mail_status, escape(ss_url), escape(ss_url))
                ),
                flash_category,
            )
        else:
            flash(
                "Form submitted! Thanks! %s Feel free to submit another form!" % mail_status,
                flash_category,
            )

        if recalc:
            recalc_topic(topics[0].Topic.id)

        return redirect(url_for("index"))

    return render_template("index.html", form=form)


def _recalc_all():
    """Re-run the matching engine for every visible topic. Shared by the
    secret-guarded /recalc_all_topics endpoint and the admin dashboard's
    re-match action; returns {topic_id: recalc_topic() result}."""
    global db
    topics = db.session.execute(db.select(Topic).where(Topic.hidden.is_(False)).order_by(Topic.id))
    results = dict()
    for row in topics:
        results[row.Topic.id] = recalc_topic(row.Topic.id)

    return results


def recalc_all_topics():
    expected = app.config.get("CHATMATCH_RECALC_SECRET", "")
    provided = request.headers.get("Authorization", "")
    if not expected or not hmac.compare_digest(provided.encode(), expected.encode()):
        return jsonify({"error": "unauthorized"}), 401

    return jsonify(_recalc_all())


def recalc_topic(topic_id):
    global db

    print("✅ RECALC TOPIC %d" % topic_id)

    # try to load topic
    topics = db.session.execute(db.select(Topic).where(Topic.id == topic_id)).all()
    if len(topics) != 1:
        print("❎❎❎ RECALC TOPIC %d FAILURE - Not exactly one topic found?" % topic_id)
        return False
    topic = topics[0].Topic

    # try to load slots
    slots = db.session.execute(db.select(Slot).where(Slot.topic == topics[0].Topic.id)).all()
    if not len(slots):
        print("❎❎❎ RECALC TOPIC %d FAILURE - No slots found?" % topic_id)
        return False

    # try to load matches
    matches = db.session.execute(
        db.select(Match, Slot)
        .filter(Match.slot == Slot.id)
        .filter(Slot.topic == topic_id)
        .order_by(Match.slot, Slot.start_time, Match.create_time)
    ).all()
    if not len(matches):
        print("❎❎❎ RECALC TOPIC %d UNSUCCESSFUL - No matches found?" % topic_id)
        return False
    else:
        print("✅ RECALC TOPIC %d - %d matches" % (topic_id, len(matches)))

        now = int(datetime.datetime.now().timestamp())

        # collect matches by slot, remembering each slot row so the confirm
        # pass below can pass the matching slot to send_slot_mail
        matchslots = dict()
        slot_rows = dict()
        slot_id = None
        for match, slot in matches:
            # skip slots already past/started
            if slot.start_time <= now:
                continue

            if slot_id != slot.id:
                matchslots[slot.id] = []
                slot_rows[slot.id] = slot
                slot_id = slot.id
            if not match.cancel_time:
                matchslots[slot.id].append(match)

        # check whether we need to confirm
        for slot_id in matchslots.keys():
            if len(matchslots[slot_id]) >= topic.min_users:
                confirm_previous = []
                confirm_pending = []
                for match in matchslots[slot_id]:
                    if match.confirmed:
                        confirm_previous.append(match.id)
                    else:
                        if (len(confirm_previous) + len(confirm_pending)) < topic.max_users:
                            print(
                                "✅✅ RECALC TOPIC %d: Mail user %d about slot %d"
                                % (topic_id, match.user, slot_id)
                            )
                            confirm_pending.append(match.id)

                send_slot_mail(slot_rows[slot_id], topic, confirm_previous, confirm_pending)

    return True


def send_topic_mail(user, topic):
    global db
    slots = db.session.execute(
        db.select(Match, Slot)
        .filter(Match.slot == Slot.id)
        .filter(Match.user == user.id)
        .filter(Slot.topic == topic.id)
        .order_by(Match.slot, Slot.start_time, Match.create_time)
    ).all()

    # One line per distinct slot (earliest first), skipping cancelled matches.
    slot_lines = []
    slot_id = None
    for match, slot in slots:
        if slot.id != slot_id:
            slot_id = slot.id
            start_time = datetime.datetime.fromtimestamp(slot.start_time)
            end_time = start_time + datetime.timedelta(seconds=slot.duration)
            if not match.cancel_time:
                slot_lines.append(
                    "%s-%s"
                    % (
                        start_time.strftime("%d.%m.%Y %H:%M"),
                        end_time.strftime("%H:%M"),
                    )
                )

    subject = "You've signed up for a conversation"
    # Offer the calendar link only once a conversation is confirmed; until
    # then the .ics route has nothing specific to attach for this topic yet.
    confirmed_any = any(m.confirmed and not m.cancel_time for m, _s in slots)
    body, body_html = render_mail(
        "topic_mail",
        user=user,
        topic=topic,
        slot_lines=slot_lines,
        ss_url=self_service_url(user),
        cal_url=calendar_url(user) if confirmed_any else "",
        mail_footer=get_mail_footer(),
    )

    if app.debug:
        print("RECIPIENT")
        print(user.email)
        print("STARTMESSAGE")
        print(body)
        print("ENDMESSAGE")
    else:
        send_mail(user.email, subject, body, body_html)


def send_slot_mail(slot, topic, confirm_previous, confirm_pending):
    global db
    users = db.session.execute(
        db.select(User, Match)
        .filter(Match.slot == slot.id)
        .filter(User.id == Match.user)
        .order_by(User.nickname)
    ).all()

    if not len(users):
        print("❎❎❎ SLOT MAIL %d UNSUCCESSFUL - No users found?" % slot.id)
        return False

    now = int(datetime.datetime.now().timestamp())

    # collect nicknames
    nicknames = []
    for user, match in users:
        if match.id in confirm_previous or match.id in confirm_pending:
            nicknames.append(user.nickname)
    if app.debug:
        print("NICKNAMES")
        pprint.pp(nicknames)

    if not len(nicknames):
        print("❎❎❎ SLOT MAIL %d UNSUCCESSFUL - Nicknames not collected?" % slot.id)
        return False

    start_time = datetime.datetime.fromtimestamp(slot.start_time)
    end_time = start_time + datetime.timedelta(seconds=slot.duration)
    timeslot = "%s-%s" % (
        start_time.strftime("%d.%m.%Y %H:%M"),
        end_time.strftime("%H:%M"),
    )

    subject = "Conversation matched!"
    for user, match in users:
        if match.id in confirm_pending and not match.confirmed:
            # The self-service link is per-recipient (each user's link carries
            # their own magic), so the body is rendered once per recipient here.
            # The calendar link pins to this specific slot (?slot=<id>) so the
            # mail links the exact conversation.
            body, body_html = render_mail(
                "slot_mail",
                topic=topic,
                timeslot=timeslot,
                nicknames=nicknames,
                ss_url=self_service_url(user),
                cal_url=calendar_url(user, slot.id),
                mail_footer=get_mail_footer(),
            )
            if app.debug:
                print("RECIPIENT")
                print(user.email)
                print("STARTMESSAGE")
                print(body)
                print("ENDMESSAGE")
            else:
                try:
                    send_mail(user.email, subject, body, body_html)
                except Exception as e:
                    print("❎ SLOT MAIL FAILED for %s (slot %d): %r" % (user.email, slot.id, e))
                    continue

                db.session.query(Match).filter(Match.id == match.id).update(
                    {
                        "confirmed": True,
                        "confirm_time": now,
                        "edit_time": now,
                        "cancel_time": None,
                    }
                )
    db.session.commit()


def _user_by_magic(magic):
    """Find a user by their magic token, tolerating values stored as bytes
    (legacy rows) or str (new rows). Returns None when no match."""
    if not magic:
        return None
    rows = db.session.execute(db.select(User)).all()
    for row in rows:
        if magic_to_str(row.User.magic) == magic:
            return row.User
    return None


def _user_matches(user_id):
    """All of a user's matches, each augmented with its slot, topic, the group's
    active member nicknames, and the active member count."""
    now = int(datetime.datetime.now().timestamp())
    rows = db.session.execute(
        db.select(Match, Slot, Topic)
        .where(Match.slot == Slot.id)
        .where(Slot.topic == Topic.id)
        .where(Match.user == user_id)
        .order_by(Slot.start_time)
    ).all()
    result = []
    for match, slot, topic in rows:
        group = (
            db.session.execute(
                db.select(User.nickname)
                .where(Match.user == User.id)
                .where(Match.slot == slot.id)
                .where(Match.cancel_time.is_(None))
                .order_by(User.nickname)
            )
            .scalars()
            .all()
        )
        start = datetime.datetime.fromtimestamp(slot.start_time)
        end = start + datetime.timedelta(seconds=slot.duration)
        result.append(
            {
                "match": match,
                "slot": slot,
                "topic": topic,
                "start": start,
                "end": end,
                "timeslot": "%s-%s" % (start.strftime("%d.%m.%Y %H:%M"), end.strftime("%H:%M")),
                "nicknames": group,
                "group_size": len(group),
                "confirmed": bool(match.confirmed) and not match.cancel_time,
                "cancelled": bool(match.cancel_time),
                "expired": slot.start_time <= now,
            }
        )
    return result


def self_service(magic):
    user = _user_by_magic(magic)
    if not user:
        flash("This link doesn't look right (unknown magic token).", "warning")
        return redirect(url_for("index"))
    entries = _user_matches(user.id)
    return render_template("self_service.html", user=user, entries=entries, magic=magic)


def self_service_accept(magic):
    user = _user_by_magic(magic)
    if not user:
        flash("This link doesn't look right (unknown magic token).", "warning")
        return redirect(url_for("index"))
    # (The route is POST-only; CSRFProtect rejects anything else before we get here.)
    now = int(datetime.datetime.now().timestamp())
    confirmed = 0
    for entry in _user_matches(user.id):
        if entry["match"].slot is None or entry["cancelled"] or entry["expired"]:
            continue
        if not entry["match"].confirmed:
            db.session.query(Match).filter(Match.id == entry["match"].id).update(
                {
                    "confirmed": True,
                    "confirm_time": now,
                    "edit_time": now,
                    "cancel_time": None,
                }
            )
            confirmed += 1
    db.session.commit()
    if confirmed:
        flash("Confirmed! Your conversation is locked in.", "success")
    else:
        flash("Nothing new to confirm — you're already confirmed (or the slot passed).", "info")
    return redirect(url_for("self_service", magic=magic))


def self_service_decline(magic):
    user = _user_by_magic(magic)
    if not user:
        flash("This link doesn't look right (unknown magic token).", "warning")
        return redirect(url_for("index"))
    # (The route is POST-only; CSRFProtect rejects anything else before we get here.)
    now = int(datetime.datetime.now().timestamp())
    # Mark all of the user's still-active matches as cancelled, remembering the
    # affected slots so we can evaluate each group's size afterwards.
    affected = []
    for entry in _user_matches(user.id):
        if not entry["cancelled"] and not entry["expired"]:
            db.session.query(Match).filter(Match.id == entry["match"].id).update(
                {
                    "confirmed": False,
                    "edit_time": now,
                    "cancel_time": now,
                }
            )
            affected.append(entry)
    db.session.commit()

    if affected:
        # Evaluate each affected group (F8): it stays while >= min_users members
        # remain active; otherwise it dissolves and its (now cancelled) members
        # are notified. We gather the active members *before* cancelling them,
        # so the notification still has someone to address.
        dissolved = {}
        for entry in affected:
            slot = entry["slot"]
            topic = entry["topic"]
            if slot.id in dissolved:
                continue
            active = (
                db.session.execute(
                    db.select(Match).where(Match.slot == slot.id).where(Match.cancel_time.is_(None))
                )
                .scalars()
                .all()
            )
            if len(active) < topic.min_users:
                dissolved[slot.id] = (topic, slot, active)
        for _slot_id, (topic, slot, active) in dissolved.items():
            for m in active:
                db.session.query(Match).filter(Match.id == m.id).update(
                    {
                        "confirmed": False,
                        "edit_time": now,
                        "cancel_time": now,
                    }
                )
            _notify_group_dissolved(topic, slot, active, now)
        db.session.commit()
        # Return remaining (unexpired) availabilities to the pool by re-matching.
        for topic_id in dict.fromkeys(e["topic"].id for e in affected):
            recalc_topic(topic_id)
        db.session.commit()
        flash("Your selection was declined.", "success")
    else:
        flash("Nothing to decline — you're already declined or the slot passed.", "info")
    return redirect(url_for("self_service", magic=magic))


def _notify_group_dissolved(topic, slot, active, now):
    """Email every member of a dissolved group that the meeting is off
    (spec F8 / F10 group-failure messaging). `active` holds the group's member
    Match rows, gathered *before* they were marked cancelled."""
    if not topic or not slot:
        return
    start = datetime.datetime.fromtimestamp(slot.start_time)
    end = start + datetime.timedelta(seconds=slot.duration)
    timeslot = "%s-%s" % (start.strftime("%d.%m.%Y %H:%M"), end.strftime("%H:%M"))
    if app.debug:
        print("GROUP DISSOLVED: topic=%s slot=%s members=%d" % (topic.topic, slot.id, len(active)))
    subject = "Your conversation was cancelled"
    for m in active:
        user = db.session.get(User, m.user)
        if not user:
            continue
        body, body_html = render_mail(
            "group_cancelled_mail",
            user=user,
            topic=topic,
            timeslot=timeslot,
            ss_url=self_service_url(user),
            mail_footer=get_mail_footer(),
        )
        if app.debug:
            print("RECIPIENT")
            print(user.email)
            print("STARTMESSAGE")
            print(body)
            print("ENDMESSAGE")
        else:
            try:
                send_mail(user.email, subject, body, body_html)
            except Exception as e:
                print("❎ CANCELLATION MAIL FAILED for %s: %r" % (user.email, e))


def self_service_calendar(magic):
    user = _user_by_magic(magic)
    if not user:
        flash("This link doesn't look right (unknown magic token).", "warning")
        return redirect(url_for("index"))
    # ?slot=<id> pins the .ics to one specific conversation (used by the slot
    # mail link); without it, the earliest confirmed (else active) match wins.
    pinned = request.args.get("slot", type=int)
    entries = _user_matches(user.id)
    if pinned is not None:
        entries = [e for e in entries if e["slot"].id == pinned and not e["cancelled"]]
    else:
        entries = [e for e in entries if e["confirmed"]]
        if not entries:
            entries = [e for e in entries if not e["cancelled"]]
    if not entries:
        flash("You have no conversation to add to your calendar yet.", "info")
        return redirect(url_for("self_service", magic=magic))
    entry = entries[0]
    body = build_ics(entry["topic"], entry["slot"], entry["nicknames"])
    filename = "chatmatch-%d.ics" % entry["slot"].id
    return Response(
        body,
        mimetype="text/calendar",
        headers={"Content-Disposition": 'attachment; filename="%s"' % filename},
    )


def _admin_dashboard():
    """Group data for the admin dashboard: every visible topic with its future
    slots that have at least one active (non-cancelled) match. Nicknames only —
    emails never reach this page (spec F9)."""
    global db
    now = int(datetime.datetime.now().timestamp())
    topics = db.session.execute(
        db.select(Topic).where(Topic.hidden.is_(False)).order_by(Topic.id)
    ).all()
    entries = []
    for row in topics:
        topic = row.Topic
        matches = db.session.execute(
            db.select(Match, Slot)
            .filter(Match.slot == Slot.id)
            .filter(Slot.topic == topic.id)
            .order_by(Slot.start_time, Match.create_time)
        ).all()
        slot_groups = dict()
        for match, slot in matches:
            if slot.start_time <= now or match.cancel_time:
                continue
            if slot.id not in slot_groups:
                start = datetime.datetime.fromtimestamp(slot.start_time)
                end = start + datetime.timedelta(seconds=slot.duration)
                slot_groups[slot.id] = {
                    "timeslot": "%s-%s" % (start.strftime("%d.%m.%Y %H:%M"), end.strftime("%H:%M")),
                    "nicknames": [],
                    "confirmed": 0,
                }
            user = db.session.get(User, match.user)
            slot_groups[slot.id]["nicknames"].append(user.nickname if user else "?")
            if match.confirmed:
                slot_groups[slot.id]["confirmed"] += 1
        entries.append(
            {
                "topic": topic,
                "slots": [
                    dict(group, size=len(group["nicknames"])) for group in slot_groups.values()
                ],
                "active_matches": sum(len(g["nicknames"]) for g in slot_groups.values()),
            }
        )
    return entries


def _admin_logged_in():
    """True when the organizer session is active. Fails closed when no admin
    password is configured — then /admin is simply not usable."""
    if not (app.config.get("CHATMATCH_ADMIN_PASSWORD") or ""):
        return False
    # flask_session's Session object is a module global named `session`, so the
    # Flask request session has to be reached under its import alias.
    return bool(flask_session.get("admin"))


def admin():
    global db
    password = app.config.get("CHATMATCH_ADMIN_PASSWORD", "")
    if not password:
        # Fail closed: without a configured password there is no dashboard at all.
        return render_template("admin.html", configured=False)
    if not flask_session.get("admin"):
        return render_template("admin.html", configured=True, logged_in=False)
    return render_template(
        "admin.html",
        configured=True,
        logged_in=True,
        topics=_admin_dashboard(),
    )


def admin_login():
    global db
    if not app.config.get("CHATMATCH_ADMIN_PASSWORD"):
        flash("Admin access is not configured (set CHATMATCH_ADMIN_PASSWORD).", "danger")
        return redirect(url_for("admin"))
    provided = request.form.get("password", "")
    if hmac.compare_digest(provided.encode(), app.config["CHATMATCH_ADMIN_PASSWORD"].encode()):
        flask_session["admin"] = True
        print("✅ ADMIN LOGIN")
        return redirect(url_for("admin"))
    print("❎ ADMIN LOGIN FAILED")
    flash("Wrong password.", "danger")
    return redirect(url_for("admin"))


def admin_logout():
    # (POST-only; CSRFProtect rejects anything else before we get here.)
    flask_session.pop("admin", None)
    print("✅ ADMIN LOGOUT")
    return redirect(url_for("admin"))


def admin_recalc():
    if not _admin_logged_in():
        flash("Please log in first.", "warning")
        return redirect(url_for("admin"))
    results = _recalc_all()
    db.session.commit()
    flash("Re-matched %d topics." % len(results), "success")
    return redirect(url_for("admin"))


def site_webmanifest():
    return render_template("site.webmanifest")


def favicon():
    return send_from_directory("static", "favicon.ico")


def send_mail(recipient, subject, body, html_body=None):
    """Send a multipart/alternative email (text/plain, plus text/html when
    html_body is given) with proper RFC 5322 headers (From, To, Subject) via
    smtplib. email.message.EmailMessage serializes the headers into the wire
    format — they are no longer part of the body text. Returns the raw
    serialized message (bytes) for logging and test capture."""
    sender = os.getenv("SMTP_USERNAME", "username@domain")
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)
    if html_body is not None:
        msg.add_alternative(html_body, subtype="html")
    # smtplib.SMTP.send_message() calls .as_bytes() on EmailMessage internally;
    # capture the bytes here so callers and tests can inspect the full wire form.
    data = msg.as_bytes()
    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(
        os.getenv("SMTP_SERVER", "localhost"),
        int(os.getenv("SMTP_PORT", "465")),
        context=context,
    ) as server:
        server.login(
            os.getenv("SMTP_USERNAME", "username@domain"),
            os.getenv("SMTP_PASSWORD", "password"),
        )
        server.send_message(msg)
    return data


def create_app(test_config=None, debug=False):
    global app, bootstrap, db, session
    ## create and configure the app
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.getenv("SECRET_KEY", "dev"),
        TESTING=_env_flag("TESTING", _env_flag("DEBUG")),
        SQLALCHEMY_DATABASE_URI=os.getenv("DATABASE_URI", "sqlite:///dev.sqlite3"),
        SQLALCHEMY_ECHO=_env_flag("DATABASE_ECHO", _env_flag("DEBUG")),
        BOOTSTRAP_BOOTSWATCH_THEME=os.getenv("THEME", "pulse"),
        BOOTSTRAP_SERVE_LOCAL=True,
        SESSION_TYPE="cachelib",
        SESSION_SERIALIZATION_FORMAT="json",
        SESSION_CACHELIB=FileSystemCache(
            threshold=500, cache_dir=os.getenv("SESSION_DIR", "sessions")
        ),
        CHATMATCH_RECALC_SECRET=os.getenv("CHATMATCH_RECALC_SECRET", ""),
        CHATMATCH_ADMIN_PASSWORD=os.getenv("CHATMATCH_ADMIN_PASSWORD", ""),
        CHATMATCH_BASE_URL=os.getenv("CHATMATCH_BASE_URL", ""),
        COMMIT_ID=os.getenv("COMMIT_ID", ""),
        COMMIT_DIRTY=os.getenv("COMMIT_DIRTY", ""),
        CHATMATCH_VERSION_SUFFIX=os.getenv("CHATMATCH_VERSION_SUFFIX", ""),
        CHATMATCH_NAME=os.getenv("CHATMATCH_NAME", "ChatMatch"),
        CHATMATCH_SHORT_NAME=os.getenv(
            "CHATMATCH_SHORT_NAME", os.getenv("CHATMATCH_NAME", "ChatMatch")
        ),
        CHATMATCH_TITLE=os.getenv("CHATMATCH_TITLE", "ChatMatch"),
        CHATMATCH_THEME_COLOR=os.getenv("CHATMATCH_THEME_COLOR", "#ff5555"),
        CHATMATCH_BACKGROUND_COLOR=os.getenv("CHATMATCH_BACKGROUND_COLOR", "#5555ff"),
        CHATMATCH_GREETING_NAME=os.getenv("CHATMATCH_GREETING_NAME", "ChatMatch"),
    )
    # The default SECRET_KEY is a publicly known value: session cookies could be
    # forged. Fail closed outside debug instead of shipping an insecure default.
    if app.config["SECRET_KEY"] == "dev" and not _env_flag("DEBUG"):
        raise RuntimeError(
            'SECRET_KEY is unset (defaulting to the known value "dev"). Set SECRET_KEY '
            "to a random value, or DEBUG=1 for local development."
        )
    app.config["CHATMATCH_DESCRIPTION"] = os.getenv(
        "CHATMATCH_DESCRIPTION",
        "App to match discussion participants to topics and timeslots",
    )
    bootstrap = flask_bootstrap.Bootstrap5(app)
    db = SQLAlchemy(app, model_class=ChatMatch)
    app.jinja_env.globals.update(
        get_config=get_config,
        list_themes=list_themes,
        build_identifier=get_build_identifier,
        shared_css=shared_css,
        get_greeting_name=get_greeting_name,
        calendar_url=calendar_url,
    )
    CSRFProtect(app)  # enables CSRF protection app-wide; the instance is not referenced elsewhere
    session = Session(app)

    app.add_url_rule("/", "index", index, methods=["GET", "POST"])
    app.add_url_rule("/recalc_all_topics", "recalc_all_topics", recalc_all_topics)
    app.add_url_rule("/s/<magic>", "self_service", self_service, methods=["GET"])
    # accept/decline are POST-only: the magic token is the only credential, so a
    # state-changing GET would let any link scanner or mail-app preview that
    # follows the bare URL confirm/decline on someone's behalf. The self-service
    # page submits CSRF-protected POST forms; bare GET links get redirected to
    # the status page (where the buttons live) instead of acting.
    app.add_url_rule(
        "/s/<magic>/accept", "self_service_accept", self_service_accept, methods=["POST"]
    )
    app.add_url_rule(
        "/s/<magic>/decline", "self_service_decline", self_service_decline, methods=["POST"]
    )
    app.add_url_rule(
        "/s/<magic>/calendar.ics", "self_service_calendar", self_service_calendar, methods=["GET"]
    )
    # Admin routes: the dashboard is session-protected (CHATMATCH_ADMIN_PASSWORD,
    # fail-closed); login/recalc/logout are POST-only so CSRFProtect guards them.
    app.add_url_rule("/admin", "admin", admin)
    app.add_url_rule("/admin/login", "admin_login", admin_login, methods=["POST"])
    app.add_url_rule("/admin/logout", "admin_logout", admin_logout, methods=["POST"])
    app.add_url_rule("/admin/recalc", "admin_recalc", admin_recalc, methods=["POST"])
    app.add_url_rule("/site.webmanifest", "site_webmanifest", site_webmanifest)
    app.add_url_rule("/favicon.ico", "favicon", favicon)

    with app.app_context():
        # delete database contents
        if _env_flag("DANGER_DROP_DATABASE"):
            db.drop_all()

        # create database structures
        try:
            db.create_all()
        except IntegrityError, PendingRollbackError:
            pass

        # system user
        try:
            user = User()
            user.email = "system"
            user.nickname = "system"
            user.magic = base64.b64encode(os.urandom(32))
            user.create_time = int(datetime.datetime.now().timestamp())
            db.session.add(user)
            db.session.commit()
        except IntegrityError, PendingRollbackError:
            db.session.rollback()
            pass

        # default topic (hideable)
        try:
            topic = Topic()
            topic.topic = "Default"
            topic.description = "This is the default topic. Usually not used."
            topic.hidden = True
            topic.min_users = 3
            topic.max_users = 5
            topic.creator = user.id
            topic.create_time = int(datetime.datetime.now().timestamp())
            db.session.add(topic)

            topic = Topic()
            topic.topic = "Poly with (planned) kids"
            topic.hidden = False
            topic.min_users = 3
            topic.max_users = 5
            topic.creator = user.id
            topic.create_time = int(datetime.datetime.now().timestamp())
            db.session.add(topic)

            topic = Topic()
            topic.topic = "Jealousy"
            topic.hidden = False
            topic.min_users = 3
            topic.max_users = 5
            topic.creator = user.id
            topic.create_time = int(datetime.datetime.now().timestamp())
            db.session.add(topic)

            topic = Topic()
            topic.topic = "Transitioning to Relationship Anarchy"
            topic.hidden = False
            topic.min_users = 3
            topic.max_users = 5
            topic.creator = user.id
            topic.create_time = int(datetime.datetime.now().timestamp())
            db.session.add(topic)

            topic = Topic()
            topic.topic = "Sex, safety and transparency"
            topic.hidden = False
            topic.min_users = 3
            topic.max_users = 5
            topic.creator = user.id
            topic.create_time = int(datetime.datetime.now().timestamp())
            db.session.add(topic)

            topic = Topic()
            topic.topic = "Organizing calendars and time limitations"
            topic.hidden = False
            topic.min_users = 3
            topic.max_users = 5
            topic.creator = user.id
            topic.create_time = int(datetime.datetime.now().timestamp())
            db.session.add(topic)

            topic = Topic()
            topic.topic = "Cohabitation"
            topic.hidden = False
            topic.min_users = 3
            topic.max_users = 5
            topic.creator = user.id
            topic.create_time = int(datetime.datetime.now().timestamp())
            db.session.add(topic)

            db.session.commit()
        except IntegrityError, PendingRollbackError:
            db.session.rollback()
            pass

        # default slots (hardcoded for 40C3)
        maxtopic = db.session.query(func.max(Topic.id)).all()[0][0]
        for topic in range(1, maxtopic + 1):
            try:
                for day in range(27, 30 + 1):
                    if day == 27:
                        mintime = 13
                        maxtime = 19
                    elif day == 30:
                        mintime = 11
                        maxtime = 14
                    else:
                        mintime = 11
                        maxtime = 18

                    for time in range(mintime, maxtime + 1):
                        # first half hour
                        slot = Slot()
                        slot.topic = topic
                        slot.start_time = int(
                            datetime.datetime(2026, 12, day, time, 0, 0).timestamp()
                        )
                        slot.duration = 1800
                        slot.creator = user.id
                        slot.create_time = int(datetime.datetime.now().timestamp())
                        db.session.add(slot)

                        # second half hour
                        if not (day == 27 and time == 19):
                            slot = Slot()
                            slot.topic = topic
                            slot.start_time = int(
                                datetime.datetime(2026, 12, day, time, 30, 0).timestamp()
                            )
                            slot.duration = 1800
                            slot.creator = user.id
                            slot.create_time = int(datetime.datetime.now().timestamp())
                            db.session.add(slot)
                    db.session.commit()
            except IntegrityError, PendingRollbackError:
                db.session.rollback()
                pass

        # 40C3 schedule: Day 1 (27.12.2026) 13:00–19:30; Days 2/3 (28./29.12.)
        # 11:00–18:30; Day 4 (30.12.2026) 11:00–14:30, all selectable every 30 min.

    return app


if __name__ == "__main__":
    global app
    app = create_app()
    app.run(debug=_env_flag("DEBUG"))
