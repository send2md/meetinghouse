"""Web front end for the Meetinghouse engine.

This module owns everything meetinghouse.py deliberately does not:
wall-clock time, HTTP, sessions/login, and calling into persistence.py
after each mutation. The single in-process `house` is the same
Meetinghouse object the engine's tests exercise; this file just feeds
it real time and real people, and keeps SQLite in sync.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import sqlite3
import threading
import time

from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)
from werkzeug.security import check_password_hash

import downloads
import errors
import facecheck
import geo
import groups
import idcheck
import meetinghouse
import mailer
import persistence
import sameperson
import security
import stewards
import steward_mail
import tick_runner
import treasury
from meetinghouse import (
    RESTART_LIMIT,
    SETTING_LIMITS,
    AllowedRange,
    AllowedValues,
    SETTING_NAMES,
    DuplicateTopic,
    MeetinghouseError,
    Percent,
    RuleChange,
    Subsection,
    VoteChoice,
)

DB_PATH = os.environ.get("MEETINGHOUSE_DB", os.path.join(os.path.dirname(__file__), "meetinghouse.db"))
ADMIN_PASSWORD = os.environ.get("MEETINGHOUSE_ADMIN_PASSWORD", "admin")
TICK_INTERVAL_SECONDS = int(os.environ.get("MEETINGHOUSE_TICK_SECONDS", "300"))

# Members' verified photos live outside ~/html, next to the SQLite
# file, and are served through the MemberPhoto route.
GEO_PATH = os.environ.get("MEETINGHOUSE_GEO", os.path.join(os.path.dirname(DB_PATH), "postal.db"))
MODELS_DIR = os.environ.get("MEETINGHOUSE_MODELS", os.path.join(os.path.dirname(DB_PATH), "models"))
UPLOAD_DIR = os.environ.get("MEETINGHOUSE_UPLOADS", os.path.join(os.path.dirname(DB_PATH), "uploads"))

os.makedirs(UPLOAD_DIR, exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("MEETINGHOUSE_SECRET_KEY", "dev-secret-change-me")
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # cap uploads (the photo) at 8 MB
# Session cookies: never readable by page scripts, not sent along with
# requests started by other sites, and (on the live HTTPS site, where
# config.py sets MEETINGHOUSE_SECURE_COOKIES=1) never sent over plain HTTP.
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("MEETINGHOUSE_SECURE_COOKIES") == "1"

LOCK = threading.RLock()  # re-entrant: an ID-check result is applied under it and takes it again
_OPENED_DB = os.stat(DB_PATH)[1:3] if os.path.exists(DB_PATH) else None  # (inode, device) of the file opened
conn = persistence.Connect(DB_PATH)
if _OPENED_DB is None:
    _OPENED_DB = os.stat(DB_PATH)[1:3]
house = persistence.LoadHouse(conn)
persistence.NoteCodeVersion(conn, tick_runner.CodeVersion(), meetinghouse.UtcNow())


def Now():
    """The one place this app reads the wall clock, so it stays swappable."""
    return meetinghouse.UtcNow()


def _PrepareDatabase(db):
    """Every table the site's modules keep, made if missing."""
    security.InitSchema(db)
    stewards.InitSchema(db)
    groups.InitSchema(db)
    treasury.InitSchema(db)


_PrepareDatabase(conn)
security.EnsureStatusRows(conn, house, Now())
persistence.ForgetRetiredProfileFields(conn)


def FlushNewEvents(prev_len):
    """Persist any event_log entries the engine appended since `prev_len`."""
    for entry in house.event_log[prev_len:]:
        persistence.LogEvent(conn, entry)


def RunTick():
    """Close every eligible Conversation and persist the resulting changes."""
    with LOCK:
        closed = tick_runner.RunTick(house, conn, Now(), _SpotOf)
        tick_runner.SendRenewalReminders(house, conn, Now())
    CheckStewardMail()
    return closed


def CheckStewardMail():
    """Post email replies to the Stewards' list (see steward_mail.py)."""

    def Handle(raw):
        with LOCK:
            return steward_mail.HandleReply(house, conn, raw, Now(), send=_EmailMember)

    return steward_mail.CheckMailbox(Handle)


def SchedulerLoop():
    while True:
        threading.Event().wait(TICK_INTERVAL_SECONDS)
        try:
            RunTick()
        except Exception as exc:  # pragma: no cover - background safety net
            app.logger.exception("Scheduled Tick() failed: %s", exc)


def StartScheduler():
    thread = threading.Thread(target=SchedulerLoop, daemon=True)
    thread.start()


def _SuggestUsername(base):
    """The next available `root2`, `root3`, ... login for a taken username.

    Strips any trailing digits from `base` first, so suggesting an
    alternative for an already-suffixed "janedoe2" offers "janedoe3"
    rather than piling on a second suffix ("janedoe22").
    """
    root = base.rstrip("0123456789") or base
    suffix = 2
    candidate = f"{root}{suffix}"
    while persistence.GetCredentialsByUsername(conn, candidate) is not None:
        suffix += 1
        candidate = f"{root}{suffix}"
    return candidate


@app.template_filter("humanage")
def HumanAge(delta: dt.timedelta):
    days = delta.days
    if days >= 7:
        return f"{days // 7}w {days % 7}d"
    hours = delta.seconds // 3600
    return f"{days}d {hours}h"


@app.template_filter("pct")
def PercentFilter(fraction):
    return Percent(fraction)


@app.template_filter("day")
def DayFilter(value):
    return "" if value is None else f"{value:%B} {value.day}, {value.year}"


@app.template_filter("fmt")
def FormatDateTime(value):
    return "" if value is None else value.strftime("%Y-%m-%d %H:%M UTC")


def _GroupNames():
    """Each group's animal name, read once per page."""
    if "group_names" not in g:
        g.group_names = persistence.GroupNames(conn)
    return g.group_names


@app.template_filter("gname")
def GroupNameFilter(group):
    """' · Puffins' after a group's letters, or nothing."""
    name = _GroupNames().get(group)
    return f" · {name}" if name else ""


GROUP_COLOURS = ["#7a5a2e", "#2f6f9f", "#b5452f", "#3f8a4f", "#8a4fa0", "#c08a1e", "#1f8a8a", "#a03a6a", "#5a6a2e", "#4a4a8a"]


@app.context_processor
def InjectHelpers():
    def participant_name(participant_id):
        if participant_id == meetinghouse.MEETINGHOUSE_ID:
            return "Meetinghouse (the site)"
        participant = house.participants.get(participant_id)
        return participant.name if participant else "(unknown)"

    def house_participant(participant_id):
        return house.participants.get(participant_id)

    def company_options():
        """For a Rules Question about the ID-check companies: who can be added, who removed."""
        approved = _ApprovedCompanies()
        known = idcheck.KnownCompanies()
        return {
            "addable": [(n, c.label) for n, c in known.items() if n not in approved],
            "removable": [(n, known[n].label if n in known else n) for n in approved if n != "practice"],
        }

    return {
        "house_participant": house_participant,
        "company_options": company_options,
        "house_group": house.GroupOf,
        "sandbox": _Sandbox(),
        "sandbox_members": _SandboxMembers() if _Sandbox() else [],
        "group_names": _GroupNames(),
        "group_colours": GROUP_COLOURS,
        "group_colour": lambda i: GROUP_COLOURS[i % len(GROUP_COLOURS)],
        "sandbox_url": os.environ.get("MEETINGHOUSE_SANDBOX_URL", "https://sandbox.meetinghouse.ai/"),
        "participant_name": participant_name,
        "current_participant": g.get("participant", None),
        "Subsection": Subsection,
        "VoteChoice": VoteChoice,
    }


def _DbIdentity():
    try:
        return os.stat(DB_PATH)[1:3]
    except OSError:
        return None


# Which database file this copy of the site opened, noted when it opened it,
# so a sandbox rebuild that swaps the file in later is always noticed.
_db_identity = {"id": _OPENED_DB}


@app.before_request
def ReloadIfSandboxReplaced():
    """In the sandbox, a rebuild swaps in a new database file: read it."""
    global conn, house
    if not _Sandbox():
        return
    current = _DbIdentity()
    if current is not None and current != _db_identity["id"]:
        with LOCK:
            _db_identity["id"] = current
            conn = persistence.Connect(DB_PATH)
            _PrepareDatabase(conn)
            house = persistence.LoadHouse(conn)


@app.before_request
def LoadCurrentParticipant():
    g.participant = None
    participant_id = session.get("participant_id")
    if participant_id and participant_id in house.participants:
        g.participant = house.participants[participant_id]
        if g.participant.IsDismissed(Now()) or g.participant.HasLeft():  # gone at once
            session.pop("participant_id", None)
            g.participant = None


def RequireLogin():
    if g.participant is None:
        flash("Please log in first.")
        return redirect(url_for("Login", next=request.path))
    return None


def RequireAdmin():
    if persistence.Launched(conn):
        abort(404)  # launched: no administrator powers at all (see launch.py)
    if not session.get("is_admin"):
        flash("Admin login required.")
        return redirect(url_for("AdminLogin"))
    return None


@app.route("/")
def Dashboard():
    """Logged-out visitors see a plain login form here, nothing else.

    Unlike RequireLogin() (used by every other protected page), this
    doesn't redirect or flash "please log in" — "/" IS the login page
    for a logged-out visitor, not a bounce through one.
    """
    if g.participant is None:
        return render_template("front.html")  # the welcome page, every time
    now = Now()
    return render_template(
        "front.html",
        activated=security.IsActivated(conn, g.participant.id),
        paused=security.IsActivated(conn, g.participant.id) and not g.participant.IsParticipant(now),
        renew_soon=_RenewalDue(g.participant, now),
        has_passkey=security.HasPasskeys(conn, g.participant.id),
        steward_thanks=stewards.PendingThanks(conn, g.participant.id),
        steward_thanks_text=stewards.THANK_YOU,
        open_steward_votes=stewards.OpenElections(conn),
    )


@app.route("/welcome")
def Welcome():
    return redirect(url_for("Dashboard"))


@app.route("/about-the-art")
def AboutTheArt():
    """Margaret H. Favour's note on the cover drawing. Public, like everything to read."""
    return render_template("about_art.html")


@app.route("/from-the-founder")
def FromTheFounder():
    """Marilyn Davis's note on why Meetinghouse exists. Public, like everything to read."""
    return render_template("from_founder.html")


@app.route("/design")
def Design():
    """The design document: how Meetinghouse works and why. Public."""
    return render_template("design.html")


@app.route("/words")
def Words():
    """The words that have exact meanings in the Meetinghouse, in alphabetical order. Public."""
    return render_template("words.html")


@app.route("/ranked-choice")
def RankedChoicePage():
    """How a Ranked Choice Vote works. Public."""
    return render_template(
        "ranked_choice.html",
        forum_approval=house.current_rules[Subsection.FORUM].approval_fraction,
        rules_approval=house.current_rules[Subsection.RULES].approval_fraction,
    )


@app.route("/distribute-the-points")
def DistributePointsPage():
    """How a Distribute the Points Vote works. Public."""
    return render_template("distribute_points.html")


@app.route("/look")
def LookAround():
    """"Just look around": everyone can see everything, without logging in."""
    if g.participant is not None:
        return redirect(url_for("Dashboard"))
    return redirect(url_for("SubsectionView", name="forum"))


def _RenewalDue(participant, now):
    """The renewal date, if it falls within the next 30 days."""
    latest = participant.LatestFormDate()
    if latest is None:
        return None
    due = latest + dt.timedelta(days=365)
    return due if 0 <= (due - now.date()).days <= 30 else None


@app.route("/login", methods=["GET", "POST"])
def Login():
    """Step one: just the Meetinghouse User Name, nothing else yet.

    A username that matches nobody is free to claim, so there's no point
    asking for a password at all — straight to Register. A username that
    matches someone goes on to LoginPassword for the actual password
    prompt, which is its own separate screen (matching the two boxes in
    the design sketch, not one combined form).
    """
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        if not username:
            flash("Enter a login.")
            return render_template("front.html")
        row = persistence.GetCredentialsByUsername(conn, username)
        if row is None:
            session["pending_username"] = username
            return redirect(url_for("Register"))
        if _Sandbox():  # everyone here is pretend: your name is enough to get back in
            participant = house.participants.get(row["participant_id"])
            reason = _LoginBlockedReason(participant)
            if reason:
                flash(reason)
                return render_template("front.html")
            _CompleteLogin(participant, username)
            flash(f"Welcome, {participant.name}.")
            return redirect(_SafeNext() or url_for("Dashboard"))
        session["login_username"] = username
        if security.HasPasskeys(conn, row["participant_id"]):
            return redirect(url_for("LoginPasskey"))
        return redirect(url_for("LoginPassword"))
    return render_template("front.html")


def _UserKey(username):
    """The login_throttle key for one account."""
    return f"user:{username}"


def _LockedMessage(until):
    minutes = max(1, int((until - Now()).total_seconds() // 60) + 1)
    return f"Too many wrong tries. For safety, this login is paused for about {minutes} more minute(s)."


def _LoginBlockedReason(participant):
    """Why this (correctly identified) person still can't log in, if anything.

    People still joining, and members whose yearly check has lapsed
    (paused), CAN log in: they need to, to finish joining or renew.
    They just can't Vote, comment or start Conversations until then.
    A dismissed Member is gone for the duration: no login at all.
    """
    if participant is None:
        return "That account no longer exists."
    if participant.HasLeft():
        return "This Member left Meetinghouse. To come back, join again as a new Member."
    dismissal = participant.CurrentDismissal(Now())
    if dismissal is not None:
        end = dismissal.end
        return f"This account is dismissed until {end:%B} {end.day}, {end.year}. It can be used again from then."
    return None


def _CompleteLogin(participant, username):
    session.pop("login_username", None)
    session.pop("pending_username", None)
    session["participant_id"] = participant.id
    security.ClearFailures(conn, _UserKey(username))
    previous = security.RecordLogin(conn, participant.id, Now())
    if previous is None:
        flash("This is your first login.")
    else:
        flash(f"You last logged in on {previous:%B} {previous.day}, {previous.year} at {previous:%H:%M} UTC. If that wasn't you, use account recovery.")


@app.route("/login/password", methods=["GET", "POST"])
def LoginPassword():
    """Step two, only reached once Login has confirmed the username exists."""
    username = session.get("login_username")
    if not username:
        return redirect(url_for("Login"))

    row = persistence.GetCredentialsByUsername(conn, username)
    if row is not None and security.HasPasskeys(conn, row["participant_id"]):
        # Once someone has a passkey, their password no longer logs them in.
        return redirect(url_for("LoginPasskey"))

    if request.method == "POST":
        locked = security.LockedUntil(conn, _UserKey(username), Now())
        if locked:
            flash(_LockedMessage(locked))
            return render_template("login_password.html", username=username)
        password = request.form.get("password", "")
        if row is not None and check_password_hash(row["password_hash"], password):
            participant = house.participants.get(row["participant_id"])
            reason = _LoginBlockedReason(participant)
            if reason:
                flash(reason)
                return render_template("login_password.html", username=username)
            _CompleteLogin(participant, username)
            flash(f"Welcome, {participant.name}.")
            return redirect(_SafeNext() or url_for("Dashboard"))
        locked = security.RecordFailure(conn, _UserKey(username), Now())
        if locked:
            flash(_LockedMessage(locked))
            return render_template("login_password.html", username=username)
        return render_template("login_retry.html", username=username)

    return render_template("login_password.html", username=username)


def _SafeNext():
    """A ?next= target, but only a path on this site (never another site)."""
    target = request.args.get("next") or ""
    return target if target.startswith("/") and not target.startswith("//") else None


def _Sandbox():
    """Whether this copy of the site is the practice sandbox (config sets MEETINGHOUSE_SANDBOX=1).

    The sandbox lets any visitor step into a pretend Member's account, so
    it must only ever run on its own database filled by sandbox.py, never
    on the live site.
    """
    return os.environ.get("MEETINGHOUSE_SANDBOX") == "1"


def _SandboxMembers():
    """Pretend Members to step into: the eight from Ithaca, then one from each
    group when the sandbox has been made bigger (not all two thousand)."""
    import sandbox

    rows = conn.execute("SELECT username, participant_id FROM credentials ORDER BY username").fetchall()
    known = [r for r in rows if r["participant_id"] in house.participants]
    originals = {m[0] for m in sandbox.MEMBERS}
    many_groups = len({house.GroupOf(r["participant_id"]) for r in known}) > 1
    picked, seen_groups = [], set()
    for row in sorted(known, key=lambda r: (r["username"] not in originals, house.GroupOf(r["participant_id"]), r["username"])):
        group = house.GroupOf(row["participant_id"])
        if row["username"] not in originals:
            if group in seen_groups or len(picked) >= 48:
                continue
            seen_groups.add(group)
        name = house.participants[row["participant_id"]].name
        picked.append({"username": row["username"], "name": f"{name} (Group {group})" if many_groups else name})
    return picked


_sandbox_rebuild_runner = {"run": None}  # tests set this to rebuild in the same process


@app.route("/sandbox/errors")
def SandboxErrors():
    """In the practice sandbox only: its newest error reports, as plain text, so a
    problem the site check finds can be read without logging in to the server.
    (Reports never hold form fields, query strings or cookies; everyone here is pretend.)"""
    if not _Sandbox():
        abort(404)
    reports = errors.Recent(5)
    text = ("\n\n" + "=" * 70 + "\n\n").join(reports) if reports else "No errors recorded."
    return text, 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.route("/sandbox/tour")
def SandboxTour():
    """In the practice sandbox only: a link to a live example of every step."""
    if not _Sandbox():
        abort(404)
    open_topics = sorted((t for t in house.topics.values() if not t.closed), key=lambda t: t.created_at)

    def First(test):
        return next((t for t in open_topics if test(t)), None)

    forum, rules, jury = Subsection.FORUM, Subsection.RULES, Subsection.JURY
    splits = groups.Splits(conn)

    def SplitAt(phase):
        return next((s for s in splits if s["phase"] == phase), None)

    deciding = SplitAt("deciding")
    return render_template(
        "sandbox_tour.html",
        dividing=[
            ("Deciding whether to split", "Members of the group Vote Yes, Abstain or No on splitting it.",
             url_for("TopicDetail", topic_id=deciding["topic_id"]) if deciding else None,
             f"Group {deciding['group_name']}" if deciding else None),
            ("Suggesting ways to split", "The map is drawn in circles; the software offers two ways and Members can suggest more.",
             url_for("SplitPage", split_id=SplitAt("suggesting")["id"]) if SplitAt("suggesting") else None,
             f"Group {SplitAt('suggesting')['group_name']}" if SplitAt("suggesting") else None),
            ("Voting on a way", "Members rank the ways by Ranked Choice.",
             url_for("SplitPage", split_id=SplitAt("rating")["id"]) if SplitAt("rating") else None,
             f"Group {SplitAt('rating')['group_name']}" if SplitAt("rating") else None),
            ("Split, and named", "The two new groups, each named after an animal from where its Members live.",
             url_for("SplitPage", split_id=SplitAt("done")["id"]) if SplitAt("done") else None,
             f"Group {SplitAt('done')['group_name']}" if SplitAt("done") else None),
        ],
        votes=[
            ("Forum", "A Discussion, with no Question yet", First(lambda t: t.subsection is forum and not t.poll_question)),
            ("Forum", "Yes, Abstain or No", First(lambda t: t.subsection is forum and t.poll_question and t.vote_kind == meetinghouse.YES_NO)),
            ("Forum", "Ranked Choice", First(lambda t: t.subsection is forum and t.vote_kind == "ranked")),
            ("Forum", "Distribute the Points", First(lambda t: t.subsection is forum and t.vote_kind == "points")),
            ("Rules Committee", "Changing a setting", First(lambda t: t.subsection is rules and t.proposed_change is not None)),
            ("Rules Committee", "Approving a software change", First(lambda t: t.subsection is rules and t.software_ref)),
            ("Rules Committee", "Adding an ID-check company", First(lambda t: t.subsection is rules and (t.decision or {}).get("kind") == "company_add")),
            ("Rules Committee", "Choosing the Fiscal Host", First(lambda t: t.subsection is rules and (t.decision or {}).get("kind") == "fiscal_host")),
            ("Rules Committee", "A group renaming itself", First(lambda t: t.subsection is rules and (t.decision or {}).get("kind") == "group_name")),
            ("Rules Committee", "A Discussion, with no Question yet", First(lambda t: t.subsection is rules and not t.poll_question and not t.split_group)),
            ("Jury", "Whether to dismiss a Member for a time", First(lambda t: t.subsection is jury)),
        ],
        big_enough=len(house.participants) >= 100,
    )


@app.route("/sandbox/controls", methods=["GET", "POST"])
def SandboxControls():
    """In the practice sandbox only: choose how big the pretend Meeting is, and rebuild it."""
    import sandbox

    if not _Sandbox():
        abort(404)
    if request.method == "POST":
        settings = sandbox.CleanSettings(request.form)
        if sandbox.StartRebuild(DB_PATH, UPLOAD_DIR, settings, run=_sandbox_rebuild_runner["run"]):
            session.clear()
            flash("Rebuilding the pretend Meeting. A big one takes a minute or two: reload this page to see when it's ready.")
        else:
            flash("The pretend Meeting is already being rebuilt. Reload this page in a minute.")
        return redirect(url_for("SandboxControls"))
    sizes = {}
    for pid in house.participants:
        sizes[house.GroupOf(pid)] = sizes.get(house.GroupOf(pid), 0) + 1
    return render_template(
        "sandbox_controls.html",
        settings=sandbox.LoadSettings(DB_PATH),
        limits=sandbox.LIMITS,
        continent_names=sandbox.CONTINENT_NAMES,
        members=len(house.participants),
        rebuilding=sandbox.RebuildStarted(DB_PATH),
        group_sizes=sorted(sizes.items()),
        conversations=len(house.topics),
    )


_last_test_email = {"at": None}


@app.route("/sandbox/test-email", methods=["POST"])
def SandboxTestEmail():
    """In the practice sandbox only: send one test email to the error-report address
    (never to an address a visitor types), at most once a minute."""
    if not _Sandbox():
        abort(404)
    now = Now()
    last = _last_test_email["at"]
    if last and now - last < dt.timedelta(minutes=1):
        flash("A test email was just sent. Please wait a minute before sending another.")
        return redirect(url_for("SandboxControls"))
    _last_test_email["at"] = now
    sent, message = mailer.Test(os.environ.get("MEETINGHOUSE_ERROR_EMAIL", "").split(",")[0].strip(), request.host)
    flash(message)
    return redirect(url_for("SandboxControls"))


@app.route("/sandbox/as/<username>", methods=["POST"])
def SandboxStepIn(username):
    """In the practice sandbox only: become one of the pretend Members."""
    if not _Sandbox():
        abort(404)
    row = persistence.GetCredentialsByUsername(conn, username)
    if row is None or row["participant_id"] not in house.participants:
        abort(404)
    session.clear()
    session["participant_id"] = row["participant_id"]
    flash(f"You are now {house.participants[row['participant_id']].name}, a pretend Member. Look around, comment and Vote.")
    return redirect(url_for("Dashboard"))


@app.route("/logout")
def Logout():
    session.pop("participant_id", None)
    return redirect(url_for("Login"))


@app.route("/login/claim", methods=["POST"])
def LoginClaim():
    """"This is a new login": `username` is taken, so offer an alternative."""
    username = request.form.get("username", "").strip()
    if not username:
        return redirect(url_for("Login"))
    return render_template("username_taken.html", taken_username=username, suggestion=_SuggestUsername(username))


@app.route("/register/start", methods=["POST"])
def RegisterStart():
    """Claim `username` for a new Member, or bounce back if it's (now) taken."""
    username = request.form.get("username", "").strip()
    if not username:
        flash("Choose a login.")
        return redirect(url_for("Login"))
    if persistence.GetCredentialsByUsername(conn, username) is not None:
        return render_template("username_taken.html", taken_username=username, suggestion=_SuggestUsername(username))
    session["pending_username"] = username
    return redirect(url_for("Register"))


@app.route("/register", methods=["GET", "POST"])
def Register():
    """Step one of joining: name, email and town. No password, ever.

    The account is created straight away but can't take part until the
    person has added a passkey and passed the ID check (see Join).
    """
    username = session.get("pending_username")
    if not username:
        flash("Start from the login page to join.")
        return redirect(url_for("Login"))
    if not _Providers():  # before an ID-check company is approved, nobody can join: say so first
        return render_template("not_open.html", username=username)

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip()
        town = request.form.get("town", "").strip()
        zip_code = request.form.get("zip", "").strip()
        country = request.form.get("country", "").strip()
        errors = []
        if not name:
            errors.append("Your whole real name is required.")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            errors.append("A working email address is required: it's how you get back in if you lose your device.")
        if not town:
            errors.append("Your town is required.")
        if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z \-]{1,9}", zip_code):
            errors.append("Your postal code is required.")
        if not country:
            errors.append("Your country is required.")
        if not request.form.get("agree"):
            errors.append("Please tick the box to show you've read how your name, photo and ID are handled.")
        if errors:
            for error in errors:
                flash(error)
            return render_template("register.html", username=username, form=request.form, providers=_Providers())

        with LOCK:
            if persistence.GetCredentialsByUsername(conn, username) is not None:
                flash("That login was just taken. Please choose another.")
                return render_template(
                    "username_taken.html", taken_username=username, suggestion=_SuggestUsername(username)
                )
            participant = house.RegisterParticipant(name)
            persistence.SaveParticipant(conn, participant)
            security.CreatePendingStatus(conn, participant.id)
            try:
                persistence.SetCredentials(conn, participant.id, username, security.NO_PASSWORD)
            except sqlite3.IntegrityError:
                flash("That login was just taken. Please choose another.")
                return render_template(
                    "username_taken.html", taken_username=username, suggestion=_SuggestUsername(username)
                )
            security.UpdateMember(conn, participant.id, email=email, town=town, zip=zip_code, country=country)

        session.pop("pending_username", None)
        session["participant_id"] = participant.id
        return redirect(url_for("Join"))

    return render_template("register.html", username=username, form={}, providers=_Providers())


@app.route("/join")
def Join():
    """Steps two and three of joining: add a passkey, then pass the ID check."""
    guard = RequireLogin()
    if guard:
        return guard
    if security.IsActivated(conn, g.participant.id):
        return redirect(url_for("Dashboard"))
    latest = security.LatestIdSession(conn, g.participant.id, idcheck.JOIN)
    return render_template(
        "join.html",
        try_again=_JoinWaitUntil(g.participant.id, Now()),
        review=security.GetFaceReview(conn, g.participant.id),
        has_passkey=security.HasPasskeys(conn, g.participant.id),
        latest=latest,
        providers=_Providers(),
    )


def _JoinWaitUntil(participant_id, now):
    """When someone the Jury couldn't clear can try joining again, or None if they can now
    (or are waiting on the Jury, kept out, or never matched anyone)."""
    review = security.GetFaceReview(conn, participant_id)
    if review is None:
        return None
    if review["stage"] in ("jury", "second_look", "kept_out"):
        return dt.date.max
    if review["stage"] == "refused":
        again = dt.datetime.fromisoformat(review["updated_at"]) + sameperson.REFUSAL_WAIT
        return again if now < again else None
    return None


def _StartIdCheck(purpose):
    """Start an ID check with the approved company the Member chose."""
    if not _Providers():
        flash("ID checks aren't available yet, so joining and renewing are paused. Please try again later.")
        return None
    provider = idcheck.GetProvider(request.form.get("provider") or None, _ApprovedCompanies())
    if provider is None:
        flash("Choose one of the ID-check companies on the list.")
        return None
    session_id = security.StartIdSession(conn, g.participant.id, purpose, provider.name, Now())
    return_url = _SiteAddress() + url_for("IdCheckReturn", session_id=session_id)
    try:
        target, reference = provider.Start(session_id, g.participant.id, purpose, return_url, url_for)
    except idcheck.NotAvailable as exc:
        flash(str(exc))
        return None
    if reference:
        security.SetIdSessionReference(conn, session_id, reference)
    return target


@app.route("/join/idcheck", methods=["POST"])
def JoinIdCheck():
    guard = RequireLogin()
    if guard:
        return guard
    if security.IsActivated(conn, g.participant.id):
        return redirect(url_for("Dashboard"))
    if not security.HasPasskeys(conn, g.participant.id) and not _Sandbox():
        flash("Add your passkey first, so only you can log in to the account you're about to verify.")
        return redirect(url_for("Join"))
    if _JoinWaitUntil(g.participant.id, Now()):
        return redirect(url_for("Join"))
    target = _StartIdCheck(idcheck.JOIN)
    return redirect(target or url_for("Join"))


@app.route("/account/renew", methods=["POST"])
def RenewIdCheck():
    """The yearly "I'm still here": a live selfie matched to the member's face."""
    guard = RequireLogin()
    if guard:
        return guard
    if not security.IsActivated(conn, g.participant.id):
        return redirect(url_for("Join"))
    target = _StartIdCheck(idcheck.RENEWAL)
    return redirect(target or url_for("Account"))


def ApplyIdResult(result: idcheck.IdResult):
    """Act on an ID-check outcome, whichever service it came from. Returns the session row."""
    row = security.GetIdSession(conn, result.session_id)
    if row is None or row["status"] != "pending":
        return row
    participant = house.participants.get(row["participant_id"])
    if participant is None:
        return row
    now = Now()
    security.FinishIdSession(conn, result.session_id, result.outcome, result.reference, now)
    if result.outcome != idcheck.APPROVED:
        return security.GetIdSession(conn, result.session_id)

    if result.selfie:
        participant_dir = os.path.join(UPLOAD_DIR, participant.id)
        os.makedirs(participant_dir, exist_ok=True)
        if row["purpose"] == idcheck.RETAKE:
            # Keep the first selfie: the Jury sees both if the new one still matches.
            old = security.GetMember(conn, participant.id)["photo_path"]
            if old and os.path.isfile(old):
                first = os.path.join(participant_dir, "first-selfie" + os.path.splitext(old)[1])
                os.replace(old, first)
        path = os.path.join(participant_dir, f"photo.{result.selfie_ext}")
        with open(path, "wb") as f:
            f.write(result.selfie)
        security.UpdateMember(conn, participant.id, photo_path=path)
        face_print = _FacePrinter().Print(result.selfie)
        security.SetFacePrint(conn, participant.id, facecheck.Encode(face_print) if face_print else "")
    security.UpdateMember(
        conn, participant.id, verified_at=now, verified_country=result.country, verified_ref=result.reference
    )
    if row["purpose"] in (idcheck.JOIN, idcheck.RETAKE):
        if not security.IsActivated(conn, participant.id):
            with LOCK:
                _CheckFaceThenAdmit(participant, row["purpose"], now)
    elif row["purpose"] == idcheck.MOVE:
        move = security.TakePendingMove(conn, participant.id)
        if move is not None:
            security.UpdateMember(conn, participant.id, town=move["town"], zip=move["zip"], country=move["country"])
            with LOCK:
                groups.MoveMember(house, conn, participant.id, _SpotOf(participant.id), now)
    else:
        with LOCK:
            participant.SignForm(signed_date=now.date())
            persistence.SaveParticipant(conn, participant)
        security.UpdateMember(conn, participant.id, reminders_sent="")
        persistence.LogEvent(conn, {"kind": "member_renewed", "at": now, "participant_id": participant.id})
    return security.GetIdSession(conn, result.session_id)


def _CheckFaceThenAdmit(participant, purpose, now):
    """Compare the newcomer's face print with everyone's (see the design's
    "When a face matches"). No match: they're in. A match after joining:
    ask for a new selfie. Still a match after that: the Jury decides."""
    prints = security.FacePrints(conn)
    own = facecheck.Decode(prints.pop(participant.id, ""))
    others = {pid: facecheck.Decode(p) for pid, p in prints.items() if pid in house.participants}
    matches = facecheck.Matches(own, others) if own else []
    if not matches:
        if security.GetFaceReview(conn, participant.id) is not None:
            review = security.GetFaceReview(conn, participant.id)
            security.SetFaceReview(conn, participant.id, review["matched_id"], 0.0, "admitted", now)
        tick_runner.AdmitMember(house, conn, participant, now, extra="Your ID check passed. ", spot_of=_SpotOf)
        return
    match_id, similarity = matches[0]
    also = [pid for pid, _ in matches[1:]]
    if purpose == idcheck.JOIN:
        security.SetFaceReview(conn, participant.id, match_id, similarity, "retake", now)
        persistence.LogEvent(conn, {"kind": "face_match_retake", "at": now, "participant_id": participant.id})
        return
    prev_len = len(house.event_log)
    topic = house.CreateSamePersonCheck(participant.id, match_id, now, also=also)
    persistence.SaveTopic(conn, topic)
    FlushNewEvents(prev_len)
    security.SetFaceReview(conn, participant.id, match_id, similarity, "jury", now, topic.id)


@app.route("/join/retake", methods=["POST"])
def RetakeSelfie():
    """A new live selfie after a face match."""
    guard = RequireLogin()
    if guard:
        return guard
    review = security.GetFaceReview(conn, g.participant.id)
    if review is None or review["stage"] != "retake" or security.IsActivated(conn, g.participant.id):
        return redirect(url_for("Join"))
    target = _StartIdCheck(idcheck.RETAKE)
    return redirect(target or url_for("Join"))


@app.route("/idcheck/practice/<session_id>", methods=["GET", "POST"])
def PracticeIdCheck(session_id):
    """The stand-in ID check for local testing. Unreachable unless config chooses it."""
    provider = idcheck.GetProvider("practice")
    if provider is None:
        abort(404)
    row = security.GetIdSession(conn, session_id)
    if row is None:
        abort(404)
    if request.method == "POST":
        outcome = request.form.get("outcome")
        if outcome not in (idcheck.APPROVED, idcheck.DECLINED, idcheck.DUPLICATE):
            abort(400)
        ApplyIdResult(
            idcheck.IdResult(
                session_id=session_id,
                outcome=outcome,
                reference=f"practice-{session_id[:8]}",
                country="Practice",
                selfie=idcheck.PRACTICE_SELFIE,
                selfie_ext="png",
            )
        )
        return redirect(url_for("IdCheckReturn", session_id=session_id))
    if _Sandbox():
        return render_template("idcheck_sandbox.html", row=row)  # says it checks, then passes everyone
    return render_template("idcheck_practice.html", row=row)


@app.route("/idcheck/return/<session_id>")
def IdCheckReturn(session_id):
    """Where the ID-check service sends the person back to."""
    row = security.GetIdSession(conn, session_id)
    if row is None:
        abort(404)
    provider = idcheck.GetProvider(row["provider"])
    if row["status"] == "pending" and provider is not None:
        try:
            result = provider.Fetch(row)
        except Exception as exc:  # the webhook will still deliver it
            app.logger.info("Couldn't fetch ID-check result yet: %s", exc)
            result = None
        if result is not None:
            with LOCK:
                row = ApplyIdResult(result)
    return render_template(
        "idcheck_return.html",
        row=row,
        activated=security.IsActivated(conn, row["participant_id"]),
        review=security.GetFaceReview(conn, row["participant_id"]),
    )


@app.route("/idcheck/didit/webhook", methods=["POST"])
def DiditWebhook():
    """Didit's signed notice that a check finished. Anything unsigned is refused."""
    provider = idcheck.GetProvider("didit")
    if provider is None:
        abort(404)
    body = provider.VerifyWebhook(request.get_data(), request.headers, time.time())
    if body is None:
        return jsonify(error="bad signature"), 401
    metadata = body.get("metadata") or {}
    row = security.GetIdSession(conn, metadata.get("meetinghouse_session", "")) or security.FindIdSessionByReference(
        conn, body.get("session_id", "")
    )
    if row is None:
        return jsonify(ok=True, note="unknown session")
    decision = dict(body.get("decision") or {})
    decision.setdefault("status", body.get("status", ""))
    decision.setdefault("session_id", body.get("session_id", ""))
    result = provider.Interpret(row["id"], row["purpose"], decision)
    if result is not None:
        with LOCK:
            ApplyIdResult(result)
    return jsonify(ok=True)


@app.route("/photo/<participant_id>")
def MemberPhoto(participant_id):
    """A member's verified selfie. Public, like their name."""
    if participant_id not in house.participants:
        abort(404)
    if house.participants[participant_id].HasLeft():
        return send_file(os.path.join(app.static_folder, "left-meetinghouse.svg"), mimetype="image/svg+xml")
    path = security.GetMember(conn, participant_id)["photo_path"]
    if not path or not os.path.isfile(path):
        abort(404)
    return send_file(path)


def _FirstSelfie(participant_id):
    """The path of a newcomer's first selfie, kept when a new one was asked for, or None."""
    folder = os.path.join(UPLOAD_DIR, participant_id or "")
    if not participant_id or not os.path.isdir(folder):
        return None
    for name in os.listdir(folder):
        if name.startswith("first-selfie"):
            return os.path.join(folder, name)
    return None


@app.route("/photo/<participant_id>/first")
def FirstSelfie(participant_id):
    """A newcomer's first selfie, shown beside the new one on a same-person Jury Conversation."""
    if participant_id not in house.participants or not any(
        t.same_as_id and t.target_participant_id == participant_id for t in house.topics.values()
    ):
        abort(404)
    path = _FirstSelfie(participant_id)
    if path is None:
        abort(404)
    return send_file(path)


@app.route("/same-person/<token>", methods=["GET", "POST"])
def SamePersonEvidence(token):
    """Where a newcomer, or the Member whose face matches theirs, sends the Jury a photo and some words."""
    link = sameperson.GetLink(conn, token)
    topic = house.topics.get(link["topic_id"]) if link else None
    if link is None or topic is None:
        abort(404)
    person = house.participants.get(link["participant_id"])
    if request.method == "POST":
        if topic.closed:
            flash("This Jury Conversation has closed, so nothing more can be added.")
            return redirect(url_for("SamePersonEvidence", token=token))
        text = request.form.get("text", "")
        photo_path = ""
        upload = request.files.get("photo")
        if upload and upload.filename:
            ext = os.path.splitext(upload.filename)[1].lower()
            if ext not in (".jpg", ".jpeg", ".png", ".heic", ".webp"):
                flash("Send the photo as a JPEG, PNG, HEIC or WebP picture.")
                return redirect(url_for("SamePersonEvidence", token=token))
            folder = os.path.join(UPLOAD_DIR, "evidence", topic.id)
            os.makedirs(folder, exist_ok=True)
            photo_path = os.path.join(folder, f"{len(topic.evidence) + 1}{ext}")
            upload.save(photo_path)
        try:
            with LOCK:
                prev_len = len(house.event_log)
                house.AddEvidence(topic.id, link["role"], link["participant_id"], text, photo_path, Now())
                persistence.SaveTopic(conn, topic)
                FlushNewEvents(prev_len)
            flash("Thank you. It's on the Jury Conversation now, and the Jury has 2 more weeks to look.")
        except MeetinghouseError as exc:
            flash(str(exc))
        return redirect(url_for("SamePersonEvidence", token=token))
    mine = [e for e in topic.evidence if e["participant_id"] == link["participant_id"]]
    return render_template("same_person_evidence.html", topic=topic, person=person, role=link["role"], mine=mine)


@app.route("/evidence/<topic_id>/<int:number>")
def EvidencePhoto(topic_id, number):
    """A photo sent to a same-person Jury Conversation. Public, like the Conversation."""
    topic = house.topics.get(topic_id)
    if topic is None or not 1 <= number <= len(topic.evidence) or not topic.evidence[number - 1]["photo_path"]:
        abort(404)
    path = topic.evidence[number - 1]["photo_path"]
    if not os.path.isfile(path):
        abort(404)
    return send_file(path)


# --- Mailed codes, passkeys and the Account page ------------------------------


def _RpId():
    """The passkey "relying party": the site's domain, e.g. meetinghouse.ai."""
    return os.environ.get("MEETINGHOUSE_RP_ID") or request.host.split(":")[0]


def _Origins():
    """Web addresses passkeys may be used from (config.py sets the live ones)."""
    raw = os.environ.get("MEETINGHOUSE_ORIGINS", "")
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    return origins or [request.host_url.rstrip("/")]


def _SiteAddress():
    return _Origins()[0]


@app.route("/login/recover", methods=["GET", "POST"])
def LoginRecover():
    """Lost your device? Ask for a recovery code by email; it works 48 hours later."""
    username = session.get("login_username")
    if not username:
        return redirect(url_for("Login"))
    row = persistence.GetCredentialsByUsername(conn, username)
    if row is None:
        return redirect(url_for("Login"))
    member = security.GetMember(conn, row["participant_id"])
    if request.method == "POST":
        if not member["email"]:
            flash("There's no email address on this account, so it can't be recovered by email.")
            return redirect(url_for("LoginRecover"))
        token, code = security.RequestRecovery(conn, row["participant_id"], Now())
        usable = Now() + security.RECOVERY_WAIT
        mailer.Send(
            member["email"],
            "Someone asked to recover your Meetinghouse login",
            f"Someone asked to recover the Meetinghouse login \"{username}\".\n\n"
            f"If this wasn't you, cancel it now: {_SiteAddress()}{url_for('CancelRecovery', token=token)}\n\n"
            f"If it was you: from {usable:%B} {usable.day} at {usable:%H:%M} UTC (48 hours from now, a safety wait), "
            f"go to {_SiteAddress()}, type your user name, choose \"Lost your device?\" and enter this code: "
            f"{security.FormatCode(code)}\n\nThe code works once and expires after 7 days.\n\nMeetinghouse",
        )
        flash("We've emailed you a recovery code. For your safety it starts working in 48 hours.")
        return redirect(url_for("LoginRecover"))
    return render_template(
        "login_recover.html",
        username=username,
        has_email=bool(member["email"]),
        pending=security.PendingRecovery(conn, row["participant_id"]),
    )


@app.route("/login/code", methods=["POST"])
def LoginCode():
    """Use the emailed recovery code (after the wait): logs in and clears the lost passkeys."""
    username = session.get("login_username")
    row = persistence.GetCredentialsByUsername(conn, username) if username else None
    if row is None:
        return redirect(url_for("Login"))
    key = _UserKey(username)
    locked = security.LockedUntil(conn, key, Now())
    if locked:
        flash(_LockedMessage(locked))
        return redirect(url_for("LoginRecover"))
    outcome = security.UseRecoveryCode(conn, row["participant_id"], request.form.get("code", ""), Now())
    if outcome == "too_soon":
        pending = security.PendingRecovery(conn, row["participant_id"])
        flash(f"That code is right, but it only starts working on {pending['usable_from']:%B} {pending['usable_from'].day} at {pending['usable_from']:%H:%M} UTC.")
        return redirect(url_for("LoginRecover"))
    if outcome != "ok":
        locked = security.RecordFailure(conn, key, Now())
        flash(_LockedMessage(locked) if locked else "That code didn't match. Check the email and try again.")
        return redirect(url_for("LoginRecover"))
    participant = house.participants.get(row["participant_id"])
    reason = _LoginBlockedReason(participant)
    if reason:
        flash(reason)
        return redirect(url_for("Login"))
    security.RemoveAllPasskeys(conn, participant.id)  # the lost device must not work any more
    persistence.LogEvent(conn, {"kind": "login_recovered", "at": Now(), "participant_id": participant.id})
    _CompleteLogin(participant, username)
    flash("You're back in. Your old passkeys were removed: add a passkey on this device now so you can log in next time.")
    return redirect(url_for("Account"))


@app.route("/recover/cancel/<token>")
def CancelRecovery(token):
    participant_id = security.CancelRecovery(conn, token)
    if participant_id is None:
        return render_template("message.html", title="Nothing to cancel",
                               text="That recovery request was already used, cancelled or replaced.")
    return render_template("message.html", title="Recovery cancelled",
                           text="Nobody can use that recovery code now. Your login is unchanged.")


@app.route("/login/passkey")
def LoginPasskey():
    username = session.get("login_username")
    if not username:
        return redirect(url_for("Login"))
    return render_template("login_passkey.html", username=username)


@app.route("/login/passkey/options", methods=["POST"])
def LoginPasskeyOptions():
    username = session.get("login_username")
    row = persistence.GetCredentialsByUsername(conn, username) if username else None
    if row is None:
        return jsonify(error="Start again from the login page."), 400
    passkeys = security.ListPasskeys(conn, row["participant_id"])
    if not passkeys:
        return jsonify(error="This account has no passkey yet."), 400
    options = generate_authentication_options(
        rp_id=_RpId(),
        allow_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(p["credential_id"])) for p in passkeys],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    session["passkey_login_challenge"] = bytes_to_base64url(options.challenge)
    return app.response_class(options_to_json(options), mimetype="application/json")


@app.route("/login/passkey/verify", methods=["POST"])
def LoginPasskeyVerify():
    username = session.get("login_username")
    challenge = session.pop("passkey_login_challenge", None)
    row = persistence.GetCredentialsByUsername(conn, username) if username else None
    if row is None or challenge is None:
        return jsonify(error="Start again from the login page."), 400
    credential = (request.get_json(silent=True) or {}).get("credential") or {}
    stored = security.GetPasskey(conn, str(credential.get("id", "")))
    if stored is None or stored["participant_id"] != row["participant_id"]:
        return jsonify(error="That passkey isn't registered for this account."), 400
    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(challenge),
            expected_rp_id=_RpId(),
            expected_origin=_Origins(),
            credential_public_key=stored["public_key"],
            credential_current_sign_count=stored["sign_count"],
            require_user_verification=True,
        )
    except Exception as exc:  # any verification failure means: not let in
        app.logger.info("Passkey login refused for %s: %s", username, exc)
        return jsonify(error="That passkey couldn't be verified. Please try again."), 400
    participant = house.participants.get(row["participant_id"])
    reason = _LoginBlockedReason(participant)
    if reason:
        return jsonify(error=reason), 403
    security.TouchPasskey(conn, stored["credential_id"], verified.new_sign_count, Now())
    _CompleteLogin(participant, username)
    flash(f"Welcome, {participant.name}.")
    return jsonify(ok=True, redirect=url_for("Dashboard"))


@app.route("/account")
def Account():
    guard = RequireLogin()
    if guard:
        return guard
    participant_id = g.participant.id
    creds = persistence.GetCredentialsForParticipant(conn, participant_id)
    member = security.GetMember(conn, participant_id)
    latest = g.participant.LatestFormDate()
    return render_template(
        "account.html",
        username=creds["username"] if creds else "",
        activated=security.IsActivated(conn, participant_id),
        passkeys=security.ListPasskeys(conn, participant_id),
        has_password=bool(creds) and creds["password_hash"] != security.NO_PASSWORD,
        member=member,
        renew_by=(latest + dt.timedelta(days=365)) if latest else None,
        paused=security.IsActivated(conn, participant_id) and not g.participant.IsParticipant(Now()),
        providers=_Providers(),
    )


@app.route("/account/leave", methods=["GET", "POST"])
def LeaveMeetinghouse():
    """Leave Meetinghouse for good (see the design's "Leaving Meetinghouse")."""
    guard = RequireLogin()
    if guard:
        return guard
    participant = g.participant
    if request.method == "GET":
        return render_template("leave.html")
    if request.form.get("confirm") != "yes":
        flash("Please tick the box to confirm that you want to leave.")
        return redirect(url_for("LeaveMeetinghouse"))
    now = Now()
    email = (security.GetMember(conn, participant.id) or {"email": ""})["email"]
    with LOCK:
        prev_len = len(house.event_log)
        changed = house.Leave(participant.id, now)
        persistence.SaveParticipant(conn, participant)
        for topic in changed:
            persistence.SaveTopic(conn, topic)
        FlushNewEvents(prev_len)
    persistence.ForgetPersonalDetails(conn, participant.id)
    security.ForgetMember(conn, participant.id)
    if not tick_runner.KeepFacePrint(house, participant.id, now):
        security.SetFacePrint(conn, participant.id, "")
    if email:
        mailer.Send(
            email,
            "You have left Meetinghouse",
            f"Dear {participant.name},\n\nYou have left Meetinghouse. Your Comments and Votes came off every open "
            "Conversation, and your email address, photo and passkeys have been deleted. Your Comments and Votes in "
            "closed Conversations stay on the record under your name.\n\n"
            f"You're welcome back any time: join again at {_SiteAddress()}.\n\nMeetinghouse",
        )
    session.clear()
    return render_template(
        "message.html",
        title="You have left Meetinghouse",
        text="Your Comments and Votes came off every open Conversation, and your email address, photo and passkeys "
        "have been deleted. You're welcome back any time: join again as a new Member.",
    )


@app.route("/account/details", methods=["POST"])
def AccountDetails():
    guard = RequireLogin()
    if guard:
        return guard
    email = request.form.get("email", "").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        flash("Please give a working email address.")
        return redirect(url_for("Account"))
    security.UpdateMember(conn, g.participant.id, email=email)
    flash("Saved.")
    return redirect(url_for("Account"))


@app.route("/account/move", methods=["POST"])
def AccountMove():
    """Moving: the new town, postal code and country, proved by an ID check."""
    guard = RequireLogin()
    if guard:
        return guard
    town = request.form.get("town", "").strip()
    zip_code = request.form.get("zip", "").strip()
    country = request.form.get("country", "").strip().upper()
    if not town or not country:
        flash("Give your new town, postal code and country.")
        return redirect(url_for("Account"))
    security.SetPendingMove(conn, g.participant.id, town, zip_code, country, Now())
    target = _StartIdCheck(idcheck.MOVE)
    return redirect(target or url_for("Account"))


@app.route("/account/passkey/options", methods=["POST"])
def PasskeyRegisterOptions():
    if g.participant is None:
        return jsonify(error="Please log in first."), 401
    creds = persistence.GetCredentialsForParticipant(conn, g.participant.id)
    options = generate_registration_options(
        rp_id=_RpId(),
        rp_name="Meetinghouse",
        user_id=g.participant.id.encode("utf-8"),
        user_name=creds["username"],
        user_display_name=g.participant.name,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(p["credential_id"]))
            for p in security.ListPasskeys(conn, g.participant.id)
        ],
    )
    session["passkey_register_challenge"] = bytes_to_base64url(options.challenge)
    return app.response_class(options_to_json(options), mimetype="application/json")


@app.route("/account/passkey/verify", methods=["POST"])
def PasskeyRegisterVerify():
    if g.participant is None:
        return jsonify(error="Please log in first."), 401
    challenge = session.pop("passkey_register_challenge", None)
    if challenge is None:
        return jsonify(error="Please start again."), 400
    body = request.get_json(silent=True) or {}
    try:
        verified = verify_registration_response(
            credential=body.get("credential") or {},
            expected_challenge=base64url_to_bytes(challenge),
            expected_rp_id=_RpId(),
            expected_origin=_Origins(),
            require_user_verification=True,
        )
    except Exception as exc:
        app.logger.info("Passkey registration refused: %s", exc)
        return jsonify(error="That passkey couldn't be set up. Please try again."), 400
    label = str(body.get("label") or "").strip()[:60] or f"Passkey added {Now():%Y-%m-%d}"
    security.AddPasskey(
        conn,
        g.participant.id,
        bytes_to_base64url(verified.credential_id),
        verified.credential_public_key,
        verified.sign_count,
        label,
        Now(),
    )
    if not security.IsActivated(conn, g.participant.id):
        flash(f"Passkey \u201c{label}\u201d added. Next: the ID check.")
        return jsonify(ok=True, redirect=url_for("Join"))
    flash(f"Passkey \u201c{label}\u201d added. From now on you log in with it.")
    return jsonify(ok=True, redirect=url_for("Account"))


@app.route("/account/passkey/remove", methods=["POST"])
def PasskeyRemove():
    guard = RequireLogin()
    if guard:
        return guard
    creds = persistence.GetCredentialsForParticipant(conn, g.participant.id)
    has_password = creds["password_hash"] != security.NO_PASSWORD
    if len(security.ListPasskeys(conn, g.participant.id)) <= 1 and not has_password:
        flash("That's your only passkey, so it's your only way to log in. Add another passkey first.")
        return redirect(url_for("Account"))
    security.RemovePasskey(conn, g.participant.id, request.form.get("credential_id", ""))
    flash("Passkey removed.")
    return redirect(url_for("Account"))


@app.route("/subsection/<name>")
def SubsectionView(name):
    """Everyone can see everything: no login needed to read."""
    try:
        subsection = Subsection(name.capitalize())
    except ValueError:
        abort(404)
    now = Now()
    topics = [t for t in house.topics.values() if t.subsection is subsection]
    topics.sort(key=lambda t: t.created_at, reverse=True)
    rows = []
    for topic in topics:
        counts = house.EffectiveVoteCounts(topic, now) if topic.HasPoll() and not topic.IsBallot() else None
        rows.append({"topic": topic, "counts": counts})
    return render_template(
        "subsection.html", subsection=subsection, rows=rows, rule=house.current_rules[subsection],
        current_stewards=stewards.CurrentStewards(conn, now) if subsection is Subsection.RULES else [],
        open_steward_votes=stewards.OpenElections(conn) if subsection is Subsection.RULES else [],
        treasury_summary=treasury.Summary(conn, now.date()) if subsection is Subsection.RULES else None,
        money=treasury.Money,
    )


@app.route("/topic/new/<name>", methods=["GET", "POST"])
def NewTopic(name):
    guard = RequireLogin()
    if guard:
        return guard
    try:
        subsection = Subsection(name.capitalize())
    except ValueError:
        abort(404)

    def Form(**extra):
        return render_template(
            "new_topic.html",
            subsection=subsection,
            participants=_JuryChoices(),
            settings=_SettingChoices(),
            my_groups=house.GroupsOf(g.participant.id),
            form=request.form,
            **extra,
        )

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip() or None
        poll_question = request.form.get("poll_question", "").strip() or None
        target_participant_id = None
        proposed_change = None
        software_ref = None
        decision = None

        ballot = {}
        if subsection is Subsection.RULES:
            kind = request.form.get("kind")
            if kind == "discussion":
                if not title:
                    flash("Give the Discussion a Title.")
                    return Form()
            else:
                proposed_change, software_ref, decision, error = _ParseRulesQuestion(request.form)
                if error:
                    flash(error)
                    return Form()
                if software_ref and not title:
                    flash("Give the software change a title.")
                    return Form()
                if proposed_change is not None or decision is not None:
                    title = None  # the engine names it, e.g. "Change Forum Approval from 66.7% to 70%"
        elif subsection is Subsection.JURY:
            target_participant_id = request.form.get("target_participant_id") or None
        elif poll_question:
            ballot = _ParseBallotKind(request.form)

        try:
            with LOCK:
                prev_len = len(house.event_log)
                topic = house.CreateTopic(
                    g.participant.id,
                    subsection,
                    title,
                    Now(),
                    description=description,
                    poll_question=poll_question,
                    target_participant_id=target_participant_id,
                    proposed_change=proposed_change,
                    software_ref=software_ref,
                    decision=decision,
                    group=request.form.get("group") or "A" if subsection is not Subsection.RULES else "A",
                    **ballot,
                )
                persistence.SaveTopic(conn, topic)
                FlushNewEvents(prev_len)
        except DuplicateTopic as exc:
            return Form(duplicate={"message": str(exc), "topic_id": exc.existing_topic_id})
        except MeetinghouseError as exc:
            flash(str(exc))
            return Form()

        return redirect(url_for("TopicDetail", topic_id=topic.id))

    return Form()


def _Away(participant_id, now):
    """A dismissed Member is gone for the duration: their Comments and Votes are hidden until they return."""
    person = house.participants.get(participant_id)
    return person is not None and person.IsDismissed(now)


def _JuryChoices():
    """Who a Jury Conversation can be about: other current Members, by last name."""
    now = Now()
    people = [
        p
        for p in house.participants.values()
        if p.id != g.participant.id and p.IsActive(now) and security.IsActivated(conn, p.id)
    ]
    return sorted(people, key=lambda p: (p.name.split()[-1].lower() if p.name.split() else "", p.name.lower()))


def _SettingChoices():
    """Every changeable setting, its current value, and every value one vote may move it to."""
    choices = []
    for subsection in Subsection:
        for setting, label in SETTING_NAMES.items():
            low, high = SETTING_LIMITS[(subsection, setting)]
            current = getattr(house.current_rules[subsection], setting)
            choices.append(
                {
                    "key": f"{subsection.value}:{setting}",
                    "label": f"{subsection.value} {label}",
                    "current": current,
                    "options": [{"percent": f"{v * 100:.1f}".removesuffix(".0")} for v in AllowedValues(current, low, high)],
                }
            )
    return choices


def _ApprovedCompanies():
    """The ID-check companies the Rules Committee has approved (founding list: this server's)."""
    return persistence.ApprovedCompanies(conn, idcheck.ConfiguredNames())


def _Providers():
    return idcheck.GetProviders(_ApprovedCompanies())


def _ParseRulesQuestion(form):
    """A Rules Question from a form: (setting change, software version, decision, error)."""
    kind = form.get("kind")
    if kind == "software":
        software_ref = form.get("software_ref", "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", software_ref):
            return None, None, None, "Give the full 40-character commit id from GitHub, so exactly that code is what gets approved."
        return None, software_ref, None, None
    if kind in ("company_add", "company_remove"):
        company = form.get("company", "").strip()
        approved = _ApprovedCompanies()
        if kind == "company_add":
            if company not in idcheck.KnownCompanies():
                return None, None, None, "Choose a company Meetinghouse can connect to. A new one first needs a software change."
            if company in approved:
                return None, None, None, f"{company} is already on the approved list."
            if len(approved) >= idcheck.MAX_COMPANIES:
                return None, None, None, f"The approved list holds at most {idcheck.MAX_COMPANIES} companies: remove one first."
        elif company not in approved:
            return None, None, None, "Choose a company that is on the approved list."
        return None, None, {"kind": kind, "company": company}, None
    if kind == "fiscal_host":
        name = form.get("fiscal_host_name", "").strip()
        if not name:
            return None, None, None, "Name the Fiscal Host."
        return None, None, {"kind": "fiscal_host", "name": name, "url": form.get("fiscal_host_url", "").strip()}, None
    change, error = _ParseRuleChange(form)
    return change, None, None, error


def _ParseBallotKind(form):
    """How a Forum Pollster wants the Question answered, as CreateTopic/AttachQuestion arguments."""
    kind = form.get("vote_kind") or meetinghouse.YES_NO
    if kind == meetinghouse.YES_NO:
        return {"vote_kind": kind}
    choices = [line.strip() for line in form.get("choices", "").splitlines() if line.strip()]
    return {"vote_kind": kind, "choices": choices, "seats": form.get("seats") or 1, "points": form.get("points") or None}


def _BallotOrder(topic, participant_id):
    """The choices in this Voter's own random order (the same each time they look),
    so no choice gains by being listed first."""
    import random

    order = list(topic.choices)
    random.Random(f"{topic.id}:{participant_id}").shuffle(order)
    return order


def _ParseRuleChange(form):
    """Read the chosen setting and new value in percent, e.g. "Forum:approval_fraction:65.1"."""
    try:
        subsection_name, setting, percent = form.get("change", "").split(":")
        subsection = Subsection(subsection_name)
        value = round(float(percent) * 10) / 1000
    except ValueError:
        return None, "Choose which setting this Conversation changes, and its new value."
    if setting not in SETTING_NAMES:
        return None, "Choose which setting this Conversation changes, and its new value."
    return RuleChange(subsection=subsection, setting=setting, value=value), None


# A big Conversation's timeline shows this many Comments and Votes at a time.
PAGE_SIZE = 25
# Under the tally, this many reasons for each answer, chosen at random each time.
REASONS_SHOWN = 3


def _NameOf(participant_id):
    person = house.participants.get(participant_id)
    return person.name if person else ""


def _ReasonsByAnswer(topic, now, show_all):
    """The reasons given with each answer, a few chosen at random for each (so nobody
    gets more attention for Voting first or last), or all of one answer if asked.
    Ranked Choice ballots are grouped by their 1st choice; points ballots aren't grouped.
    Returns ([{"answer", "count", "shown"}], the answer shown in full or "")."""
    import random

    if not topic.HasPoll() or topic.vote_kind == meetinghouse.POINTS:
        return [], ""
    groups_ = {}
    for record in house.EffectiveVotes(topic, now):
        if topic.vote_kind == meetinghouse.RANKED:
            answer = record.ranking[0] if record.ranking else ""
        elif topic.same_as_id and record.choice is VoteChoice.ABSTAIN:
            answer = "I can't tell"
        else:
            answer = record.choice.value
        groups_.setdefault(answer, []).append(record)
    result = []
    for answer, records in sorted(groups_.items(), key=lambda kv: -len(kv[1])):
        shown = records if answer == show_all else random.sample(records, min(REASONS_SHOWN, len(records)))
        result.append({"answer": answer, "count": len(records), "shown": shown})
    return result, show_all if show_all in groups_ else ""


@app.route("/topic/<topic_id>")
def TopicDetail(topic_id):
    """Everyone can read a Conversation; only Members can take part."""
    topic = house.topics.get(topic_id)
    if topic is None:
        abort(404)
    now = Now()

    # Ask each Member once per Conversation, the first time they open it
    # with a Question they haven't voted on, whether they'd like to vote.
    ask_to_vote = False
    member = g.participant
    if member is not None and member.IsActive(now) and not topic.closed:
        with LOCK:
            try:
                changed = house.MarkRead(topic_id, g.participant.id, now)
                if (
                    topic.HasPoll()
                    and topic.CurrentVote(g.participant.id) is None
                    and g.participant.id not in topic.asked_to_vote
                ):
                    topic.asked_to_vote.append(g.participant.id)
                    ask_to_vote = changed = True
                if changed:
                    persistence.SaveTopic(conn, topic)
            except MeetinghouseError:
                pass

    # Comments and votes (each with its reason), in the order they happened.
    entries = []
    for history in topic.votes.values():
        for record in history:
            if not _Away(record.participant_id, now) and record.removed_by is None:
                entries.append({"kind": "vote", "at": record.timestamp, "record": record})
    for post in topic.posts:
        if not _Away(post.participant_id, now) and post.removed_by is None:
            entries.append({"kind": "post", "at": post.timestamp, "post": post})
    entries.sort(key=lambda e: e["at"])
    voters = len(house.EffectiveVotes(topic, now)) if topic.HasPoll() else 0

    # A big Conversation: what's new since this Member last looked is marked,
    # the timeline shows the newest PAGE_SIZE at a time, and it can be searched.
    last_seen = persistence.NoteVisit(conn, member.id, topic_id, now) if member is not None else None
    for e in entries:
        e["new"] = last_seen is not None and e["at"] > last_seen
    search = request.args.get("search", "").strip()
    if search:
        needle = search.lower()

        def Words(e):
            who = _NameOf(e["record"].participant_id if e["kind"] == "vote" else e["post"].participant_id)
            text = e["record"].comment if e["kind"] == "vote" else e["post"].text
            return f"{who} {text}".lower()

        entries = [e for e in entries if needle in Words(e)]
    total_entries = len(entries)
    try:
        shown = max(PAGE_SIZE, int(request.args.get("show", PAGE_SIZE)))
    except ValueError:
        shown = PAGE_SIZE
    earlier = max(0, total_entries - shown)
    entries = entries[earlier:]
    new_count = sum(1 for e in entries if e["new"])
    reasons, all_reasons_for = _ReasonsByAnswer(topic, now, request.args.get("answer", ""))

    my_vote = topic.CurrentVote(member.id) if topic.HasPoll() and member else None
    can_act = member is not None and member.IsActive(now) and not topic.closed and house.InGroup(member.id, topic.group)
    first_week = not topic.closed and now - topic.created_at <= dt.timedelta(weeks=1) and topic.subsection is not Subsection.RULES
    return render_template(
        "topic.html",
        topic=topic,
        split=groups.SplitForTopic(conn, topic.id) if topic.split_group else None,
        can_flag=first_week and member is not None and member.id in topic.readers and member.id not in topic.group_flags and member.id != topic.author_id,
        can_move=first_week and member is not None and member.id == topic.author_id,
        move_choices=[grp for grp in house.GroupsOf(member.id) if grp != topic.group] if member else [],
        entries=entries,
        earlier=earlier,
        shown=shown,
        page_size=PAGE_SIZE,
        search=search,
        new_count=new_count,
        last_seen=last_seen,
        reasons=reasons,
        all_reasons_for=all_reasons_for,
        my_vote=my_vote,
        counts=house.EffectiveVoteCounts(topic, now) if topic.HasPoll() else None,
        voters=voters,
        standing=house.BallotStanding(topic, now) if topic.HasPoll() and topic.IsBallot() else None,
        ballot_order=_BallotOrder(topic, member.id if member else "") if topic.IsBallot() else [],
        same_counts=house.SamePersonCounts(topic, now) if topic.same_as_id else None,
        initiator_away=_Away(topic.author_id, now),
        pollster_away=bool(topic.pollster_id) and _Away(topic.pollster_id, now),
        first_selfie=_FirstSelfie(topic.target_participant_id) if topic.same_as_id else None,
        previous_round=house.topics.get(topic.previous_round_id) if topic.previous_round_id else None,
        settings=_SettingChoices() if topic.subsection is Subsection.RULES and not topic.HasPoll() else [],
        form={},
        dismissed_count=house.DismissedCount(topic, now),
        contactors=house.EffectiveReaders(topic, now),
        now=now,
        can_act=can_act,
        ask_question=can_act and not topic.HasPoll(),
        ask_to_vote=ask_to_vote,
        votes_left=topic.RestartsLeft(member.id, "votes") if member else 0,
        posts_left=topic.RestartsLeft(member.id, "posts") if member else 0,
        restart_limit=RESTART_LIMIT,
        setting_now=getattr(house.current_rules[topic.proposed_change.subsection], topic.proposed_change.setting)
        if topic.proposed_change
        else None,
    )


@app.route("/topic/<topic_id>/vote", methods=["POST"])
def CastVote(topic_id):
    guard = RequireLogin()
    if guard:
        return guard
    choice_raw = request.form.get("choice", "")
    comment = request.form.get("comment", "")
    topic = house.topics.get(topic_id)
    ballot = topic is not None and topic.IsBallot()
    if not ballot:
        try:
            choice = VoteChoice(choice_raw)
        except ValueError:
            flash("Choose Yes, Abstain, or No.")
            return redirect(url_for("TopicDetail", topic_id=topic_id))

    try:
        with LOCK:
            prev_len = len(house.event_log)
            topic = house.topics[topic_id]
            before = topic.RestartsLeft(g.participant.id, "votes")
            if ballot and topic.vote_kind == meetinghouse.RANKED:
                ranking, error = _ParseRanking(request.form, topic)
                if error:
                    raise meetinghouse.InvalidTopic(error)
                house.CastBallot(topic_id, g.participant.id, comment, Now(), ranking=ranking)
            elif ballot:
                given = {c: request.form.get(f"points_{i}", "").strip() for i, c in enumerate(topic.choices)}
                house.CastBallot(topic_id, g.participant.id, comment, Now(), points={c: v or 0 for c, v in given.items()})
            else:
                house.CastVote(topic_id, g.participant.id, choice, comment, Now())
            persistence.SaveTopic(conn, topic)
            FlushNewEvents(prev_len)
        left = topic.RestartsLeft(g.participant.id, "votes")
        if before == 0:
            flash("Vote recorded. It counts, but it no longer keeps the Conversation open.")
        elif left == 0:
            flash("Vote recorded. That was the last of your Votes that can keep this Conversation open.")
        else:
            flash(f"Vote recorded. Your Votes can keep this Conversation open {left} more time{'s' if left != 1 else ''}.")
    except (MeetinghouseError, KeyError) as exc:
        flash(str(exc) if isinstance(exc, MeetinghouseError) else "No such Conversation.")
    return redirect(url_for("TopicDetail", topic_id=topic_id))


def _ParseRanking(form, topic):
    """Read "rank_<i>" fields (1st, 2nd, …; blank = not rated) into choices, most preferred first."""
    rated = []
    for i, choice in enumerate(topic.choices):
        raw = form.get(f"rank_{i}", "").strip()
        if not raw:
            continue
        try:
            rated.append((int(raw), choice))
        except ValueError:
            return None, "Rate choices with 1st, 2nd, 3rd and so on."
    ranks = [r for r, _ in rated]
    if len(set(ranks)) != len(ranks):
        return None, "Give each place (1st, 2nd, …) to only one choice."
    return [choice for _, choice in sorted(rated)], None


@app.route("/topic/<topic_id>/post", methods=["POST"])
def AddPost(topic_id):
    guard = RequireLogin()
    if guard:
        return guard
    text = request.form.get("text", "")
    try:
        with LOCK:
            prev_len = len(house.event_log)
            topic = house.topics[topic_id]
            post = house.AddPost(topic_id, g.participant.id, text, Now())
            persistence.SaveTopic(conn, topic)
            FlushNewEvents(prev_len)
        if post.near_identical_to is not None:
            flash(
                f"This sounds close to what you said on {DayFilter(post.near_identical_to)}. "
                "It's posted, but it won't keep the Conversation open."
            )
        elif not post.extended:
            flash("Posted. Your Comments no longer keep this Conversation open, but everyone can read them.")
    except (MeetinghouseError, KeyError) as exc:
        flash(str(exc) if isinstance(exc, MeetinghouseError) else "No such Conversation.")
    return redirect(url_for("TopicDetail", topic_id=topic_id) + "#discussion")


@app.route("/topic/<topic_id>/question", methods=["POST"])
def AttachQuestion(topic_id):
    """Attach the one Question to a Conversation that has none. The asker is its Pollster."""
    guard = RequireLogin()
    if guard:
        return guard
    try:
        with LOCK:
            prev_len = len(house.event_log)
            topic = house.topics[topic_id]
            if topic.subsection is Subsection.RULES:
                change, software_ref, decision, error = _ParseRulesQuestion(request.form)
                if error:
                    raise meetinghouse.InvalidTopic(error)
                house.AttachRulesQuestion(
                    topic_id, g.participant.id, Now(), proposed_change=change, software_ref=software_ref, decision=decision
                )
            else:
                house.AttachQuestion(
                    topic_id, g.participant.id, request.form.get("question", ""), Now(), **_ParseBallotKind(request.form)
                )
            persistence.SaveTopic(conn, topic)
            FlushNewEvents(prev_len)
        flash(
            f"Your Question is attached and you are its Pollster. Everyone can Vote on it now, "
            f"and the Conversation stays open at least {topic.rules.min_life.days // 7} weeks."
        )
    except (MeetinghouseError, KeyError) as exc:
        flash(str(exc) if isinstance(exc, MeetinghouseError) else "No such Conversation.")
    return redirect(url_for("TopicDetail", topic_id=topic_id))


@app.route("/topic/<topic_id>/revoke", methods=["POST"])
def Revoke(topic_id):
    guard = RequireLogin()
    if guard:
        return guard
    try:
        with LOCK:
            prev_len = len(house.event_log)
            topic = house.topics[topic_id]
            house.RevokeVote(topic_id, g.participant.id, Now())
            persistence.SaveTopic(conn, topic)
            FlushNewEvents(prev_len)
    except MeetinghouseError as exc:
        flash(str(exc))
    return redirect(url_for("TopicDetail", topic_id=topic_id))


@app.route("/current-rules")
def CurrentRules():
    """Every setting, its current level, how far one vote may move it, and any open Conversation about it."""
    rows = []
    last_changes = persistence.LastRuleChanges(conn)
    for subsection in Subsection:
        rule = house.current_rules[subsection]
        for setting, label in SETTING_NAMES.items():
            low, high = SETTING_LIMITS[(subsection, setting)]
            rows.append(
                {
                    "subsection": subsection,
                    "label": label,
                    "current": getattr(rule, setting),
                    "low": low,
                    "high": high,
                    "step_low": AllowedRange(getattr(rule, setting), low, high)[0],
                    "step_high": AllowedRange(getattr(rule, setting), low, high)[1],
                    "open_topic": house.OpenRulesTopicFor(subsection, setting),
                    "last_changed": last_changes.get((subsection.value, setting)),
                }
            )
    known = idcheck.KnownCompanies()
    configured = set(idcheck.ConfiguredNames())
    companies = [
        {"name": n, "label": known[n].label if n in known else n, "connected": n in configured}
        for n in _ApprovedCompanies() if n != "practice"
    ]
    return render_template(
        "current_rules.html", rows=rows, rules=house.current_rules, companies=companies,
        max_companies=idcheck.MAX_COMPANIES, fiscal_host=persistence.FiscalHost(conn),
    )


@app.route("/archive")
def Archive():
    """Search the record. Besides words, three searches made for the Meetinghouse:
    the Members of a group, how Members answered one Question, and everything one
    Member has done (Conversations started, Questions attached, Votes, Comments)."""
    now = Now()
    query = request.args.get("q", "").strip()
    results = house.SearchArchive(query) if query else []
    members = [
        p for p in house.participants.values()
        if not p.HasLeft() and security.IsActivated(conn, p.id)
    ]
    members.sort(key=lambda p: (p.name.split()[-1].lower() if p.name.split() else "", p.name.lower()))

    group = request.args.get("group", "").strip().upper()
    group_members = None
    if group:
        group_members = [p for p in members if house.InGroup(p.id, group)]

    with_questions = sorted(
        (t for t in house.topics.values() if t.HasPoll() and not t.IsBallot()),
        key=lambda t: t.created_at, reverse=True,
    )
    vote_topic = house.topics.get(request.args.get("topic", ""))
    answer = request.args.get("answer", "")
    answered = None
    if vote_topic is not None and vote_topic.HasPoll():
        answered = []
        for pid in vote_topic.votes:
            record = vote_topic.CurrentVote(pid)
            if record is None or record.choice is None or _Away(pid, now):
                continue
            if not answer or record.choice.value == answer:
                answered.append(record)
        answered.sort(key=lambda r: participant_sort_name(r.participant_id))

    person = house.participants.get(request.args.get("member", ""))
    record = None
    if person is not None:
        record = {"started": [], "pollster": [], "votes": [], "comments": []}
        for topic in sorted(house.topics.values(), key=lambda t: t.created_at):
            if topic.author_id == person.id:
                record["started"].append(topic)
            if topic.pollster_id == person.id and topic.author_id != person.id:
                record["pollster"].append(topic)
            vote = topic.CurrentVote(person.id)
            if vote is not None:
                record["votes"].append((topic, vote))
            for post in topic.posts:
                if post.participant_id == person.id and post.removed_by is None:
                    record["comments"].append((topic, post))
        if _Away(person.id, now):
            record = {"away": True}
    return render_template(
        "archive.html", query=query, results=results,
        groups=sorted(groups.Groups(house)), group=group, group_members=group_members,
        with_questions=with_questions, vote_topic=vote_topic, answer=answer, answered=answered,
        members=members, person=person, record=record,
    )


def participant_sort_name(participant_id):
    person = house.participants.get(participant_id)
    name = person.name if person else ""
    return (name.split()[-1].lower() if name.split() else "", name.lower())


# --- Meetinghouse's own duplicate-face check ------------------------------------

_face_printer = None


def _FacePrinter():
    global _face_printer
    if _face_printer is None or not _face_printer.Available():
        _face_printer = facecheck.FacePrinter(MODELS_DIR)
    return _face_printer


# --- The map -------------------------------------------------------------------

_locator = None


def _Locator():
    global _locator
    if _locator is None or (not _locator.Available() and os.path.exists(GEO_PATH)):
        _locator = geo.Locator(GEO_PATH)
    return _locator


def _SpotOf(participant_id):
    return tick_runner.SpotFinder(conn, _Locator())(participant_id)


def _MapDots(now):
    """Every Member as a rough ~5 km square with its towns and how many live
    there; nobody's name, and nothing more exact than the square."""
    locator = _Locator()
    squares = {}
    unplaced = 0
    _MapDots.not_joined = 0
    for participant in house.participants.values():
        if participant.HasLeft() or participant.IsDismissed(now):
            continue
        if not security.IsActivated(conn, participant.id):
            _MapDots.not_joined += 1
            continue
        member = security.GetMember(conn, participant.id)
        if member is None:
            continue
        spot = locator.Locate(member["country"] or member["verified_country"], member["zip"], member["town"])
        if spot is None:
            unplaced += 1
            continue
        key = geo.RoughSpot(*spot)
        square = squares.setdefault(key, {"lat": key[0], "lon": key[1], "count": 0, "towns": set(), "groups": {}})
        square["count"] += 1
        group = house.GroupOf(participant.id)
        square["groups"][group] = square["groups"].get(group, 0) + 1
        if member["town"]:
            square["towns"].add(member["town"].strip())
    dots = [
        dict(d, towns=sorted(d["towns"]), group=max(sorted(d["groups"]), key=lambda g: d["groups"][g]))
        for d in squares.values()
    ]
    return dots, unplaced


@app.route("/map")
def MemberMap():
    """Where Members live, roughly. Public."""
    now = Now()
    available = _Locator().Available()
    dots, unplaced = _MapDots(now) if available else ([], 0)
    groups = sorted({d["group"] for d in dots})
    return render_template(
        "map.html", dots=dots, unplaced=unplaced, available=available, groups=groups,
        not_joined=getattr(_MapDots, "not_joined", 0) if available else 0,
        members=sum(d["count"] for d in dots) + unplaced,
    )


# --- Stewards and the Steward Vote -------------------------------------------------


def _PersonCard(participant_id):
    member = security.GetMember(conn, participant_id)
    return {
        "id": participant_id,
        "name": (house.participants[participant_id].name if participant_id in house.participants else "(unknown)"),
        "town": (member["town"] if member else ""),
    }


@app.route("/stewards")
def StewardsPage():
    """Who the Stewards are, and every Steward Vote. Public."""
    now = Now()
    return render_template(
        "stewards.html",
        current=[dict(s, person=_PersonCard(s["participant_id"])) for s in stewards.CurrentStewards(conn, now)],
        everyone=[dict(s, person=_PersonCard(s["participant_id"])) for s in reversed(stewards.Stewards(conn))],
        elections=stewards.Elections(conn),
        launched=stewards.LaunchedAt(conn),
        first_after=stewards.FIRST_VOTE_AFTER,
        now=now,
    )


def _EmailMember(participant_id, subject, body, reply_to=None):
    steward_mail.EmailSteward(conn, participant_id, subject, body, reply_to)


@app.route("/stewards/list", methods=["GET", "POST"])
def StewardsList():
    """The Stewards' list: public to read, like everything said on it."""
    now = Now()
    me = g.participant.id if g.participant else None
    if request.method == "POST":
        guard = RequireLogin()
        if guard:
            return guard
        try:
            with LOCK:
                if request.form.get("leave"):
                    stewards.LeaveList(conn, me, now)
                    flash("You've left the Stewards' list. Thank you for your Stewardship.")
                else:
                    stewards.PostToList(house, conn, me, request.form.get("text", ""), now, send=_EmailMember)
                    flash("Sent to the Stewards' list.")
        except stewards.StewardError as exc:
            flash(str(exc))
        return redirect(url_for("StewardsList"))
    members = stewards.ListMembers(conn, now)
    return render_template(
        "steward_list.html",
        members=[dict(m, person=_PersonCard(pid)) for pid, m in members.items()],
        messages=[dict(m, person=_PersonCard(m["participant_id"])) for m in reversed(stewards.ListMessages(conn))],
        on_list=me in members,
        can_leave=bool(me in members and members[me].get("handing_over")),
    )


@app.route("/stewards/vote/<election_id>")
def StewardVote(election_id):
    now = Now()
    election = stewards.Election(conn, election_id)
    if election is None:
        abort(404)
    me = g.participant.id if g.participant else None
    if me:
        stewards.Touch(house, conn, election_id, me, now)
    volunteers = [dict(v, person=_PersonCard(v["participant_id"])) for v in stewards.Volunteers(conn, election_id)]
    viewer_key = me or session.setdefault("viewer_key", secrets.token_hex(8))
    ordered = stewards.ViewerOrder(volunteers, viewer_key, election_id)
    ballots = [dict(b, person=_PersonCard(b["participant_id"])) for b in stewards.Ballots(conn, election_id)]
    names = {v["participant_id"]: v["person"]["name"] for v in volunteers}
    my_ballot = next((b for b in ballots if b["participant_id"] == me), None)
    tally = contactors = None
    if election["phase"] == "yesno" or (election["phase"] == "closed" and "tally" in election["result"]):
        tally, contactors = (
            (election["result"]["tally"], election["result"].get("contactors"))
            if election["phase"] == "closed"
            else stewards.YesNoTally(house, conn, election, now)
        )
    return render_template(
        "steward_vote.html",
        election=election,
        volunteers=ordered,
        names=names,
        ballots=ballots,
        my_ballot=my_ballot,
        comments=[dict(c, person=_PersonCard(c["participant_id"])) for c in stewards.Comments(conn, election_id)],
        can_volunteer=me is not None and stewards.CanVolunteer(house, conn, election, me, now) is None,
        why_not=stewards.CanVolunteer(house, conn, election, me, now) if me else None,
        am_volunteer=any(v["participant_id"] == me for v in volunteers),
        is_member=me is not None and g.participant.IsActive(now) and security.IsActivated(conn, me),
        tally=tally,
        contactors=contactors,
        restarts_left=max(0, stewards.RESTART_LIMIT - (my_ballot["changes"] if my_ballot else 0)),
        minimum_life=meetinghouse.MINIMUM_LIFE,
        seasoning=meetinghouse.SEASONING_TIME,
        now=now,
    )


def _StewardAction(election_id, action):
    guard = RequireLogin()
    if guard:
        return guard
    try:
        with LOCK:
            message = action()
        if message:
            flash(message)
    except stewards.StewardError as exc:
        flash(str(exc))
    return redirect(url_for("StewardVote", election_id=election_id))


@app.route("/stewards/vote/<election_id>/volunteer", methods=["POST"])
def StewardVolunteer(election_id):
    return _StewardAction(
        election_id,
        lambda: stewards.Volunteer(house, conn, election_id, g.participant.id, request.form.get("statement", ""), Now())
        or "Thank you for standing. Your name is on the list.",
    )


@app.route("/stewards/vote/<election_id>/withdraw", methods=["POST"])
def StewardWithdraw(election_id):
    return _StewardAction(
        election_id, lambda: stewards.Withdraw(conn, election_id, g.participant.id, Now()) or "You've withdrawn."
    )


@app.route("/stewards/vote/<election_id>/comment", methods=["POST"])
def StewardComment(election_id):
    return _StewardAction(
        election_id,
        lambda: stewards.AddComment(house, conn, election_id, g.participant.id, request.form.get("text", ""), Now()),
    )


@app.route("/stewards/vote/<election_id>/ballot", methods=["POST"])
def StewardBallot(election_id):
    def Cast():
        election = stewards.Election(conn, election_id)
        reason = request.form.get("reason", "")
        if election and election["phase"] == "rating":
            rated = []
            for key, value in request.form.items():
                if key.startswith("rank_") and value.strip():
                    try:
                        rated.append((int(value), key[5:]))
                    except ValueError:
                        raise stewards.StewardError("Rate with numbers: 1 for your first choice, 2 for your second, and so on.")
            numbers = [n for n, _ in rated]
            if len(set(numbers)) != len(numbers):
                raise stewards.StewardError("Give each volunteer a different number.")
            left = stewards.CastBallot(
                house, conn, election_id, g.participant.id, reason, Now(), ranking=[pid for _, pid in sorted(rated)]
            )
        else:
            approvals = {key[7:]: value for key, value in request.form.items() if key.startswith("answer_")}
            left = stewards.CastBallot(house, conn, election_id, g.participant.id, reason, Now(), approvals=approvals)
        return (
            f"Vote recorded. Your Votes can keep this Steward Vote open {left} more time{'s' if left != 1 else ''}."
            if left
            else "Vote recorded. It counts, but it no longer keeps this Steward Vote open."
        )

    return _StewardAction(election_id, Cast)


@app.route("/stewards/thanks", methods=["POST"])
def StewardThanks():
    guard = RequireLogin()
    if guard:
        return guard
    stewards.AnswerThanks(conn, g.participant.id, request.form.get("next") == "yes")
    return redirect(url_for("Dashboard"))


# --- Groups and splitting ---------------------------------------------------------


def _CircleLabel(circle):
    towns = sorted({(security.GetMember(conn, pid) or {"town": ""})["town"].strip() for pid in circle["members"]} - {""})
    return {"towns": towns, "count": len(circle["members"]), "lat": circle["lat"], "lon": circle["lon"], "radius_km": circle["radius_km"]}


@app.route("/groups")
def GroupsPage():
    """Every group, how many Members it has, and any split under way. Public."""
    now = Now()
    all_groups = groups.Groups(house)
    rows = []
    for name, members in all_groups.items():
        active = groups.ActiveMembers(house, conn, name, now)
        rows.append({
            "name": name,
            "members": len(active),
            "can_propose": g.participant is not None and groups.CanProposeSplit(house, conn, name, g.participant.id, now) is None,
            "why_not": groups.CanProposeSplit(house, conn, name, g.participant.id, now) if g.participant else None,
            "mine": g.participant is not None and house.InGroup(g.participant.id, name),
            "animal": _GroupNames().get(name),
        })
    return render_template(
        "groups.html",
        rows=rows,
        splits=groups.Splits(conn),
        my_group=house.GroupOf(g.participant.id) if g.participant else None,
        min_members=groups.MIN_MEMBERS,
    )


@app.route("/groups/<name>/split", methods=["POST"])
def ProposeSplit(name):
    guard = RequireLogin()
    if guard:
        return guard
    now = Now()
    why_not = groups.CanProposeSplit(house, conn, name, g.participant.id, now)
    if why_not:
        flash(why_not)
        return redirect(url_for("GroupsPage"))
    try:
        with LOCK:
            prev_len = len(house.event_log)
            topic = house.CreateTopic(
                g.participant.id, Subsection.RULES, None, now,
                description=request.form.get("description", "").strip() or None, split_group=name,
            )
            persistence.SaveTopic(conn, topic)
            FlushNewEvents(prev_len)
            groups.StartDeciding(house, conn, topic, now, _SpotOf)
    except MeetinghouseError as exc:
        flash(str(exc))
        return redirect(url_for("GroupsPage"))
    return redirect(url_for("TopicDetail", topic_id=topic.id))


@app.route("/groups/<name>/rename", methods=["POST"])
def ProposeGroupName(name):
    """A Member proposes a new animal name for their group: a Rules Vote of that group's Members."""
    import animals

    guard = RequireLogin()
    if guard:
        return guard
    now = Now()
    own = _GroupNames().get(name)
    others = [n for n in persistence.UsedGroupNames(conn) if n != own]
    try:
        new = animals.CheckName(request.form.get("animal", ""), others)
        with LOCK:
            prev_len = len(house.event_log)
            topic = house.CreateTopic(
                g.participant.id, Subsection.RULES, None, now,
                description=request.form.get("description", "").strip() or None,
                decision={"kind": "group_name", "group": name, "name": new},
            )
            persistence.SaveTopic(conn, topic)
            FlushNewEvents(prev_len)
    except (ValueError, MeetinghouseError) as exc:
        flash(str(exc))
        return redirect(url_for("GroupsPage"))
    return redirect(url_for("TopicDetail", topic_id=topic.id))


@app.route("/split/<split_id>")
def SplitPage(split_id):
    now = Now()
    split = groups.Split(conn, split_id)
    if split is None:
        abort(404)
    circles = [_CircleLabel(c) for c in split["circles"]]
    choices = []
    for n, choice in enumerate(groups.Choices(conn, split_id), start=1):
        sides = groups.HalfSummary(split["circles"], choice["first_half"])
        for side in sides:
            side["towns"] = sorted({t for i in side["circles"] for t in circles[i]["towns"]})
        choices.append(dict(choice, number=n, sides=sides, by=participant_name_or_software(choice["author_id"])))
    me = g.participant.id if g.participant else None
    is_member = me is not None and me in groups.ActiveMembers(house, conn, split["group_name"], now)
    ballots = [dict(b, name=house.participants[b["participant_id"]].name if b["participant_id"] in house.participants else "(unknown)")
               for b in groups.Ballots(conn, split_id)]
    my_ballot = next((b for b in ballots if b["participant_id"] == me), None)
    numbers = {c["id"]: c["number"] for c in choices}
    return render_template(
        "split.html", split=split, circles=circles, choices=choices, is_member=is_member, ballots=ballots,
        my_ballot=my_ballot, numbers=numbers, topic=house.topics.get(split["topic_id"]),
        restarts_left=max(0, groups.RESTART_LIMIT - (my_ballot["changes"] if my_ballot else 0)),
        minimum_life=meetinghouse.MINIMUM_LIFE, seasoning=meetinghouse.SEASONING_TIME,
    )


def participant_name_or_software(participant_id):
    if participant_id is None:
        return "the software"
    p = house.participants.get(participant_id)
    return p.name if p else "(unknown)"


def _SplitAction(split_id, action):
    guard = RequireLogin()
    if guard:
        return guard
    try:
        with LOCK:
            message = action()
        if message:
            flash(message)
    except groups.SplitError as exc:
        flash(str(exc))
    return redirect(url_for("SplitPage", split_id=split_id))


@app.route("/split/<split_id>/suggest", methods=["POST"])
def SplitSuggest(split_id):
    def Do():
        left = groups.Suggest(house, conn, split_id, g.participant.id, request.form.getlist("first"), Now())
        return f"Your way is on the list. Your suggestions can keep this open {left} more time{'s' if left != 1 else ''}." if left else "Your way is on the list. It no longer keeps suggestions open."
    return _SplitAction(split_id, Do)


@app.route("/split/<split_id>/ballot", methods=["POST"])
def SplitBallot(split_id):
    def Do():
        rated = []
        for key, value in request.form.items():
            if key.startswith("rank_") and value.strip():
                try:
                    rated.append((int(value), key[5:]))
                except ValueError:
                    raise groups.SplitError("Rate with numbers: 1 for your first choice, 2 for your second, and so on.")
        numbers = [n for n, _ in rated]
        if len(set(numbers)) != len(numbers):
            raise groups.SplitError("Give each way a different number.")
        left = groups.CastBallot(house, conn, split_id, g.participant.id, [cid for _, cid in sorted(rated)], request.form.get("reason", ""), Now())
        return f"Vote recorded. Your Votes can keep this Vote open {left} more time{'s' if left != 1 else ''}." if left else "Vote recorded. It counts, but it no longer keeps this Vote open."
    return _SplitAction(split_id, Do)


@app.route("/topic/<topic_id>/flag-group", methods=["POST"])
def FlagGroup(topic_id):
    guard = RequireLogin()
    if guard:
        return guard
    try:
        with LOCK:
            prev_len = len(house.event_log)
            house.FlagWrongGroup(topic_id, g.participant.id, Now())
            persistence.SaveTopic(conn, house.topics[topic_id])
            FlushNewEvents(prev_len)
        flash("Thank you. The Initiator can move it to another group during its first week.")
    except MeetinghouseError as exc:
        flash(str(exc))
    return redirect(url_for("TopicDetail", topic_id=topic_id))


@app.route("/topic/<topic_id>/move-group", methods=["POST"])
def MoveGroup(topic_id):
    guard = RequireLogin()
    if guard:
        return guard
    try:
        with LOCK:
            prev_len = len(house.event_log)
            house.MoveToGroup(topic_id, g.participant.id, request.form.get("group", ""), Now())
            persistence.SaveTopic(conn, house.topics[topic_id])
            FlushNewEvents(prev_len)
        flash("Moved.")
    except MeetinghouseError as exc:
        flash(str(exc))
    return redirect(url_for("TopicDetail", topic_id=topic_id))


# --- The public log ------------------------------------------------------------

_SETTING_NAMES = {"voter_fraction": "Threshold", "approval_fraction": "Approval"}


def _LogWho(participant_id, now):
    """A Member's name for the log, unless they are away on a Dismissal (their
    entries stay in the log, but their name is hidden while they are away)."""
    if participant_id == meetinghouse.MEETINGHOUSE_ID:
        return "Meetinghouse"
    participant = house.participants.get(participant_id)
    if participant is None:
        return "(unknown)"
    if participant.IsDismissed(now):
        return "a Member who is away"
    return participant.name


def _DescribeLogEntry(entry, now):
    """One log entry in plain words, and the Conversation it is about (if any)."""
    d = entry["data"]
    kind = entry["kind"]
    topic = house.topics.get(d.get("topic_id")) if d.get("topic_id") else None
    title = f"“{topic.title}”" if topic else "a Conversation"
    who = _LogWho(d.get("participant_id") or d.get("author_id"), now) if (d.get("participant_id") or d.get("author_id")) else ""
    if kind == "topic_created":
        text = f"{who} started {title}"
    elif kind == "question_attached":
        text = f"{who} attached a Question to {title}"
    elif kind == "vote_cast":
        text = f"{who} Voted {d.get('choice')} in {title}"
    elif kind == "vote_revoked":
        text = f"{who} withdrew their Vote in {title}"
    elif kind == "post_added":
        text = f"{who} commented in {title}"
    elif kind == "topic_closed":
        text = f"{title} closed: {d.get('result')}"
    elif kind == "ranked_tie_rerun":
        text = f"{title} was tied, so its Vote is open again among the tied choices: {', '.join(d.get('choices') or [])}"
    elif kind == "rule_changed":
        setting = _SETTING_NAMES.get(d.get("setting"), d.get("setting"))
        old, new = d.get("old"), d.get("new")
        text = f"The {d.get('target_subsection')} {setting} changed from {_Pct(old)} to {_Pct(new)}"
    elif kind == "rule_change_rejected":
        text = f"A passed Rules change could not be made: {d.get('reason')}"
    elif kind == "software_change_approved":
        text = f"Software version {d.get('ref')} was approved"
    elif kind == "id_company_added":
        text = f"The Rules Committee added {d.get('company')} to the approved ID-check companies"
    elif kind == "id_company_removed":
        text = f"The Rules Committee removed {d.get('company')} from the approved ID-check companies"
    elif kind == "group_named":
        if d.get("by") == "vote":
            text = f"Group {d.get('group')}'s Members Voted to call it the {d.get('name')}"
        else:
            text = f"The new Group {d.get('group')} was named the {d.get('name')}, after an animal from where its Members live"
    elif kind == "fiscal_host_changed":
        text = f"The Rules Committee chose {d.get('name')} as the Fiscal Host"
    elif kind == "participant_dismissed":
        text = f"{who} was dismissed by the Jury for {d.get('duration_days')} days"
    elif kind == "member_returned":
        text = f"{who} came back at the end of their Dismissal"
    elif kind == "face_match_retake":
        text = f"{who}'s photo closely matched a Member's; they were asked for a new selfie"
    elif kind == "join_refused_same_person":
        text = f"{who} was not let in: the Jury decided they are already a Member"
    elif kind == "steward_vote_opened":
        text = "A Steward Vote opened: volunteers wanted" if d.get("seats", 1) == 1 else f"A Steward Vote opened for {d.get('seats')} Stewards: volunteers wanted"
    elif kind == "steward_volunteered":
        text = f"{who} volunteered to be a Steward"
    elif kind == "steward_withdrew":
        text = f"{who} withdrew from the Steward Vote"
    elif kind == "steward_volunteers_wanted":
        text = "Nobody has volunteered for the Steward Vote yet; asking again"
    elif kind == "steward_vote_started":
        text = "The Steward Vote began" + (" (rate the choices)" if d.get("vote_kind") == "rating" else " (Yes or No on each volunteer)")
    elif kind == "steward_ballot":
        text = f"{who} Voted in the Steward Vote"
    elif kind == "steward_comment":
        text = f"{who} commented in the Steward Vote"
    elif kind == "steward_chosen":
        text = f"{who} was chosen as a Steward, for {d.get('days')} days"
    elif kind == "steward_vote_closed":
        text = "The Steward Vote closed"
    elif kind == "split_map_frozen":
        text = f"Group {d.get('group')} is deciding whether to split; the map is frozen"
    elif kind == "split_suggestions_open":
        text = f"Group {d.get('group')} decided to split; ways to split are open for suggestions"
    elif kind == "split_suggested":
        text = f"{who} suggested a way to split"
    elif kind == "split_vote_started":
        text = f"Group {d.get('group')} began Voting on how to split ({d.get('ways')} ways)"
    elif kind == "split_ballot":
        text = f"{who} Voted on how to split"
    elif kind == "group_split":
        sizes = d.get("sizes") or {}
        text = f"Group {d.get('group')} split: " + ", ".join(f"Group {k} ({v} Members)" for k, v in sizes.items())
    elif kind.startswith("treasury_"):
        amount = f"{(d.get('amount_cents') or 0) / 100:,.2f} {d.get('currency', '')}"
        what = {"treasury_donation": "a donation of", "treasury_bill": "a bill for", "treasury_payment": "a payment of",
                "treasury_correction": "a correction of"}.get(kind, "an entry of")
        text = f"{who} recorded {what} {amount} in the treasury: {d.get('description')}"
    elif kind == "site_launched":
        text = "Meetinghouse launched: the last administrator powers were removed for good"
    elif kind == "member_moved":
        text = f"{who} moved, proved their new address, and is now in Group {d.get('to_group')}"
    elif kind == "steward_list_message":
        how = " by email" if d.get("via") == "email" else ""
        text = f"{who} wrote to the Stewards' list{how}: {d.get('text')}"
    elif kind == "steward_left_list":
        text = f"{who} left the Stewards' list, handing over to the new Steward"
    elif kind == "split_vote_tied":
        text = f"The Vote on how to split Group {d.get('group')} was tied, so a second Vote is open among the {d.get('ways')} tied ways"
    elif kind == "split_not_possible":
        text = f"Group {d.get('group')} couldn't split: there was no valid way"
    elif kind == "group_flagged":
        text = f"{who} flagged {title} as being in the wrong group"
    elif kind == "topic_moved":
        text = f"{title} moved from Group {d.get('from_group')} to Group {d.get('to_group')}"
    elif kind == "software_installed":
        text = f"The server installed the approved software version {d.get('ref', '')[:12]}"
    elif kind == "software_install_failed":
        text = f"The approved software version {d.get('ref', '')[:12]} was not installed. {d.get('reason', '')}"
    elif kind == "member_left":
        text = f"{who} left Meetinghouse"
    elif kind == "member_joined":
        text = f"{who} joined"
    elif kind == "member_renewed":
        text = f"{who} did their yearly check"
    elif kind == "member_paused":
        text = f"{who} was paused: their yearly check lapsed"
    elif kind == "login_recovered":
        text = f"{who} recovered their login by email"
    elif kind == "code_version":
        text = f"The site started running code version {d.get('version')}"
    else:
        text = kind.replace("_", " ")
    return text, topic


def _LogLink(entry):
    """Where a log entry's row links to: its Conversation or Steward Vote."""
    d = entry["data"]
    if d.get("election_id"):
        return url_for("StewardVote", election_id=d["election_id"])
    if d.get("split_id"):
        return url_for("SplitPage", split_id=d["split_id"])
    if d.get("topic_id") and d["topic_id"] in house.topics:
        return url_for("TopicDetail", topic_id=d["topic_id"])
    return None


def _Pct(value):
    try:
        return f"{float(value) * 100:g}%"
    except (TypeError, ValueError):
        return str(value)


def _TodaysFingerprint(now):
    """The log's fingerprint as of midnight UTC this morning."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return dict(persistence.Fingerprint(conn, midnight), date=midnight.date())


@app.route("/log")
def PublicLog():
    """Everything the software has done, newest first. Public."""
    now = Now()
    before = request.args.get("before", type=int)
    entries = persistence.ReadLog(conn, before=before, limit=100)
    rows = []
    for entry in entries:
        text, topic = _DescribeLogEntry(entry, now)
        rows.append({"entry": entry, "text": text, "link": _LogLink(entry), "at": dt.datetime.fromisoformat(entry["at"])})
    checked, broken_at = persistence.CheckLog(conn)
    return render_template(
        "log.html",
        rows=rows,
        older=entries[-1]["seq"] if len(entries) == 100 else None,
        fingerprint=_TodaysFingerprint(now),
        checked=checked,
        broken_at=broken_at,
        version=tick_runner.CodeVersion(),
    )


@app.route("/log/download")
def PublicLogDownload():
    """The whole log as stored, so anyone can recompute every fingerprint."""
    body = "\n".join(
        json.dumps({k: e[k] for k in ("seq", "kind", "at", "data_json", "prev_hash", "hash")}, ensure_ascii=False)
        for e in persistence.AllLogEntries(conn)
    )
    return app.response_class(
        body + "\n",
        mimetype="application/x-ndjson",
        headers={"Content-Disposition": "attachment; filename=meetinghouse-log.jsonl"},
    )


def _LogLines():
    return [
        json.dumps({k: e[k] for k in ("seq", "kind", "at", "data_json", "prev_hash", "hash")}, ensure_ascii=False)
        for e in persistence.AllLogEntries(conn)
    ]


def _DownloadExtras(now):
    """More public tables for the everything download."""
    def Name(pid):
        return downloads._Name(house, pid, now)

    extras = {
        "stewards.csv": (
            ["member", "from", "to"],
            [[Name(s["participant_id"]), s["starts_at"].isoformat(), s["ends_at"].isoformat()] for s in stewards.Stewards(conn)],
        ),
        "stewards_list.csv": (
            ["member", "message", "at"],
            [[Name(m["participant_id"]), m["text"], m["at"].isoformat()] for m in stewards.ListMessages(conn)],
        ),
    }
    extras.update(_TreasuryDownload())
    return extras


def _TreasuryDownload():
    now = Now()
    return {
        "treasury.csv": (
            ["kind", "amount", "currency", "description", "due_date", "pays_bill", "recorded_by", "at"],
            [[e["kind"], f"{e['amount_cents'] / 100:.2f}", treasury.Currency(), e["description"],
              e["due_date"].isoformat() if e["due_date"] else "", e["bill_id"] or "",
              downloads._Name(house, e["recorded_by"], now), e["at"].isoformat()] for e in treasury.Entries(conn)],
        )
    }


def _IsSteward(participant_id, now):
    return any(s["participant_id"] == participant_id for s in stewards.CurrentStewards(conn, now))


@app.route("/treasury", methods=["GET", "POST"])
def Treasury():
    """The treasury's public record. Stewards write it down; everyone can read it."""
    now = Now()
    me = g.participant.id if g.participant else None
    if request.method == "POST":
        guard = RequireLogin()
        if guard:
            return guard
        if not _IsSteward(me, now):
            flash("Only a serving Steward can write in the treasury record.")
            return redirect(url_for("Treasury"))
        kind = request.form.get("kind", "")
        try:
            due = request.form.get("due_date", "").strip()
            due_date = dt.date.fromisoformat(due) if due else None
        except ValueError:
            flash("Give the due date as a date.")
            return redirect(url_for("Treasury"))
        try:
            amount = treasury.ParseAmount(request.form.get("amount"), allow_negative=kind == treasury.CORRECTION)
            with LOCK:
                treasury.Record(
                    conn, kind, amount, request.form.get("description", ""), me, now,
                    due_date=due_date, bill_id=request.form.get("bill_id") or None,
                )
            flash("Written in the treasury record and the public log.")
        except treasury.TreasuryError as exc:
            flash(str(exc))
        return redirect(url_for("Treasury"))
    summary = treasury.Summary(conn, now.date())
    return render_template(
        "treasury.html", summary=summary, money=treasury.Money, currency=treasury.Currency(),
        is_steward=bool(me and _IsSteward(me, now)), fiscal_host=persistence.FiscalHost(conn),
        recorder=lambda pid: downloads._Name(house, pid, now),
        bills={e["id"]: e for e in summary["entries"] if e["kind"] == treasury.BILL},
    )


@app.route("/download")
def DownloadPage():
    """What anyone can download, and how."""
    topics = sorted((t for t in house.topics.values() if t.HasPoll()), key=lambda t: t.created_at, reverse=True)
    return render_template("download.html", topics=topics, today=Now().date())


@app.route("/download/votes.csv")
def DownloadVotes():
    """Every Vote as it stood at a moment (default: now), for one Conversation or all."""
    now = Now()
    at = now
    raw = request.args.get("at", "").strip()
    if raw:
        try:
            at = dt.datetime.fromisoformat(raw)
        except ValueError:
            abort(400)
        if at.tzinfo is None and now.tzinfo is not None:
            at = at.replace(tzinfo=now.tzinfo)
        if len(raw) == 10:  # a date alone means the end of that day
            at = at + dt.timedelta(days=1) - dt.timedelta(microseconds=1)
    topic_id = request.args.get("topic") or None
    if topic_id and topic_id not in house.topics:
        abort(404)
    body = downloads.VotesAt(house, min(at, now), now, topic_id)
    name = f"meetinghouse-votes-{min(at, now).date().isoformat()}.csv"
    return app.response_class(body, mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={name}"})


@app.route("/download/everything.zip")
def DownloadEverything():
    now = Now()
    members = [{"id": r["participant_id"], "town": r["town"] or ""} for r in conn.execute("SELECT participant_id, town FROM member_info")]
    data = downloads.Everything(house, now, members, _LogLines(), _DownloadExtras(now))
    name = f"meetinghouse-{now.date().isoformat()}.zip"
    return app.response_class(data, mimetype="application/zip", headers={"Content-Disposition": f"attachment; filename={name}"})


@app.route("/summary")
def Summary():
    guard = RequireLogin()
    if guard:
        return guard
    summary = house.DailySummary(g.participant.id, Now())
    return render_template(
        "summary.html", summary=summary, fingerprint=_TodaysFingerprint(Now()), open_steward_votes=stewards.OpenElections(conn),
        steward_messages=[dict(m, person=_PersonCard(m["participant_id"])) for m in stewards.ListMessages(conn, since=Now() - dt.timedelta(days=1))],
    )


@app.route("/admin/login", methods=["GET", "POST"])
def AdminLogin():
    if persistence.Launched(conn):
        abort(404)  # launched: no administrator powers at all (see launch.py)
    if request.method == "POST":
        locked = security.LockedUntil(conn, "admin", Now())
        if locked:
            flash(_LockedMessage(locked))
            return render_template("admin_login.html")
        if secrets.compare_digest(request.form.get("password", "").encode(), ADMIN_PASSWORD.encode()):
            security.ClearFailures(conn, "admin")
            session["is_admin"] = True
            return redirect(url_for("Admin"))
        locked = security.RecordFailure(conn, "admin", Now())
        flash(_LockedMessage(locked) if locked else "Incorrect admin password.")
    return render_template("admin_login.html")


@app.route("/admin", methods=["GET"])
def Admin():
    guard = RequireAdmin()
    if guard:
        return guard
    now = Now()
    participants = sorted(house.participants.values(), key=lambda p: p.name)
    status = {}
    for p in participants:
        if p.HasLeft():
            status[p.id] = "left"
        elif not security.IsActivated(conn, p.id):
            latest = security.LatestIdSession(conn, p.id, idcheck.JOIN)
            status[p.id] = "joining" + (f" (ID check {latest['status']})" if latest else "")
        elif not p.IsParticipant(now):
            status[p.id] = "paused"
        else:
            status[p.id] = "member"
    return render_template(
        "admin.html",
        participants=participants,
        now=now,
        rules=house.current_rules,
        status=status,
        passkeys={p.id: len(security.ListPasskeys(conn, p.id)) for p in participants},
    )


@app.route("/admin/tick", methods=["POST"])
def AdminTick():
    guard = RequireAdmin()
    if guard:
        return guard
    closed = RunTick()
    flash(f"Ran Tick(): closed {len(closed)} Conversation(s).")
    return redirect(url_for("Admin"))


@app.route("/admin/logout")
def AdminLogout():
    session.pop("is_admin", None)
    return redirect(url_for("AdminLogin"))



# --- Error reports (errors.py) --------------------------------------------------

from flask import got_request_exception  # noqa: E402


def _ReportPageError(sender, exception, **extra):
    g.error_report = errors.Record("page", exc=exception, method=request.method, path=request.path)


got_request_exception.connect(_ReportPageError, app)


def _ShareableReport(report):
    """An error report fit to show on a public page: email addresses blanked and
    the server's own folders shortened to "~". The log and email keep it whole."""
    import re as _re

    text = _re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "(an email address)", report)
    home = os.path.expanduser("~")
    if home and home != "/":
        text = text.replace(home, "~")
    return text


def _ErrorPage(report):
    """The page a visitor sees when something fails: what went wrong in a line, a
    reference to quote, and the whole report, with email addresses and the
    server's folders taken out (the log and email keep it whole)."""
    import html as _html

    words = "Something went wrong on our side. It has been reported, so it can be fixed. Please try again in a minute."
    detail = ""
    if report:
        detail = (
            f'<p class="error-summary">What went wrong: <code>{_html.escape(_ShareableReport(report["summary"]))}</code><br>'
            f'Reference: <code>{_html.escape(report["ref"])}</code></p>'
        )
        detail += f'<pre class="error-report">{_html.escape(_ShareableReport(report["report"]))}</pre>'
    return (
        "<!doctype html><meta charset=\"utf-8\"><title>Something went wrong</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:52rem;margin:3rem auto;padding:0 1rem;line-height:1.5}"
        "pre{white-space:pre-wrap;background:#f6f3ee;padding:1rem;border-radius:6px;font-size:.85rem}</style>"
        f"<h1>Something went wrong</h1><p>{words}</p>{detail}"
        f'<p><a href="/">Go to Meetinghouse</a></p>'
    )


@app.errorhandler(500)
def ServerError(error):
    return _ErrorPage(g.get("error_report")), 500


class _CatchEverything:
    """Anything that escapes Flask's own handling still gets reported, and the
    visitor sees a plain page instead of the web server's bare error."""

    def __init__(self, wrapped):
        self.wrapped = wrapped

    def __call__(self, environ, start_response):
        try:
            return self.wrapped(environ, start_response)
        except Exception as exc:  # noqa: BLE001
            report = errors.Record("web server", exc=exc, method=environ.get("REQUEST_METHOD", ""), path=environ.get("PATH_INFO", ""))
            start_response("500 Internal Server Error", [("Content-Type", "text/html; charset=utf-8")])
            return [_ErrorPage(report).encode("utf-8")]


app.wsgi_app = _CatchEverything(app.wsgi_app)

if __name__ == "__main__":
    if ADMIN_PASSWORD == "admin":
        app.logger.warning(
            "MEETINGHOUSE_ADMIN_PASSWORD not set; using the insecure default 'admin'. "
            "Set it before exposing this app beyond localhost."
        )
    if os.environ.get("WERKZEUG_RUN_MAIN") != "true" or not app.debug:
        StartScheduler()
    app.run(debug=os.environ.get("MEETINGHOUSE_DEBUG") == "1", host=os.environ.get("MEETINGHOUSE_HOST", "127.0.0.1"), port=int(os.environ.get("MEETINGHOUSE_PORT", "5000")))
