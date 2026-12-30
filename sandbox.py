"""Fill a fresh database with a pretend Meeting, for practice and screenshots.

    python3 sandbox.py /path/to/sandbox.db [/path/to/uploads]

Everyone in it is made up: eight Members in and around Ithaca, New York,
a few Conversations in each Committee with Comments and Votes, one
Conversation still waiting for its Question, and one already decided.

The sandbox controls (/sandbox/controls on the sandbox site) can make it
bigger: more pretend Members spread across towns on up to six continents, split
into groups by the real split rules, and more Conversations in each group.
The last settings chosen are kept in sandbox_settings.json, next to the
database's folder, so the nightly reset rebuilds the same size of Meeting.
Nobody can log in to these accounts with a passkey; the sandbox site
lets visitors step into them instead (see MEETINGHOUSE_SANDBOX in app.py).

Never point this at the live database: it refuses to touch a database
that already has Members in it.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import random
import struct
import sys
import zlib

import persistence
import security
import stewards
from meetinghouse import PollResult, RuleChange, Subsection, UtcNow, VoteChoice

MEMBERS = [
    # user name, name, town, postal code, photo color
    ("ruth", "Ruth Alvarez", "Ithaca", "14850", (196, 120, 92)),
    ("samuel", "Samuel Okafor", "Ithaca", "14850", (92, 130, 170)),
    ("dorothy", "Dorothy Chen", "Trumansburg", "14886", (150, 110, 160)),
    ("thomas", "Thomas Whitfield", "Dryden", "13053", (110, 150, 100)),
    ("grace", "Grace Park", "Ithaca", "14850", (200, 160, 80)),
    ("elijah", "Elijah Moore", "Groton", "13073", (90, 120, 120)),
    ("hannah", "Hannah Lindqvist", "Lansing", "14882", (170, 100, 110)),
    ("marcus", "Marcus Bell", "Newfield", "14867", (120, 110, 90)),
]


def _Photo(color, size=160):
    """A plain colored square PNG standing in for a Member's selfie."""

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    row = b"\x00" + bytes(color) * size
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(row * size))
        + chunk(b"IEND", b"")
    )


def Seed(db_path, upload_dir, now=None, settings=None):
    """Fill the empty database at `db_path`. `settings`: see DEFAULTS and LIMITS."""
    settings = CleanSettings(settings)
    now = now or UtcNow().replace(microsecond=0)
    conn = persistence.Connect(db_path)
    conn.execute("PRAGMA synchronous = OFF")  # pretend data: speed over safety
    security.InitSchema(conn)
    house = persistence.LoadHouse(conn)
    if house.participants:
        raise SystemExit(f"{db_path} already has Members in it; the sandbox only fills an empty database.")

    def Ago(days, hours=0):
        return now - dt.timedelta(days=days, hours=hours)

    people = {}
    joins = []
    for username, name, town, zip_code, color in MEMBERS:
        joined = Ago(120)
        person = house.RegisterParticipant(name)
        person.SignForm(signed_date=Ago(100).date())
        persistence.SaveParticipant(conn, person)
        persistence.SetCredentials(conn, person.id, username, security.NO_PASSWORD)
        security.CreatePendingStatus(conn, person.id)
        security.MarkActivated(conn, person.id, joined)
        folder = os.path.join(upload_dir, person.id)
        os.makedirs(folder, exist_ok=True)
        photo = os.path.join(folder, "photo.png")
        with open(photo, "wb") as f:
            f.write(_Photo(color))
        security.UpdateMember(
            conn, person.id, email=f"{username}@example.com", town=town, zip=zip_code, country="United States", photo_path=photo,
            verified_at=joined, verified_country="United States", verified_ref="sandbox",
        )
        people[username] = person.id
        joins.append({"kind": "member_joined", "at": joined, "participant_id": person.id})

    def Comment(topic, who, text, when):
        house.AddPost(topic.id, people[who], text, when)

    def Vote(topic, who, choice, reason, when):
        house.CastVote(topic.id, people[who], choice, reason, when)

    def Look(topic, who, when):
        house.MarkRead(topic.id, people[who], when)

    yes, no, abstain = VoteChoice.YES, VoteChoice.NO, VoteChoice.ABSTAIN

    # 1. Decided a while ago (passed): plastic bags.
    bags = house.CreateTopic(
        people["grace"], Subsection.FORUM, "Plastic bags at the grocery store", Ago(70),
        description="Plastic bags blow into the creek every spring. Some towns have asked their stores to stop handing them out.",
        poll_question="Shall we ask our grocery stores to stop giving out plastic bags?",
    )
    Comment(bags, "samuel", "Most of us already bring cloth bags. The stores might welcome being asked.", Ago(69))
    Comment(bags, "hannah", "Paper bags tear in the rain, though. Could the stores keep a few for people who forget?", Ago(68))
    Vote(bags, "grace", yes, "The creek cleanup found more bags than anything else.", Ago(68))
    Vote(bags, "samuel", yes, "It's a request, not a law. Easy to try.", Ago(67))
    Vote(bags, "hannah", yes, "Yes, as long as there are spares for people who forget.", Ago(66))
    Vote(bags, "thomas", abstain, "I'm not sure it will change much, but I won't stand in the way.", Ago(66))
    Vote(bags, "ruth", yes, "Small changes add up.", Ago(65))
    Look(bags, "elijah", Ago(65))
    house.Tick(Ago(30))  # closes it; saved and logged with everything else below

    # 2. Open, with a Question attached later by someone else: daylight saving time.
    clocks = house.CreateTopic(
        people["samuel"], Subsection.FORUM, "Changing the clocks twice a year", Ago(12),
        description="We just turned the clocks back again. Does anyone else find the change hard?",
    )
    Comment(clocks, "ruth", "It takes me a week to get used to it, every time.", Ago(11, 20))
    Comment(clocks, "dorothy", "I'd keep one time all year.\n\nThe question is which one: lighter evenings, or lighter mornings?", Ago(11, 2))
    Comment(clocks, "thomas", "Lighter mornings matter for children waiting for the school bus in December.", Ago(10))
    house.AttachQuestion(clocks.id, people["dorothy"], "Do we want to change to no daylight saving time?", Ago(9))
    Vote(clocks, "dorothy", yes, "One time all year, and the mornings stay light for the school bus.", Ago(9))
    Vote(clocks, "samuel", yes, "No more changing the clocks.", Ago(8))
    Vote(clocks, "thomas", yes, "For the children's mornings.", Ago(8))
    Vote(clocks, "ruth", abstain, "I'd rather keep summer evenings, but I won't stand in the way.", Ago(7))
    Vote(clocks, "marcus", no, "Summer evenings are when I'm outdoors. I'd lose an hour of light.", Ago(6))
    Comment(clocks, "grace", "Marcus has a point. Could we ask which people care about more, mornings or evenings?", Ago(5))
    Look(clocks, "hannah", Ago(5))

    # 3. Open, with a Question from the start: vaccines.
    vaccines = house.CreateTopic(
        people["hannah"], Subsection.FORUM, "Vaccines", Ago(5),
        description="People here feel strongly about this, on both sides. Let's hear each other out.",
        poll_question="Do we want to allow vaccines in our bodies?",
    )
    Comment(vaccines, "elijah", "I think each person should decide what goes into their own body, with their doctor.", Ago(4, 12))
    Comment(vaccines, "grace", "Vaccines also protect people who can't have them, like newborns. That's why I care what my neighbors do.", Ago(4))
    Comment(vaccines, "marcus", "Can we agree on something narrower? For example, that nobody is pressured either way.", Ago(3))
    Vote(vaccines, "grace", yes, "They protect the people around us, not just ourselves.", Ago(3))
    Vote(vaccines, "elijah", no, "Not as a group decision. It belongs to each person.", Ago(2))
    Vote(vaccines, "marcus", abstain, "I'd rather we keep talking before anyone Votes.", Ago(2))

    # 4. Open, Discussion only (no Question yet): trees.
    trees = house.CreateTopic(
        people["hannah"], Subsection.FORUM, "Trees along Main Street", Ago(4),
        description="Main Street is hot and bare in summer. Should we plant shade trees?",
    )
    Comment(trees, "elijah", "I'd help plant them. Maples do well here.", Ago(3, 12))
    Comment(trees, "grace", "Who would water them for the first two summers?", Ago(3))
    Comment(trees, "hannah", "Good question. Maybe each shop could look after the tree in front of it?", Ago(2))

    # 5. Open in the Rules Committee: a small change to the Forum Approval.
    rules = house.CreateTopic(
        people["thomas"], Subsection.RULES, None, Ago(6),
        description="Two Forum Questions failed this year with 65% in favor. A slightly lower bar would have let those pass.",
        proposed_change=RuleChange(Subsection.FORUM, "approval_fraction", 0.65),
    )
    Comment(rules, "ruth", "I'd rather we talk until more of us agree. Two-thirds is a Quaker kind of number.", Ago(5))
    Vote(rules, "thomas", yes, "It's a small step, and we can always step back.", Ago(6))
    Vote(rules, "ruth", no, "Keep 66.7%. Discussion should do the work, not a lower bar.", Ago(5))
    Vote(rules, "marcus", yes, "65% is still a clear majority.", Ago(4))

    # 6. Open, answered by Ranked Choice: where to hold the summer picnic.
    picnic = house.CreateTopic(
        people["ruth"], Subsection.FORUM, "Where to hold the summer picnic", Ago(8),
        description="Last year it rained at the lake. Where shall we gather this year?",
        poll_question="Where shall we hold the summer picnic?",
        vote_kind="ranked", choices=["Riverside Park", "The Meetinghouse lawn", "Miller's Farm", "The lake"], seats=1,
    )
    Comment(picnic, "samuel", "The lawn has the kitchen right there, if it rains.", Ago(7))
    for who, ranking, reason, days in (
        ("ruth", ["Miller's Farm", "Riverside Park"], "Room for the children to run.", 7),
        ("samuel", ["The Meetinghouse lawn", "Riverside Park"], "Shelter if it rains.", 7),
        ("grace", ["Riverside Park", "The Meetinghouse lawn", "Miller's Farm"], "Shade, and close to town.", 6),
        ("elijah", ["Riverside Park", "Miller's Farm"], "I can walk there.", 5),
    ):
        house.CastBallot(picnic.id, people[who], reason, Ago(days), ranking=ranking)

    # 7. Open, answered by Distribute the Points: this year's donations.
    budget = house.CreateTopic(
        people["grace"], Subsection.FORUM, "Spending this year's donations", Ago(6),
        description="We have some donations to spend. What matters most to you?",
        poll_question="How shall we divide this year's donations?",
        vote_kind="points", choices=["Food bank", "Trees for Main Street", "A ramp at the library", "Saving for next year"], points=10,
    )
    for who, given, reason, days in (
        ("grace", {"Food bank": 5, "A ramp at the library": 5}, "Food and access come first.", 5),
        ("thomas", {"Trees for Main Street": 6, "Saving for next year": 4}, "Shade for everyone, and something put by.", 4),
        ("hannah", {"Food bank": 3, "Trees for Main Street": 3, "A ramp at the library": 4}, "A little for each.", 3),
    ):
        house.CastBallot(budget.id, people[who], reason, Ago(days), points=given)

    # 8. A Rules Discussion, with no Question yet.
    talk = house.CreateTopic(
        people["marcus"], Subsection.RULES, "Is the Jury's bar too low?", Ago(3),
        description="20% Approval lets a few Members dismiss someone. That's on purpose, but does it feel right to you?",
    )
    Comment(talk, "dorothy", "It's low so that a bully can't hide behind a quiet majority. The Threshold still needs half of us to Vote.", Ago(2))

    # 9. One open Rules Vote of each other kind: software, a company, the Fiscal Host.
    _AddRulesExamples(house, people, Ago)

    # A bigger Meeting, when the sandbox controls ask for one.
    rng = random.Random(
        f"{settings['members']}-{settings['groups']}-{settings['conversations']}-{settings['taking_part']}-{settings['continents']}"
    )
    spots = {pid: ITHACA for pid in people.values()}
    if settings["members"] > len(people):
        more, more_joins = _AddMembers(
            house, conn, upload_dir, people, settings["members"] - len(people), rng, now, continents=settings["continents"]
        )
        spots.update(more)
        joins += more_joins
    if settings["groups"] > 1:
        _MakeGroups(house, conn, spots, settings["groups"], rng, now)
    if settings["conversations"]:
        _AddConversations(house, conn, spots, settings["conversations"], settings["taking_part"], rng, now)
    # 10. A Jury Conversation, and, in a big enough Meeting, each step of dividing a group.
    originals = {people[m[0]] for m in MEMBERS}
    extra = sorted(pid for pid in spots if pid not in originals)
    _AddJuryExample(house, people, extra[0] if extra else people["marcus"], Ago)
    import groups as _groups

    _groups.InitSchema(conn)
    _AddSplitExamples(house, conn, spots, rng, now)
    _AddRenameExample(house, spots, Ago)

    for topic in house.topics.values():
        persistence.SaveTopic(conn, topic)
    for entry in sorted(joins + house.event_log, key=lambda e: e["at"]):
        persistence.LogEvent(conn, entry)

    # 9. A Steward Vote, rating the volunteers (normally the first one opens a
    # year after Meetinghouse opens; the sandbox starts one early to try).
    stewards.InitSchema(conn)
    election = stewards.OpenElection(conn, Ago(30), seats=1, terms=[365])
    for who, words in (
        ("grace", "I keep the books for the food co-op, so paying bills on time is second nature to me."),
        ("elijah", "I'm retired and have time. I've run a small web site for our church for years."),
        ("hannah", "I'd like to give back. I'm careful with money and I answer my email."),
    ):
        stewards.Volunteer(house, conn, election, people[who], words, Ago(28))
    stewards.Tick(house, conn, Ago(9))  # volunteering ends: three stood, so they're rated
    stewards.CastBallot(house, conn, election, people["samuel"], "Grace already does this for the co-op.", Ago(8),
                        ranking=[people["grace"], people["hannah"], people["elijah"]])
    stewards.CastBallot(house, conn, election, people["ruth"], "Elijah knows web sites; Grace knows money.", Ago(6),
                        ranking=[people["elijah"], people["grace"]])
    stewards.AddComment(house, conn, election, people["marcus"], "Elijah, would you be able to fix the site if it went down at night?", Ago(7))
    return people


# --- Examples of every step, for the sandbox tour (/sandbox/tour) ---------------------

FAKE_COMMIT = "4f2a9c1e0b7d3a5f6e8c9b1d2a4f6e8c0b2d4f6a"


def _AddRulesExamples(house, people, Ago):
    """One open Rules Vote of each kind besides a setting: a software change,
    an ID-check company, the Fiscal Host."""
    def Vote(topic, who, choice, reason, days):
        house.CastVote(topic.id, people[who], choice, reason, Ago(days))

    software = house.CreateTopic(
        people["elijah"], Subsection.RULES, "Show the date each Comment was written", Ago(9),
        description="This software change adds the date beside every Comment. The code is on GitHub, at the commit named here; "
                    "anyone can read it before Voting.",
        software_ref=FAKE_COMMIT,
    )
    Vote(software, "elijah", VoteChoice.YES, "I read the change: it's small and only touches how Comments are shown.", 8)
    Vote(software, "grace", VoteChoice.YES, "Dates would help me follow long Conversations.", 7)
    company = house.CreateTopic(
        people["samuel"], Subsection.RULES, None, Ago(7),
        description="Didit checks IDs from most countries with a live selfie. Adding it gives Members a choice.",
        decision={"kind": "company_add", "company": "didit"},
    )
    Vote(company, "samuel", VoteChoice.YES, "More choice of company is good for people in other countries.", 6)
    house.AddPost(company.id, people["dorothy"], "How long does it keep our photos? I'd like to know before I Vote.", Ago(5))
    host = house.CreateTopic(
        people["grace"], Subsection.RULES, None, Ago(5),
        description="A pretend Fiscal Host for practice: it would hold the donations and pay the bills, in the open.",
        decision={"kind": "fiscal_host", "name": "Friends of the Meetinghouse Fund (pretend)", "url": ""},
    )
    Vote(host, "grace", VoteChoice.YES, "They already hold money for two other community groups.", 4)
    Vote(host, "thomas", VoteChoice.NO, "I'd like to compare at least one other Fiscal Host first.", 3)


def _AddJuryExample(house, people, target, Ago):
    """An open Jury Conversation about a pretend Member."""
    jury = house.CreateTopic(
        people["dorothy"], Subsection.JURY, None, Ago(4),
        description="This Member has posted the same advertisement in eleven Conversations this week, after being asked to stop.",
        target_participant_id=target,
    )
    house.AddPost(jury.id, people["samuel"], "I asked them twice, kindly, in the Comments. The ads kept coming.", Ago(3))
    house.AddPost(jury.id, people["ruth"], "Could someone write to them first? A short Dismissal seems fair if not.", Ago(3))
    house.CastVote(jury.id, people["dorothy"], VoteChoice.YES, "It crowds out real Conversations.", Ago(3))
    house.CastVote(jury.id, people["samuel"], VoteChoice.YES, "I asked twice. A short Dismissal gives them time to think.", Ago(2))


def _AddSplitExamples(house, conn, spots, rng, now):
    """Three groups, each at a different step of dividing: deciding whether to
    split, suggesting ways, and Voting on a way. Returns {step: group}."""
    import groups

    def Ago(days):
        return now - dt.timedelta(days=days)

    members = {}
    for pid in spots:
        members.setdefault(house.GroupOf(pid), []).append(pid)
    already = {s["group_name"] for s in groups.Splits(conn)}
    candidates = sorted((g for g in members if g not in already and len(members[g]) >= 8), key=lambda g: (-len(members[g]), g))
    made = {}
    for step in ("deciding", "suggesting", "rating"):
        while candidates:
            group = candidates.pop(0)
            circles = groups.Circles({pid: spots[pid] for pid in members[group]})
            ways = groups.SoftwareWays(circles)
            if ways:
                break
        else:
            break
        people = sorted(members[group])
        voters = rng.sample(people, min(len(people), 6))
        start = Ago({"deciding": 5, "suggesting": 30, "rating": 40}[step])
        topic = house.CreateTopic(
            voters[0], Subsection.RULES, None, start, split_group=group,
            description=f"Group {group} has {len(people)} Members now. Two smaller groups would let more of us know each other.",
        )
        for pid in voters:
            house.MarkRead(topic.id, pid, start + dt.timedelta(hours=1))
            house.CastVote(topic.id, pid, VoteChoice.YES, rng.choice(REASONS["yes"]), start + dt.timedelta(hours=2))
        split_id = f"sandbox-example-{step}"
        frozen = {pid: spots[pid] for pid in people}
        if step == "deciding":
            conn.execute(
                "INSERT INTO splits (id, group_name, topic_id, phase, frozen_at, spots_json) VALUES (?, ?, ?, 'deciding', ?, ?)",
                (split_id, group, topic.id, start.isoformat(), json.dumps(frozen)),
            )
            made[step] = group
            continue
        topic.closed, topic.closed_at, topic.result = True, start + dt.timedelta(days=21), PollResult.PASSED
        opened = start + dt.timedelta(days=21)
        choice_ids = []
        for label, first_half in ways:
            choice_ids.append(f"{split_id}-{len(choice_ids) + 1}")
            conn.execute(
                "INSERT INTO split_choices (id, split_id, author_id, label, first_half_json, at) VALUES (?, ?, NULL, ?, ?, ?)",
                (choice_ids[-1], split_id, f"The software's way: {label.lower()}", json.dumps(first_half), opened.isoformat()),
            )
        # One Member's own suggestion, as uneven as the rules allow.
        for i in range(len(circles)):
            if groups.CheckWay([i], circles) is None and all(
                not groups._SamePartition([i], w[1], len(circles)) for w in ways
            ):
                choice_ids.append(f"{split_id}-{len(choice_ids) + 1}")
                conn.execute(
                    "INSERT INTO split_choices (id, split_id, author_id, label, first_half_json, at) VALUES (?, ?, ?, ?, ?, ?)",
                    (choice_ids[-1], split_id, voters[1], "Suggested by a Member", json.dumps([i]), (opened + dt.timedelta(days=1)).isoformat()),
                )
                break
        if step == "suggesting":
            conn.execute(
                "INSERT INTO splits (id, group_name, topic_id, phase, frozen_at, spots_json, circles_json, last_change)"
                " VALUES (?, ?, ?, 'suggesting', ?, ?, ?, ?)",
                (split_id, group, topic.id, start.isoformat(), json.dumps(frozen), json.dumps(circles), Ago(2).isoformat()),
            )
        else:
            voting = Ago(4)
            conn.execute(
                "INSERT INTO splits (id, group_name, topic_id, phase, frozen_at, spots_json, circles_json, last_change, voting_started)"
                " VALUES (?, ?, ?, 'rating', ?, ?, ?, ?, ?)",
                (split_id, group, topic.id, start.isoformat(), json.dumps(frozen), json.dumps(circles), Ago(1).isoformat(), voting.isoformat()),
            )
            for n, pid in enumerate(voters[:4]):
                ranking = choice_ids[n % len(choice_ids):] + choice_ids[: n % len(choice_ids)]
                conn.execute(
                    "INSERT INTO split_ballots (split_id, participant_id, ranking_json, reason, at) VALUES (?, ?, ?, ?, ?)",
                    (split_id, pid, json.dumps(ranking), "This keeps neighbors together.", Ago(3 - n * 0.5).isoformat()),
                )
        made[step] = group
    conn.commit()
    return made


def _AddRenameExample(house, spots, Ago):
    """A group's open Vote on a new animal name."""
    import animals

    members = {}
    for pid in spots:
        members.setdefault(house.GroupOf(pid), []).append(pid)
    group = next((g for g in sorted(members, key=lambda g: (-len(members[g]), g)) if g != "A"), None)
    if group is None:
        return
    new = next(n for n in animals.ANIMALS["world"] if n not in ("Swallows",))
    people = sorted(members[group])
    topic = house.CreateTopic(
        people[0], Subsection.RULES, None, Ago(3),
        description="We'd like a name that feels like ours. Any Member of this group can suggest another in the Comments.",
        decision={"kind": "group_name", "group": group, "name": "Night " + new},
    )
    house.CastVote(topic.id, people[0], VoteChoice.YES, "It's what we see on summer evenings here.", Ago(2))


# --- A bigger pretend Meeting (the sandbox controls) ----------------------------------

DEFAULTS = {"members": 8, "groups": 1, "conversations": 0, "taking_part": 40, "continents": 1}
LIMITS = {"members": (8, 5000), "groups": (1, 100), "conversations": (0, 10), "taking_part": (0, 100), "continents": (1, 6)}

# Towns across the United States for the extra pretend Members:
# (town, postal code, latitude, longitude, how many to put there, roughly).
TOWNS = [
    ("Seattle", "98101", 47.61, -122.33, 5), ("Tacoma", "98402", 47.25, -122.44, 2), ("Spokane", "99201", 47.66, -117.43, 2),
    ("Portland", "97201", 45.52, -122.68, 4), ("Eugene", "97401", 44.05, -123.09, 2), ("Bend", "97701", 44.06, -121.31, 1),
    ("Boise", "83702", 43.62, -116.20, 2), ("Missoula", "59801", 46.87, -113.99, 1), ("Billings", "59101", 45.78, -108.50, 1),
    ("San Francisco", "94102", 37.78, -122.42, 5), ("Oakland", "94607", 37.80, -122.27, 3), ("San Jose", "95113", 37.34, -121.89, 3),
    ("Sacramento", "95814", 38.58, -121.49, 3), ("Fresno", "93721", 36.74, -119.79, 2), ("Los Angeles", "90012", 34.05, -118.24, 6),
    ("Pasadena", "91101", 34.15, -118.14, 2), ("Long Beach", "90802", 33.77, -118.19, 2), ("San Diego", "92101", 32.72, -117.16, 4),
    ("Santa Barbara", "93101", 34.42, -119.70, 1), ("Redding", "96001", 40.59, -122.39, 1), ("Eureka", "95501", 40.80, -124.16, 1),
    ("Reno", "89501", 39.53, -119.81, 2), ("Las Vegas", "89101", 36.17, -115.14, 3), ("Phoenix", "85004", 33.45, -112.07, 4),
    ("Tucson", "85701", 32.22, -110.97, 2), ("Flagstaff", "86001", 35.20, -111.65, 1), ("Salt Lake City", "84101", 40.76, -111.89, 3),
    ("Provo", "84601", 40.23, -111.66, 1), ("Albuquerque", "87102", 35.08, -106.65, 2), ("Santa Fe", "87501", 35.69, -105.94, 1),
    ("Denver", "80202", 39.75, -104.99, 4), ("Boulder", "80302", 40.02, -105.27, 2), ("Colorado Springs", "80903", 38.83, -104.82, 2),
    ("Cheyenne", "82001", 41.14, -104.82, 1), ("Rapid City", "57701", 44.08, -103.23, 1), ("Fargo", "58102", 46.88, -96.79, 1),
    ("Sioux Falls", "57104", 43.55, -96.73, 1), ("Omaha", "68102", 41.26, -95.94, 2), ("Lincoln", "68508", 40.81, -96.70, 1),
    ("Wichita", "67202", 37.69, -97.34, 2), ("Kansas City", "64106", 39.10, -94.58, 3), ("St. Louis", "63101", 38.63, -90.20, 3),
    ("Oklahoma City", "73102", 35.47, -97.52, 2), ("Tulsa", "74103", 36.15, -95.99, 2), ("Dallas", "75201", 32.78, -96.80, 5),
    ("Fort Worth", "76102", 32.75, -97.33, 3), ("Austin", "78701", 30.27, -97.74, 4), ("San Antonio", "78205", 29.42, -98.49, 4),
    ("Houston", "77002", 29.76, -95.37, 5), ("El Paso", "79901", 31.76, -106.49, 2), ("Lubbock", "79401", 33.58, -101.85, 1),
    ("Minneapolis", "55401", 44.98, -93.27, 4), ("St. Paul", "55101", 44.95, -93.09, 2), ("Duluth", "55802", 46.79, -92.10, 1),
    ("Des Moines", "50309", 41.59, -93.62, 2), ("Iowa City", "52240", 41.66, -91.53, 1), ("Madison", "53703", 43.07, -89.40, 2),
    ("Milwaukee", "53202", 43.04, -87.91, 3), ("Chicago", "60602", 41.88, -87.63, 6), ("Evanston", "60201", 42.05, -87.69, 2),
    ("Springfield", "62701", 39.80, -89.65, 1), ("Indianapolis", "46204", 39.77, -86.16, 3), ("Bloomington", "47404", 39.17, -86.53, 1),
    ("Detroit", "48226", 42.33, -83.05, 3), ("Ann Arbor", "48104", 42.28, -83.74, 2), ("Grand Rapids", "49503", 42.96, -85.67, 2),
    ("Columbus", "43215", 39.96, -83.00, 3), ("Cleveland", "44113", 41.50, -81.69, 3), ("Cincinnati", "45202", 39.10, -84.51, 3),
    ("Louisville", "40202", 38.25, -85.76, 2), ("Lexington", "40507", 38.05, -84.50, 2), ("Nashville", "37203", 36.16, -86.78, 3),
    ("Memphis", "38103", 35.15, -90.05, 2), ("Knoxville", "37902", 35.96, -83.92, 2), ("Little Rock", "72201", 34.75, -92.29, 2),
    ("New Orleans", "70112", 29.95, -90.07, 3), ("Baton Rouge", "70801", 30.45, -91.19, 1), ("Jackson", "39201", 32.30, -90.18, 1),
    ("Birmingham", "35203", 33.52, -86.81, 2), ("Atlanta", "30303", 33.75, -84.39, 5), ("Savannah", "31401", 32.08, -81.09, 1),
    ("Tallahassee", "32301", 30.44, -84.28, 1), ("Jacksonville", "32202", 30.33, -81.66, 2), ("Orlando", "32801", 28.54, -81.38, 3),
    ("Tampa", "33602", 27.95, -82.46, 3), ("Miami", "33130", 25.77, -80.20, 4), ("Gainesville", "32601", 29.65, -82.32, 1),
    ("Charleston", "29401", 32.78, -79.93, 2), ("Columbia", "29201", 34.00, -81.03, 1), ("Charlotte", "28202", 35.23, -80.84, 3),
    ("Raleigh", "27601", 35.78, -78.64, 3), ("Durham", "27701", 35.99, -78.90, 2), ("Asheville", "28801", 35.60, -82.55, 1),
    ("Richmond", "23219", 37.54, -77.44, 2), ("Norfolk", "23510", 36.85, -76.29, 2), ("Charlottesville", "22902", 38.03, -78.48, 1),
    ("Washington", "20001", 38.90, -77.02, 5), ("Baltimore", "21202", 39.29, -76.61, 3), ("Wilmington", "19801", 39.74, -75.55, 1),
    ("Philadelphia", "19107", 39.95, -75.16, 5), ("Pittsburgh", "15222", 40.44, -80.00, 3), ("Harrisburg", "17101", 40.26, -76.88, 1),
    ("State College", "16801", 40.79, -77.86, 1), ("Newark", "07102", 40.74, -74.17, 2), ("Princeton", "08542", 40.35, -74.66, 1),
    ("New York", "10001", 40.75, -73.99, 7), ("Brooklyn", "11201", 40.69, -73.99, 4), ("Albany", "12207", 42.65, -73.75, 2),
    ("Syracuse", "13202", 43.05, -76.15, 2), ("Rochester", "14604", 43.16, -77.61, 2), ("Buffalo", "14202", 42.89, -78.88, 2),
    ("Binghamton", "13901", 42.10, -75.91, 1), ("Hartford", "06103", 41.77, -72.67, 2), ("New Haven", "06510", 41.31, -72.92, 2),
    ("Providence", "02903", 41.82, -71.41, 2), ("Boston", "02108", 42.36, -71.06, 5), ("Cambridge", "02139", 42.37, -71.10, 2),
    ("Worcester", "01608", 42.26, -71.80, 1), ("Northampton", "01060", 42.32, -72.63, 1), ("Burlington", "05401", 44.48, -73.21, 1),
    ("Concord", "03301", 43.21, -71.54, 1), ("Portland", "04101", 43.66, -70.26, 2), ("Bangor", "04401", 44.80, -68.77, 1),
]


# Towns on the other continents: (town, country, postal code, latitude, longitude, how many, roughly).
# The sandbox adds continents in this order; the first is always North America (TOWNS above).
OTHER_CONTINENTS = [
    ("Europe", [
        ("London", "United Kingdom", "SW1A 1AA", 51.50, -0.13, 6), ("Manchester", "United Kingdom", "M1 1AE", 53.48, -2.24, 2),
        ("Edinburgh", "United Kingdom", "EH1 1YZ", 55.95, -3.19, 2), ("Dublin", "Ireland", "D02 X285", 53.35, -6.26, 2),
        ("Paris", "France", "75001", 48.86, 2.35, 5), ("Lyon", "France", "69001", 45.76, 4.84, 2), ("Marseille", "France", "13001", 43.30, 5.37, 2),
        ("Berlin", "Germany", "10115", 52.52, 13.40, 4), ("Hamburg", "Germany", "20095", 53.55, 9.99, 2), ("Munich", "Germany", "80331", 48.14, 11.58, 3),
        ("Amsterdam", "Netherlands", "1012", 52.37, 4.90, 3), ("Brussels", "Belgium", "1000", 50.85, 4.35, 2),
        ("Madrid", "Spain", "28013", 40.42, -3.70, 4), ("Barcelona", "Spain", "08002", 41.39, 2.17, 3), ("Lisbon", "Portugal", "1100-148", 38.72, -9.14, 2),
        ("Rome", "Italy", "00184", 41.90, 12.50, 4), ("Milan", "Italy", "20121", 45.46, 9.19, 3), ("Vienna", "Austria", "1010", 48.21, 16.37, 2),
        ("Zurich", "Switzerland", "8001", 47.37, 8.54, 2), ("Copenhagen", "Denmark", "1050", 55.68, 12.57, 2), ("Stockholm", "Sweden", "111 20", 59.33, 18.07, 2),
        ("Oslo", "Norway", "0150", 59.91, 10.75, 2), ("Helsinki", "Finland", "00100", 60.17, 24.94, 1), ("Warsaw", "Poland", "00-001", 52.23, 21.01, 3),
        ("Prague", "Czechia", "110 00", 50.08, 14.42, 2), ("Budapest", "Hungary", "1051", 47.50, 19.05, 2),
    ]),
    ("Asia", [
        ("Tokyo", "Japan", "100-0001", 35.68, 139.76, 6), ("Osaka", "Japan", "530-0001", 34.70, 135.50, 3), ("Sapporo", "Japan", "060-0001", 43.06, 141.35, 1),
        ("Seoul", "South Korea", "04524", 37.57, 126.98, 4), ("Busan", "South Korea", "48058", 35.18, 129.08, 2),
        ("Manila", "Philippines", "1000", 14.60, 120.98, 3), ("Bangkok", "Thailand", "10200", 13.75, 100.50, 3), ("Kuala Lumpur", "Malaysia", "50000", 3.14, 101.69, 2),
        ("Mumbai", "India", "400001", 18.94, 72.83, 5), ("Delhi", "India", "110001", 28.63, 77.22, 5), ("Bengaluru", "India", "560001", 12.97, 77.59, 4),
        ("Chennai", "India", "600001", 13.09, 80.28, 2), ("Kolkata", "India", "700001", 22.57, 88.36, 2), ("Colombo", "Sri Lanka", "00100", 6.93, 79.85, 1),
        ("Karachi", "Pakistan", "74000", 24.86, 67.01, 2), ("Lahore", "Pakistan", "54000", 31.55, 74.34, 2), ("Istanbul", "Turkey", "34110", 41.01, 28.98, 3),
        ("Ankara", "Turkey", "06050", 39.93, 32.86, 1), ("Jerusalem", "Israel", "9100000", 31.78, 35.22, 1),
    ]),
    ("South America", [
        ("São Paulo", "Brazil", "01001-000", -23.55, -46.63, 6), ("Rio de Janeiro", "Brazil", "20010-000", -22.90, -43.18, 4),
        ("Brasília", "Brazil", "70040-010", -15.79, -47.88, 2), ("Salvador", "Brazil", "40020-000", -12.97, -38.51, 2),
        ("Porto Alegre", "Brazil", "90010-000", -30.03, -51.23, 2), ("Buenos Aires", "Argentina", "C1002", -34.61, -58.38, 5),
        ("Córdoba", "Argentina", "X5000", -31.42, -64.18, 2), ("Santiago", "Chile", "8320000", -33.45, -70.66, 3),
        ("Lima", "Peru", "15001", -12.05, -77.04, 3), ("Bogotá", "Colombia", "110111", 4.60, -74.08, 3),
        ("Medellín", "Colombia", "050001", 6.25, -75.56, 2), ("Montevideo", "Uruguay", "11000", -34.90, -56.19, 1),
    ]),
    ("Africa", [
        ("Johannesburg", "South Africa", "2001", -26.20, 28.05, 4), ("Cape Town", "South Africa", "8001", -33.92, 18.42, 3),
        ("Durban", "South Africa", "4001", -29.86, 31.03, 2), ("Pretoria", "South Africa", "0002", -25.75, 28.19, 2),
        ("Nairobi", "Kenya", "00100", -1.29, 36.82, 3), ("Kampala", "Uganda", "", 0.35, 32.58, 1), ("Lagos", "Nigeria", "100001", 6.45, 3.39, 4),
        ("Accra", "Ghana", "", 5.56, -0.20, 2), ("Dakar", "Senegal", "10200", 14.69, -17.45, 1), ("Casablanca", "Morocco", "20000", 33.57, -7.59, 2),
        ("Rabat", "Morocco", "10000", 34.02, -6.84, 1), ("Tunis", "Tunisia", "1000", 36.81, 10.18, 1), ("Cairo", "Egypt", "11511", 30.04, 31.24, 3),
        ("Addis Ababa", "Ethiopia", "1000", 9.03, 38.74, 2), ("Dar es Salaam", "Tanzania", "11101", -6.79, 39.21, 2),
    ]),
    ("Oceania", [
        ("Sydney", "Australia", "2000", -33.87, 151.21, 5), ("Melbourne", "Australia", "3000", -37.81, 144.96, 5),
        ("Brisbane", "Australia", "4000", -27.47, 153.03, 3), ("Perth", "Australia", "6000", -31.95, 115.86, 2),
        ("Adelaide", "Australia", "5000", -34.93, 138.60, 2), ("Hobart", "Australia", "7000", -42.88, 147.33, 1),
        ("Auckland", "New Zealand", "1010", -36.85, 174.76, 3), ("Wellington", "New Zealand", "6011", -41.29, 174.78, 2),
        ("Christchurch", "New Zealand", "8011", -43.53, 172.64, 1), ("Suva", "Fiji", "", -18.14, 178.44, 1),
    ]),
]
CONTINENT_NAMES = ["North America"] + [name for name, _ in OTHER_CONTINENTS]


def _Places(continents):
    """The towns of the first `continents` continents, by continent: [[(town, country, code, lat, lon, weight)]]."""
    places = [[(t, "United States", z, la, lo, w) for t, z, la, lo, w in TOWNS]]
    return places + [towns for _, towns in OTHER_CONTINENTS[: continents - 1]]

FIRST_NAMES = """Abigail Adam Ada Alice Amir Ana Andre Anika Ben Beatriz Caleb Carmen Chloe Daniel Diego Eleanor Eli Elena
Emma Esther Ezra Fatima Felix Frances George Gloria Hana Henry Isaac Iris Isabel Jack James Jasmine Joan John Jonah Julia
Kai Kenji Laila Leo Lena Lucy Luis Maya Mei Miriam Mohammed Nadia Naomi Nina Noah Olivia Omar Oscar Paul Priya Quinn Rafael
Rebecca Rosa Ruby Sam Sara Simon Sofia Tess Theo Uma Victor Walter Wendy Xavier Yara Yusuf Zoe""".split()
LAST_NAMES = """Adams Ahmed Anderson Baker Banerjee Bennett Brooks Castillo Chang Clark Cohen Cruz Davis Diaz Edwards Evans
Fischer Flores Foster Garcia Gonzalez Gray Green Hall Harris Hayes Hernandez Hill Hughes Ito Jackson Jensen Johnson Kaur Kelly
Kim Kowalski Lee Lewis Lopez Martin Martinez Mendoza Miller Mitchell Morales Murphy Nakamura Nelson Nguyen Novak Olsen Ortiz
Patel Perez Peterson Quinn Ramirez Reed Reyes Rivera Roberts Robinson Rossi Russell Sanchez Santos Schmidt Scott Shah Silva
Singh Smith Sullivan Taylor Thomas Torres Tran Turner Walker Wang Ward Washington White Williams Wilson Wong Wright Young""".split()

SUBJECTS = [
    ("A community garden", "There's an empty lot near the library. Could we turn it into a garden?", "Shall we ask the town for the lot to make a community garden?"),
    ("A tool library", "Most of us own a drill we use twice a year. What if we shared tools instead?", "Shall we start a tool library?"),
    ("Quiet hours for leaf blowers", "The leaf blowers start at 7 on Saturdays.", "Shall we ask neighbors to use leaf blowers only after 9?"),
    ("A bus shelter on the main road", "People wait for the bus in the rain and snow.", "Shall we ask the transit office for a shelter?"),
    ("Saturday market", "A farmers' market would bring people downtown.", "Shall we start a Saturday market this summer?"),
    ("Street lights", "Some streets are very dark at night.", "Shall we ask the town to add street lights on the darkest streets?"),
    ("Welcoming newcomers", "New neighbors often don't know anyone for months.", "Shall we put together a welcome basket for newcomers?"),
    ("A crosswalk by the school", "Cars go fast past the elementary school.", "Shall we ask for a crosswalk with a light by the school?"),
    ("Recycling glass", "Our recycling no longer takes glass.", "Shall we set up a glass drop-off once a month?"),
    ("Swimming lessons", "Many children here never learn to swim.", "Shall we raise money for free summer swimming lessons?"),
    ("Snow shoveling for elders", "Some older neighbors can't clear their walks.", "Shall we organize volunteers to shovel for elders?"),
    ("A mural downtown", "The wall by the post office is blank and gray.", "Shall we commission a mural for the post office wall?"),
]
REASONS = {
    "yes": ["It would help a lot of people.", "Worth trying for a year.", "I'd volunteer for this.", "Small cost, real benefit.",
            "My children would use it.", "We've talked about this long enough."],
    "no": ["I don't think we can keep it going.", "It costs more than it seems.", "I'd rather we fix what we have first.",
           "Not everyone was asked yet."],
    "abstain": ["I'm not sure, but I won't stand in the way.", "I see both sides.", "Fine with me if others want it."],
}
COMMENTS = [
    "I like this idea.", "Who would look after it?", "My neighbor tried something like this in another town; it worked well.",
    "Could we start small and see?", "What would it cost?", "I'd help on weekends.", "Let's hear from the people nearest to it.",
    "I'm worried about upkeep, but I'm open to it.", "This came up last year too.", "Count me in.",
]


def CleanSettings(raw):
    """The settings with every number inside its limits (missing ones take the defaults)."""
    settings = dict(DEFAULTS)
    for key, (low, high) in LIMITS.items():
        try:
            value = int(str((raw or {}).get(key, settings[key])).strip())
        except (TypeError, ValueError):
            value = settings[key]
        settings[key] = max(low, min(high, value))
    settings["groups"] = min(settings["groups"], max(1, settings["members"] // 10))  # at least ~10 Members a group
    return settings


def SettingsPath(db_path):
    """Where the sandbox remembers its last settings, so the nightly reset keeps them:
    next to the folder holding the database (outside it, since the reset empties it)."""
    return os.environ.get("MEETINGHOUSE_SANDBOX_SETTINGS") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(db_path))), "sandbox_settings.json"
    )


def LoadSettings(db_path):
    try:
        with open(SettingsPath(db_path)) as f:
            return CleanSettings(json.load(f))
    except (OSError, ValueError):
        return dict(DEFAULTS)


def SaveSettings(db_path, settings):
    with open(SettingsPath(db_path), "w") as f:
        json.dump(CleanSettings(settings), f)


ITHACA = (42.44, -76.50)


def _AddMembers(house, conn, upload_dir, people, count, rng, now, continents=1):
    """`count` more pretend Members, spread evenly across the first `continents`
    continents, and across each one's towns. Returns {participant id: (lat, lon)}."""
    spots = {}
    used = set(people)
    places = _Places(continents)
    joins = []
    for n in range(count):
        towns = places[n % len(places)]
        town, country, zip_code, lat, lon, _ = rng.choices(towns, [t[5] for t in towns])[0]
        first, last = rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES)
        username = f"{first}.{last}".lower()
        k = 2
        while username in used:
            username = f"{first}.{last}{k}".lower()
            k += 1
        used.add(username)
        joined = now - dt.timedelta(days=rng.randint(20, 300))
        person = house.RegisterParticipant(f"{first} {last}")
        person.SignForm(signed_date=(joined + dt.timedelta(days=rng.randint(0, 15))).date())
        persistence.SaveParticipant(conn, person)
        persistence.SetCredentials(conn, person.id, username, security.NO_PASSWORD)
        security.CreatePendingStatus(conn, person.id)
        security.MarkActivated(conn, person.id, joined)
        folder = os.path.join(upload_dir, person.id)
        os.makedirs(folder, exist_ok=True)
        photo = os.path.join(folder, "photo.png")
        with open(photo, "wb") as f:
            f.write(_Photo((rng.randint(70, 210), rng.randint(70, 190), rng.randint(70, 200)), size=64))
        security.UpdateMember(
            conn, person.id, email=f"{username}@example.com", town=town, zip=zip_code, country=country, photo_path=photo,
            verified_at=joined, verified_country=country, verified_ref="sandbox",
        )
        people[username] = person.id
        spots[person.id] = (lat, lon)
        joins.append({"kind": "member_joined", "at": joined, "participant_id": person.id})
    return spots, joins


def _MakeGroups(house, conn, spots, wanted, rng, now):
    """Split the Meeting, the largest group first, until there are `wanted`
    groups, using the real split rules (circles, the software's ways, a passed
    "Should Group X split?" Rules Vote). Returns the groups made, in order."""
    import groups
    import ranked

    groups.InitSchema(conn)
    made = []
    stuck = set()
    step = 0
    while True:
        members = {}
        for pid in spots:
            members.setdefault(house.GroupOf(pid), []).append(pid)
        if len(members) >= wanted:
            break
        candidates = [g for g in sorted(members, key=lambda g: (-len(members[g]), g)) if g not in stuck and len(members[g]) >= 4]
        if not candidates:
            break
        group = candidates[0]
        circles = groups.Circles({pid: spots[pid] for pid in members[group]})
        ways = groups.SoftwareWays(circles)
        if not ways:
            stuck.add(group)
            continue
        step += 1
        when = now - dt.timedelta(days=max(10, 150 - step * 3))
        voters = rng.sample(members[group], min(len(members[group]), 12))
        topic = house.CreateTopic(
            voters[0], Subsection.RULES, f"Should Group {group} split?", when,
            description=f"Group {group} has {len(members[group])} Members now. Smaller groups would let more of us know each other.",
            poll_question=f"Should Group {group} split?", group=group, split_group=group,
        )
        for pid in voters:
            house.MarkRead(topic.id, pid, when + dt.timedelta(hours=1))
            house.CastVote(topic.id, pid, VoteChoice.YES, rng.choice(REASONS["yes"]), when + dt.timedelta(hours=2))
        topic.closed, topic.closed_at, topic.result = True, when + dt.timedelta(days=21), PollResult.PASSED
        split_id = f"sandbox-split-{step}"
        choice_ids = []
        for label, first_half in ways:
            choice_id = f"{split_id}-{len(choice_ids) + 1}"
            choice_ids.append(choice_id)
            conn.execute(
                "INSERT INTO split_choices (id, split_id, author_id, label, first_half_json, at) VALUES (?, ?, NULL, ?, ?, ?)",
                (choice_id, split_id, label, json.dumps(first_half), (when + dt.timedelta(days=21)).isoformat()),
            )
        rankings = [list(choice_ids) for _ in voters]
        for pid, ranking in zip(voters, rankings):
            conn.execute(
                "INSERT INTO split_ballots (split_id, participant_id, ranking_json, reason, at) VALUES (?, ?, ?, ?, ?)",
                (split_id, pid, json.dumps(ranking), "The most even split.", (when + dt.timedelta(days=30)).isoformat()),
            )
        count = ranked.Count(rankings, choice_ids, seats=1, to_end=True)
        first = set(ways[0][1])
        sizes = {}
        for i, circle in enumerate(circles):
            half = group + ("A" if (i in first) == (0 in first) else "B")
            for pid in circle["members"]:
                house.member_groups[pid] = half
                persistence.SetMemberGroup(conn, pid, half)
            sizes[half] = sizes.get(half, 0) + len(circle["members"])
        closed = when + dt.timedelta(days=60)
        conn.execute(
            "INSERT INTO splits (id, group_name, topic_id, phase, frozen_at, spots_json, circles_json, last_change, voting_started,"
            " closed_at, result_json) VALUES (?, ?, ?, 'done', ?, ?, ?, ?, ?, ?, ?)",
            (split_id, group, topic.id, when.isoformat(), json.dumps({pid: spots[pid] for pid in members[group]}),
             json.dumps(circles), closed.isoformat(), (when + dt.timedelta(days=30)).isoformat(), closed.isoformat(),
             json.dumps({"winner": choice_ids[0], "rounds": count["rounds"], "sizes": sizes})),
        )
        conn.commit()
        persistence.LogEvent(conn, {"kind": "split_map_frozen", "at": when, "group": group, "topic_id": topic.id, "members": len(members[group])})
        persistence.LogEvent(conn, {"kind": "group_split", "at": closed, "split_id": split_id, "group": group, "sizes": sizes})
        half_of = {i: group + ("A" if (i in first) == (0 in first) else "B") for i in range(len(circles))}
        groups.NameHalves(conn, circles, half_of, closed)
        made.append(group)
    return made


def _AddConversations(house, conn, spots, per_group, taking_part, rng, now):
    """`per_group` Forum Conversations in each group, with Comments, and Votes
    from about `taking_part` percent of the group's Members."""
    members = {}
    for pid in spots:
        members.setdefault(house.GroupOf(pid), []).append(pid)
    topics = []
    for group in sorted(members):
        people = members[group]
        for n, (title, words, question) in enumerate(rng.sample(SUBJECTS, min(per_group, len(SUBJECTS)))):
            start = now - dt.timedelta(days=rng.randint(2, 18), hours=rng.randint(0, 23))
            author = rng.choice(people)
            has_question = n % 3 != 2  # some stay a Discussion, without a Question yet
            topic = house.CreateTopic(
                author, Subsection.FORUM, f"{title} for Group {group}", start, description=words,
                poll_question=question if has_question else None, group=group,
            )
            for k, pid in enumerate(rng.sample(people, min(len(people), rng.randint(2, 6)))):
                house.AddPost(topic.id, pid, rng.choice(COMMENTS), start + dt.timedelta(hours=3 + k * 5))
            lookers = rng.sample(people, max(1, round(len(people) * min(1.0, taking_part / 100 * 1.6))))
            for pid in lookers:
                house.MarkRead(topic.id, pid, start + dt.timedelta(hours=rng.randint(1, 40)))
            if has_question:
                for pid in rng.sample(people, round(len(people) * taking_part / 100)):
                    choice = rng.choices(["yes", "no", "abstain"], [6, 2, 2])[0]
                    vote = {"yes": VoteChoice.YES, "no": VoteChoice.NO, "abstain": VoteChoice.ABSTAIN}[choice]
                    house.CastVote(topic.id, pid, vote, rng.choice(REASONS[choice]), start + dt.timedelta(hours=rng.randint(2, 44)))
            topics.append(topic)
    return topics


# --- Rebuilding from the sandbox controls, away from the web page ------------------

REBUILD_TIMEOUT = dt.timedelta(minutes=20)


def _LockPath(db_path):
    return os.path.join(os.path.dirname(SettingsPath(db_path)), "sandbox_rebuild.json")


def RebuildStarted(db_path, now=None):
    """When a rebuild now under way started (a datetime), or None. A rebuild
    that started more than REBUILD_TIMEOUT ago is taken to have failed."""
    try:
        with open(_LockPath(db_path)) as f:
            started = dt.datetime.fromisoformat(json.load(f)["started"])
    except (OSError, ValueError, KeyError):
        return None
    now = now or UtcNow()
    return started if now - started < REBUILD_TIMEOUT else None


def StartRebuild(db_path, upload_dir, settings, run=None):
    """Save the settings and start rebuilding in a separate process, so a slow
    rebuild can't be cut off by the web server, and two can't run at once.
    Returns False if a rebuild is already under way. `run`, for tests: called
    instead of starting the process."""
    if RebuildStarted(db_path):
        return False
    SaveSettings(db_path, settings)
    with open(_LockPath(db_path), "w") as f:
        json.dump({"started": UtcNow().isoformat()}, f)
    if run:
        run(db_path, upload_dir)
        return True
    import subprocess

    here = os.path.dirname(os.path.abspath(__file__))
    log = open(os.path.join(os.path.dirname(_LockPath(db_path)), "sandbox_rebuild.log"), "a")
    subprocess.Popen(
        [sys.executable, os.path.join(here, "sandbox.py"), "--rebuild", db_path, upload_dir],
        cwd=here, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True,
    )
    return True


def Rebuild(db_path, upload_dir):
    """Build a fresh pretend Meeting beside the one in use, then swap it in.
    The sandbox keeps working on the old one until the swap; then each copy
    of it reads the new one on its next page."""
    import shutil
    import sqlite3

    try:
        settings = LoadSettings(db_path)
        building_db = db_path + ".building"
        building_uploads = upload_dir.rstrip("/") + ".building"
        for leftover in (building_db, building_db + "-journal"):
            if os.path.exists(leftover):
                os.remove(leftover)
        shutil.rmtree(building_uploads, ignore_errors=True)
        Seed(building_db, building_uploads, settings=settings)
        # The photos will live where the sandbox keeps its uploads.
        db = sqlite3.connect(building_db)
        db.execute("UPDATE member_info SET photo_path = ? || substr(photo_path, ?) WHERE photo_path LIKE ?",
                   (upload_dir.rstrip("/"), len(building_uploads.rstrip("/")) + 1, building_uploads.rstrip("/") + "%"))
        db.commit()
        db.close()
        old_uploads = upload_dir.rstrip("/") + ".old"
        shutil.rmtree(old_uploads, ignore_errors=True)
        if os.path.exists(upload_dir):
            os.rename(upload_dir, old_uploads)
        os.rename(building_uploads, upload_dir)
        os.replace(building_db, db_path)
        # No restart: each running copy of the sandbox sees the new database
        # file on its next page and reads it (app.ReloadIfSandboxReplaced).
        # Restarting them mid-page showed visitors an error.
        shutil.rmtree(old_uploads, ignore_errors=True)
    except Exception as exc:
        import errors

        errors.Record("sandbox rebuild", exc=exc)
        raise
    finally:
        try:
            os.remove(_LockPath(db_path))
        except OSError:
            pass


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--rebuild":  # started by the sandbox controls
        Rebuild(sys.argv[2], sys.argv[3])
        raise SystemExit(0)
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    db = sys.argv[1]
    uploads = sys.argv[2] if len(sys.argv) > 2 else os.path.join(os.path.dirname(os.path.abspath(db)), "uploads")
    chosen = LoadSettings(db)
    made = Seed(db, uploads, settings=chosen)
    print(f"Made a sandbox Meeting with {len(made)} Members in {db}")
