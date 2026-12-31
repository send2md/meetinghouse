"""Tests for logging in and joining: user names, the join form, the front page.

Each test gets a fresh copy of the app on its own database (see conftest.py).
"""

from __future__ import annotations

import importlib

from testkit import PASSWORD, LegacyMember, PasswordLogin, Pid, Register


def test_unknown_username_goes_straight_to_joining(client):
    test_client, _ = client
    resp = test_client.post("/login", data={"username": "janedoe"}, follow_redirects=True)
    assert b"Join Meetinghouse as janedoe" in resp.data


def test_join_form_asks_for_name_email_town_zip_and_agreement(client):
    test_client, app_module = client
    test_client.post("/login", data={"username": "janedoe"})
    form = test_client.get("/register").data
    for field in (b'name="name"', b'name="email"', b'name="town"', b'name="zip"', b'name="country"', b'name="agree"'):
        assert field in form
    assert b'name="password"' not in form  # passkeys only, never a password
    for word in (b"thumbprint", b"maiden"):
        assert word not in form.lower()

    resp = test_client.post("/register", data={"name": "", "email": "nope", "town": "", "zip": ""}, follow_redirects=True)
    text = resp.data.decode()
    assert "Your whole real name is required." in text
    assert "A working email address is required" in text
    assert "Your town is required." in text
    assert "Your postal code is required." in text
    assert "Your country is required." in text
    assert "tick the box" in text
    assert not app_module.house.participants


def test_joining_step_one_creates_the_account_and_goes_to_finish_joining(client):
    test_client, app_module = client
    resp = Register(test_client, "janedoe")
    assert b"Finish joining" in resp.data
    pid = Pid(app_module)
    member = app_module.security.GetMember(app_module.conn, pid)
    assert (member["email"], member["town"], member["zip"], member["country"]) == (
        "janedoe@example.com", "Ithaca", "14850", "United States")
    creds = app_module.persistence.GetCredentialsByUsername(app_module.conn, "janedoe")
    assert creds["password_hash"] == app_module.security.NO_PASSWORD


def test_legacy_password_login_is_two_separate_steps(client):
    test_client, app_module = client
    LegacyMember(app_module, "olduser")
    username_page = test_client.get("/login")
    assert b"Meetinghouse User Name" in username_page.data
    assert b'name="password"' not in username_page.data
    step1 = test_client.post("/login", data={"username": "olduser"})
    assert step1.status_code == 302 and step1.headers["Location"].endswith("/login/password")
    assert b'name="password"' in test_client.get("/login/password").data
    assert b"Welcome, Old User" in PasswordLogin(test_client, "olduser", PASSWORD).data


def test_wrong_password_offers_retry_or_new_login(client):
    test_client, app_module = client
    LegacyMember(app_module, "olduser")
    resp = PasswordLogin(test_client, "olduser", "nope")
    assert b"that password didn" in resp.data.lower()
    assert b"I made a mistake, try again" in resp.data
    assert b"This is a new login" in resp.data
    retry = test_client.post("/login/password", data={"password": PASSWORD}, follow_redirects=True)
    assert b"Welcome, Old User" in retry.data


def test_claiming_a_taken_username_offers_a_free_alternative(client):
    test_client, _ = client
    Register(test_client, "janedoe")
    test_client.get("/logout")
    resp = test_client.post("/login/claim", data={"username": "janedoe"}, follow_redirects=True)
    assert b"&#34;janedoe&#34; is taken" in resp.data or b'"janedoe" is taken' in resp.data
    assert b"janedoe2" in resp.data
    start = test_client.post("/register/start", data={"username": "janedoe2"}, follow_redirects=True)
    assert b"Join Meetinghouse as janedoe2" in start.data


def test_register_start_loops_back_if_the_alternative_is_also_taken(client):
    test_client, _ = client
    Register(test_client, "janedoe")
    test_client.get("/logout")
    Register(test_client, "janedoe2", name="Jane Two")
    test_client.get("/logout")
    resp = test_client.post("/register/start", data={"username": "janedoe2"}, follow_redirects=True)
    assert b"janedoe3" in resp.data


def test_admin_registration_and_activation_routes_are_gone(client):
    test_client, app_module = client
    Register(test_client, "janedoe")
    pid = Pid(app_module)
    test_client.get("/logout")
    test_client.post("/admin/login", data={"password": "test-admin-password"})
    assert test_client.post("/admin/register", data={"name": "Someone"}).status_code == 404
    assert test_client.post(f"/admin/participant/{pid}/letter").status_code == 404
    assert test_client.post(f"/admin/participant/{pid}/activate").status_code == 404


def test_front_page_is_a_plain_login_for_a_logged_out_visitor(client):
    test_client, _ = client
    resp = test_client.get("/")
    assert resp.status_code == 200
    assert b'<form method="post" action="/login">' in resp.data
    assert b"Please log in first" not in resp.data


def test_front_page_is_the_dashboard_once_logged_in(client):
    test_client, _ = client
    Register(test_client, "janedoe")
    resp = test_client.get("/")
    assert b"haven't finished joining" in resp.data
    page = resp.data.decode()
    for name in ("forum", "rules", "jury"):  # one link to each Committee's own page
        assert f'href="/subsection/{name}"' in page
    assert "Open Conversations" not in page


def test_previously_collected_thumbprints_and_maiden_names_are_erased(client):
    """Data collected under the old form is deleted the next time the app starts."""
    test_client, app_module = client
    pid = LegacyMember(app_module)
    folder = app_module.os.path.join(app_module.UPLOAD_DIR, pid)
    app_module.os.makedirs(folder, exist_ok=True)
    old_thumb = app_module.os.path.join(folder, "thumbprint.jpg")
    with open(old_thumb, "wb") as f:
        f.write(b"old thumbprint")
    app_module.persistence.SaveParticipantProfile(app_module.conn, pid, "123 Main St", 30, "", app_module.Now())
    app_module.conn.execute(
        "UPDATE participant_profiles SET mothers_maiden_name = 'Smith', thumbprint_path = ? WHERE participant_id = ?",
        (old_thumb, pid),
    )
    app_module.conn.commit()

    importlib.reload(app_module)
    row = app_module.persistence.GetParticipantProfile(app_module.conn, pid)
    assert row["mothers_maiden_name"] == "" and row["thumbprint_path"] == ""
    assert not app_module.os.path.exists(old_thumb)
    assert row["address"] == "123 Main St"


def test_sandbox_step_in_only_works_in_the_sandbox(client, monkeypatch):
    test_client, app_module = client
    LegacyMember(app_module, "olduser", "Old User")
    assert test_client.post("/sandbox/as/olduser").status_code == 404
    assert b"Try it as a pretend Member" not in test_client.get("/login").data

    monkeypatch.setenv("MEETINGHOUSE_SANDBOX", "1")
    page = test_client.get("/login").data
    assert b"Try it as a pretend Member" in page and b"Old User" in page
    resp = test_client.post("/sandbox/as/olduser", follow_redirects=True)
    assert b"You are now Old User, a pretend Member" in resp.data
    assert b"practice Meetinghouse" in resp.data
    assert test_client.post("/sandbox/as/nobody").status_code == 404


def test_sandbox_seed_fills_an_empty_database_only(tmp_path):
    import sandbox

    people = sandbox.Seed(str(tmp_path / "s.db"), str(tmp_path / "u"))
    assert len(people) == 8
    import persistence

    house = persistence.LoadHouse(persistence.Connect(str(tmp_path / "s.db")))
    titles = {t.title for t in house.topics.values()}
    assert "Changing the clocks twice a year" in titles and "Vaccines" in titles
    assert any(t.closed for t in house.topics.values())
    assert any(not t.HasPoll() for t in house.topics.values())
    try:
        sandbox.Seed(str(tmp_path / "s.db"), str(tmp_path / "u"))
        assert False, "should refuse a database that already has Members"
    except SystemExit:
        pass


def test_stored_seasoning_time_follows_the_fixed_value(tmp_path):
    import datetime as dt

    import persistence
    from meetinghouse import RuleConfig, Subsection

    conn = persistence.Connect(str(tmp_path / "old.db"))
    old = RuleConfig(quiet_time=dt.timedelta(weeks=1), min_life=dt.timedelta(weeks=3), voter_fraction=0.25, approval_fraction=0.63)
    persistence.SaveRules(conn, Subsection.FORUM, old)
    house = persistence.LoadHouse(conn)
    assert house.current_rules[Subsection.FORUM].quiet_time == dt.timedelta(weeks=3)
    reloaded = persistence.LoadHouse(persistence.Connect(str(tmp_path / "old.db")))
    assert reloaded.current_rules[Subsection.FORUM].quiet_time == dt.timedelta(weeks=3)


def test_founding_rules_follow_the_code_until_a_rules_vote_changes_one(tmp_path):
    import dataclasses
    import datetime as dt

    import persistence
    from meetinghouse import DefaultRules, PollResult, RuleChange, Subsection, Topic

    conn = persistence.Connect(str(tmp_path / "old.db"))
    jury = DefaultRules()[Subsection.JURY]
    persistence.SaveRules(conn, Subsection.JURY, dataclasses.replace(jury, voter_fraction=0.5))  # set before launch
    house = persistence.LoadHouse(conn)
    assert house.current_rules[Subsection.JURY].voter_fraction == 0.2  # the founding Rules in the code

    # Once a Rules Vote has passed, the stored settings are the Meeting's own.
    now = dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
    passed = Topic(
        id="t1", author_id="someone", subsection=Subsection.RULES, title="Jury Threshold", description=None,
        poll_question="Adopt this change?", created_at=now, rules=DefaultRules()[Subsection.RULES],
        proposed_change=RuleChange(Subsection.JURY, "voter_fraction", 0.21), closed=True, closed_at=now,
        result=PollResult.PASSED,
    )
    persistence.SaveTopic(conn, passed)
    persistence.SaveRules(conn, Subsection.JURY, dataclasses.replace(jury, voter_fraction=0.21))
    house = persistence.LoadHouse(conn)
    assert house.current_rules[Subsection.JURY].voter_fraction == 0.21


def test_front_page_links_to_the_note_about_the_cover_art(client):
    test_client, _ = client
    front = test_client.get("/").data.decode()
    assert 'href="/about-the-art"' in front and "Margaret H. Favour" in front
    page = test_client.get("/about-the-art").data.decode()
    assert "About Meetinghouse and the cover art" in page and "The School of" in page
    assert "eVote" not in page


def test_front_page_links_to_the_founders_note(client):
    test_client, _ = client
    front = test_client.get("/").data.decode()
    assert 'href="/from-the-founder"' in front
    page = test_client.get("/from-the-founder").data.decode()
    assert "From the Founder" in page and "Marilyn Davis, Ph.D." in page
    assert "Quaker Meeting for Business" in page


def test_design_page_is_public_and_linked_from_the_front_page(client):
    test_client, _ = client
    front = test_client.get("/").data.decode()
    assert 'href="/design"' in front
    page = test_client.get("/design")
    assert page.status_code == 200
    text = page.data.decode()
    assert "Meetinghouse Design" in text and "<h2>Stewards</h2>" in text
    assert "keeps Rude Members" in text and "offender" not in text.lower()
    assert "Yes-Abstain-No: Vote at once, then two checks" in text


def test_there_is_no_how_to_use_page(client):
    test_client, _ = client
    assert "How to use Meetinghouse" not in test_client.get("/").data.decode()
    assert test_client.get("/tutorial").status_code == 404


def test_always_the_welcome_page_never_a_plain_log_in(client):
    test_client, _ = client
    for url in ("/", "/", "/login"):
        page = test_client.get(url).data.decode()
        assert "Just look around</a>" in page and "How Meetinghouse works" in page
    page = test_client.post("/login", data={"username": ""}).data.decode()
    assert "Just look around</a>" in page


def test_anyone_can_download_the_votes_and_everything(client):
    import datetime as dt
    import io
    import zipfile

    from meetinghouse import Subsection, VoteChoice
    from testkit import Join

    test_client, app_module = client
    jane, _ = Join(test_client, app_module, "janedoe", "Jane Doe")
    house = app_module.house
    now = app_module.Now()
    topic = house.CreateTopic(jane, Subsection.FORUM, "New chairs", now, poll_question="Buy new chairs?")
    house.CastVote(topic.id, jane, VoteChoice.YES, "The old ones creak.", now)
    test_client.get("/logout")
    votes = test_client.get(f"/download/votes.csv?topic={topic.id}").data.decode()
    assert "Jane Doe" in votes and "Yes" in votes and "The old ones creak." in votes
    earlier = test_client.get(f"/download/votes.csv?at={(now - dt.timedelta(days=1)).date()}").data.decode()
    assert "Jane Doe" not in earlier  # nobody had Voted yet then
    z = zipfile.ZipFile(io.BytesIO(test_client.get("/download/everything.zip").data))
    assert {"members.csv", "votes_now.csv", "public_log.jsonl", "README.txt"} <= set(z.namelist())
    everything = "".join(z.read(n).decode() for n in z.namelist())
    assert "Jane Doe" in everything and "@" not in z.read("members.csv").decode()  # no email addresses
    assert b"Download" in test_client.get("/download").data


def test_sandbox_controls_rebuild_a_bigger_pretend_meeting(client, monkeypatch, tmp_path):
    test_client, app_module = client
    assert test_client.get("/sandbox/controls").status_code == 404  # never on the real site
    assert test_client.post("/sandbox/controls", data={"members": 50}).status_code == 404

    monkeypatch.setenv("MEETINGHOUSE_SANDBOX", "1")
    monkeypatch.setenv("MEETINGHOUSE_SANDBOX_SETTINGS", str(tmp_path / "sandbox_settings.json"))
    monkeypatch.setenv("MEETINGHOUSE_SANDBOX_RESTART", str(tmp_path / "no-such-file"))
    LegacyMember(app_module, "olduser", "Old User")
    assert b"Sandbox controls" in test_client.get("/login").data
    page = test_client.get("/sandbox/controls")
    assert page.status_code == 200 and b"Rebuild the pretend Meeting" in page.data

    import os

    import sandbox

    restart = tmp_path / "index.fcgi"
    restart.write_text("")
    os.utime(restart, (1, 1))
    monkeypatch.setenv("MEETINGHOUSE_SANDBOX_RESTART", str(restart))
    monkeypatch.setitem(app_module._sandbox_rebuild_runner, "run", sandbox.Rebuild)
    resp = test_client.post(
        "/sandbox/controls", data={"members": "300", "groups": "8", "conversations": "2", "taking_part": "50"}
    )
    # Like another copy of the site, started before the rebuild, showing its first page after it:
    # it must still notice the new database.
    monkeypatch.setitem(app_module._db_identity, "id", None)
    resp = test_client.get(resp.headers["Location"])
    assert b"Rebuilding the pretend Meeting" in resp.data
    assert os.stat(restart).st_mtime == 1  # no restart: running copies read the new database themselves
    assert b"300 pretend Members" in resp.data  # this copy noticed the new database and read it
    for path in ("/groups", "/stewards", "/treasury", "/map", "/subsection/forum", "/subsection/rules"):
        assert test_client.get(path).status_code == 200, path  # every table is there in the new database
    house = app_module.house
    photo = test_client.get(f"/photo/{sorted(house.participants)[-1]}")
    assert photo.status_code == 200  # photos moved to where the sandbox keeps uploads
    assert len(house.participants) == 300 and "Old User" not in {p.name for p in house.participants.values()}
    made = {house.GroupOf(pid) for pid in house.participants}
    assert 2 <= len(made) <= 8 and all(g.startswith("A") for g in made)
    assert any(t.title.startswith("A ") and t.group in made for t in house.topics.values())
    import json

    assert json.load(open(tmp_path / "sandbox_settings.json"))["members"] == 300  # the nightly reset keeps it
    front = test_client.get("/login").data.decode()
    assert front.count('action="/sandbox/as/') <= 48 + 8  # not a button for every pretend Member

    # While a rebuild is under way, another can't start.
    monkeypatch.setitem(app_module._sandbox_rebuild_runner, "run", lambda db, uploads: None)
    test_client.post("/sandbox/controls", data={"members": "8"})
    page = test_client.get("/sandbox/controls").data.decode()
    assert "Rebuilding now" in page and "disabled" in page
    again = test_client.post("/sandbox/controls", data={"members": "8"}, follow_redirects=True)
    assert b"already being rebuilt" in again.data and len(app_module.house.participants) == 300


def test_sandbox_settings_stay_within_their_limits():
    import sandbox

    assert sandbox.CleanSettings({"members": "999999", "groups": "500", "conversations": "-3", "taking_part": "x"}) == {
        "members": 5000, "groups": 100, "conversations": 0, "taking_part": 40, "continents": 1,
    }
    assert sandbox.CleanSettings({"continents": "9"})["continents"] == 6
    assert sandbox.CleanSettings({"members": 40, "groups": 40})["groups"] == 4  # at most one group per 10 Members
    assert sandbox.CleanSettings(None) == sandbox.DEFAULTS


def test_the_real_site_links_to_the_practice_sandbox(client, monkeypatch):
    test_client, app_module = client
    monkeypatch.delenv("MEETINGHOUSE_SANDBOX", raising=False)
    front = test_client.get("/login").data.decode()
    assert "Practice in the sandbox" in front and "https://sandbox.meetinghouse.ai/" in front
    assert ">Sandbox</a>" in test_client.get("/design").data.decode()  # in the About menu too
    monkeypatch.setenv("MEETINGHOUSE_SANDBOX", "1")
    assert "Practice in the sandbox" not in test_client.get("/login").data.decode()  # not inside the sandbox itself


def test_the_sandbox_is_marked_sandbox_and_the_real_site_is_not(client, monkeypatch):
    test_client, app_module = client
    monkeypatch.delenv("MEETINGHOUSE_SANDBOX", raising=False)
    assert 'class="sandbox-mark"' not in test_client.get("/login").data.decode()
    monkeypatch.setenv("MEETINGHOUSE_SANDBOX", "1")
    assert '<div class="sandbox-mark" aria-hidden="true"><span>sandbox</span></div>' in test_client.get("/login").data.decode()


def test_the_rules_page_shows_conversations_then_treasury_then_stewards(client):
    test_client, _ = client
    page = test_client.get("/subsection/rules").data.decode()
    assert page.index("No Conversations yet") < page.index("<h3>Treasury</h3>") < page.index("<h3>Stewards</h3>")
    assert 'class="committee-tabs"' not in page  # each Committee's page shows only that Committee
def test_sandbox_members_can_live_on_six_continents(tmp_path):
    import collections

    import persistence
    import sandbox
    import security

    sandbox.Seed(str(tmp_path / "s.db"), str(tmp_path / "u"), settings={"members": 608, "groups": 12, "continents": 6})
    conn = persistence.Connect(str(tmp_path / "s.db"))
    house = persistence.LoadHouse(conn)
    countries = collections.Counter(security.GetMember(conn, pid)["country"] for pid in house.participants)
    continent_of = {country: name for name, towns in sandbox.OTHER_CONTINENTS for _, country, *_ in towns}
    continent_of["United States"] = "North America"
    by_continent = collections.Counter()
    for country, count in countries.items():
        by_continent[continent_of[country]] += count
    assert set(by_continent) == set(sandbox.CONTINENT_NAMES)
    assert all(90 <= by_continent[c] <= 110 for c in sandbox.CONTINENT_NAMES if c != "North America")  # shared out evenly
    assert len({house.GroupOf(pid) for pid in house.participants}) == 12


def test_a_page_that_fails_is_reported_by_email_and_in_the_log(client, monkeypatch, tmp_path):
    import mailer

    test_client, app_module = client
    monkeypatch.setenv("MEETINGHOUSE_ERROR_EMAIL", "founder@example.org")
    monkeypatch.setenv("MEETINGHOUSE_ERROR_LOG", str(tmp_path / "errors.log"))
    monkeypatch.setitem(app_module.app.config, "PROPAGATE_EXCEPTIONS", False)

    def Broken():
        raise KeyError("no-such-thing")

    monkeypatch.setitem(app_module.app.view_functions, "Words", Broken)
    del mailer.OUTBOX[:]
    page = test_client.get("/words?code=123456")
    assert page.status_code == 500 and b"It has been reported" in page.data
    shown = page.data.decode()
    assert "What went wrong: <code>KeyError: &#x27;no-such-thing&#x27;</code>" in shown and "Reference:" in shown
    assert "Traceback" in shown and "Broken" in shown  # the full report, on the real site too
    sent = [m for m in mailer.OUTBOX if m["to"] == "founder@example.org"]
    assert len(sent) == 1 and "KeyError" in sent[0]["subject"]
    assert "GET /words" in sent[0]["body"] and "Broken" in sent[0]["body"]
    assert "123456" not in sent[0]["body"]  # never the query string, form or cookies
    logged = (tmp_path / "errors.log").read_text()
    assert "KeyError" in logged and "GET /words" in logged

    test_client.get("/words")  # the same error again within the hour: logged, not emailed again
    assert len([m for m in mailer.OUTBOX if m["to"] == "founder@example.org"]) == 1
    assert (tmp_path / "errors.log").read_text().count("KeyError: 'no-such-thing'") >= 2


def test_errors_that_escape_flask_still_get_a_page_and_a_report(client, monkeypatch, tmp_path):
    test_client, app_module = client
    monkeypatch.setenv("MEETINGHOUSE_ERROR_LOG", str(tmp_path / "errors.log"))

    def Explode(environ, start_response):
        raise RuntimeError("outside Flask")

    monkeypatch.setattr(app_module.app.wsgi_app, "wrapped", Explode)
    page = test_client.get("/look")
    assert page.status_code == 500 and b"It has been reported" in page.data
    assert "RuntimeError: outside Flask" in (tmp_path / "errors.log").read_text()


def test_the_sandbox_tour_links_to_every_step(tmp_path, monkeypatch, client):
    import persistence
    import sandbox

    test_client, app_module = client
    assert test_client.get("/sandbox/tour").status_code == 404  # never on the real site
    monkeypatch.setenv("MEETINGHOUSE_SANDBOX", "1")
    db = str(tmp_path / "tour.db")
    sandbox.Seed(db, str(tmp_path / "u"), settings={"members": 400, "groups": 6, "continents": 2, "conversations": 1})
    conn = persistence.Connect(db)
    monkeypatch.setattr(app_module, "conn", conn)
    app_module._PrepareDatabase(conn)
    monkeypatch.setattr(app_module, "house", persistence.LoadHouse(conn))
    page = test_client.get("/sandbox/tour").data.decode()
    assert "no example yet" not in page and "none open now" not in page, page[page.find("Dividing"):][:3000]
    import re
    links = set(re.findall(r'href="(/(?:topic|split)/[^"]+)"', page))
    assert len(links) >= 15
    for link in links:
        assert test_client.get(link).status_code == 200, link


def test_the_sandbox_shows_its_newest_errors(client, monkeypatch, tmp_path):
    test_client, app_module = client
    monkeypatch.setenv("MEETINGHOUSE_ERROR_LOG", str(tmp_path / "errors.log"))
    assert test_client.get("/sandbox/errors").status_code == 404  # never on the real site
    monkeypatch.setenv("MEETINGHOUSE_SANDBOX", "1")
    assert "No errors recorded." in test_client.get("/sandbox/errors").data.decode()
    monkeypatch.setitem(app_module.app.config, "PROPAGATE_EXCEPTIONS", False)

    def Broken():
        raise ValueError("the steward page broke")

    monkeypatch.setitem(app_module.app.view_functions, "Words", Broken)
    page = test_client.get("/words").data.decode()
    assert "ValueError: the steward page broke" in page and "Traceback" in page  # in the sandbox, the whole report
    text = test_client.get("/sandbox/errors").data.decode()
    assert "ValueError: the steward page broke" in text and "GET /words" in text


def test_error_pages_blank_email_addresses_and_server_folders(client, monkeypatch, tmp_path):
    import os

    test_client, app_module = client
    monkeypatch.setenv("MEETINGHOUSE_ERROR_LOG", str(tmp_path / "errors.log"))
    monkeypatch.setitem(app_module.app.config, "PROPAGATE_EXCEPTIONS", False)
    home = os.path.expanduser("~")

    def Broken():
        raise ValueError(f"no member jane.doe@example.org in {home}/meetinghouse/data")

    monkeypatch.setitem(app_module.app.view_functions, "Words", Broken)
    page = test_client.get("/words").data.decode()
    assert "jane.doe@example.org" not in page and "(an email address)" in page
    assert f"{home}/meetinghouse" not in page and "~/meetinghouse/data" in page
    assert "jane.doe@example.org" in (tmp_path / "errors.log").read_text()  # the log keeps it whole


def test_the_sandbox_id_check_says_it_is_checking_and_passes_everyone(client, monkeypatch):
    test_client, app_module = client
    monkeypatch.setenv("MEETINGHOUSE_SANDBOX", "1")
    monkeypatch.setenv("MEETINGHOUSE_IDCHECK", "practice")
    from testkit import Join

    jane, _ = Join(test_client, app_module, "janedoe", "Jane Doe")
    session_id = app_module.security.StartIdSession(app_module.conn, jane, "join", "practice", app_module.Now())
    page = test_client.get(f"/idcheck/practice/{session_id}").data.decode()
    assert "Checking your ID" in page and "everyone passes" in page
    assert 'value="declined"' not in page  # no choosing to fail in the sandbox


def test_a_newcomer_can_join_the_sandbox_and_come_back_with_just_their_name(client, monkeypatch):
    test_client, app_module = client
    monkeypatch.setenv("MEETINGHOUSE_SANDBOX", "1")
    monkeypatch.setenv("MEETINGHOUSE_IDCHECK", "practice")
    page = test_client.post("/login", data={"username": "friend"}, follow_redirects=True).data.decode()
    assert "make up whatever you like" in page
    page = test_client.post("/register", data={"name": "A Friend", "email": "f@example.org", "town": "Ithaca",
                                               "zip": "14850", "country": "US", "agree": "1"}, follow_redirects=True).data.decode()
    assert "skip this in the sandbox" in page and "Start the ID check" in page  # no passkey needed here
    resp = test_client.post("/join/idcheck", data={"provider": "practice"})
    assert "/idcheck/practice/" in resp.headers["Location"]
    test_client.post(resp.headers["Location"], data={"outcome": "approved"})
    test_client.get("/logout")
    page = test_client.post("/login", data={"username": "friend"}, follow_redirects=True).data.decode()
    assert "Welcome, A Friend." in page and "Finish joining" not in page


def test_on_the_real_site_newcomers_hear_first_that_joining_is_not_open(client, monkeypatch):
    test_client, app_module = client
    monkeypatch.delenv("MEETINGHOUSE_SANDBOX", raising=False)
    monkeypatch.setenv("MEETINGHOUSE_IDCHECK", "")
    page = test_client.post("/login", data={"username": "friend"}, follow_redirects=True).data.decode()
    assert "isn't open for joining yet" in page and "practice sandbox" in page and 'name="email"' not in page


def test_the_sandbox_test_email_goes_only_to_the_error_address_and_says_what_happened(client, monkeypatch):
    import mailer

    test_client, app_module = client
    monkeypatch.setenv("MEETINGHOUSE_SANDBOX", "1")
    monkeypatch.setenv("MEETINGHOUSE_ERROR_EMAIL", "me@example.org")
    monkeypatch.setenv("MEETINGHOUSE_MAIL", "")
    page = test_client.post("/sandbox/test-email", data={"to": "stranger@example.com"}, follow_redirects=True).data.decode()
    assert "Email is turned off" in page
    monkeypatch.setitem(app_module._last_test_email, "at", None)
    monkeypatch.setenv("MEETINGHOUSE_MAIL", "smtp")
    monkeypatch.setenv("MEETINGHOUSE_SMTP_HOST", "mail.example.org")
    sent = []
    monkeypatch.setattr(mailer, "_Deliver", lambda sender, to, subject, body, reply_to=None: sent.append(to))
    page = test_client.post("/sandbox/test-email", data={"to": "stranger@example.com"}, follow_redirects=True).data.decode()
    assert sent == ["me@example.org"] and "Sent to the error-report address" in page and "me@example.org" not in page
    page = test_client.post("/sandbox/test-email", follow_redirects=True).data.decode()
    assert "wait a minute" in page and len(sent) == 1
    monkeypatch.delenv("MEETINGHOUSE_SANDBOX")
    assert test_client.post("/sandbox/test-email").status_code == 404  # not on the real site
