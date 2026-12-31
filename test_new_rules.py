"""The rules added in November 2026: Ranked Choice and Distribute the Points in
the Forum, paused Members, what a Dismissal leaves behind, Rules Discussions,
and the new pages."""

from __future__ import annotations

import datetime as dt
import html

import persistence
from meetinghouse import (
    POINTS,
    RANKED,
    InvalidTopic,
    PollResult,
    RuleChange,
    Subsection,
    VoteChoice,
)
from test_meetinghouse import START, CreateHouseWithParticipants, Days, _Close
from testkit import As, Join


def _Text(resp):
    return html.unescape(resp.data.decode())


# --- Ranked Choice --------------------------------------------------------------


def _RankedTopic(house, people, seats=1):
    return house.CreateTopic(
        people[0].id, Subsection.FORUM, "Gathering", START, poll_question="Where shall we meet?",
        vote_kind=RANKED, choices=["Library", "Hall", "Park"], seats=seats,
    )


def test_ranked_choice_winner_needs_the_forum_approval_of_all_ballots():
    house, people = CreateHouseWithParticipants(10)
    topic = _RankedTopic(house, people)
    ballots = [["Library"]] * 2 + [["Library", "Hall"]] * 2 + [["Hall"]] * 4 + [["Park", "Hall"]] * 2
    for person, ranking in zip(people, ballots):
        house.CastBallot(topic.id, person.id, "My reason.", START, ranking=ranking)
    standing = house.BallotStanding(topic, START)
    assert standing["winners"] == ["Hall"] and standing["share"] == 0.8  # 8 of the 10 ballots
    _Close(house, topic)
    assert topic.result is PollResult.PASSED and topic.outcome["winners"] == ["Hall"]


def test_a_ranked_choice_tie_reopens_the_vote_then_names_all_tied_winners():
    house, people = CreateHouseWithParticipants(10)
    topic = _RankedTopic(house, people)
    ballots = [["Library", "Hall"]] * 4 + [["Hall", "Library"]] * 4 + [["Park", "Hall"]] * 1 + [["Park", "Library"]] * 1
    for person, ranking in zip(people, ballots):
        house.CastBallot(topic.id, person.id, "My reason.", START, ranking=ranking)
    standing = house.BallotStanding(topic, START)
    assert set(standing["tied"]) == {"Library", "Hall"} and standing["tied_share"] == 1.0
    first_close = START + topic.rules.min_life + topic.rules.quiet_time
    assert house.Tick(first_close) == []  # not closed: a second Vote among the tied choices
    assert not topic.closed and topic.tie_reruns == 1 and topic.choices == ["Library", "Hall"]
    assert house.Tick(first_close + topic.rules.quiet_time - Days(1)) == []  # another Seasoning Time
    house.Tick(first_close + topic.rules.quiet_time)
    assert topic.closed and topic.result is PollResult.PASSED
    assert topic.outcome["winners"] == ["Library", "Hall"]  # still tied: all the tied winners


def test_ranked_choice_fails_below_the_forum_approval():
    house, people = CreateHouseWithParticipants(10)
    topic = _RankedTopic(house, people)
    ballots = [["Library"]] * 4 + [["Hall"]] * 3 + [["Park"]] * 3
    for person, ranking in zip(people, ballots):
        house.CastBallot(topic.id, person.id, "My reason.", START, ranking=ranking)
    assert house.BallotStanding(topic, START)["share"] == 0.4
    _Close(house, topic)
    assert topic.result is PollResult.FAILED


def test_several_winners_add_their_ballots_together():
    house, people = CreateHouseWithParticipants(10)
    topic = _RankedTopic(house, people, seats=2)
    ballots = [["Library"]] * 4 + [["Hall"]] * 4 + [["Park"]] * 2
    for person, ranking in zip(people, ballots):
        house.CastBallot(topic.id, person.id, "My reason.", START, ranking=ranking)
    standing = house.BallotStanding(topic, START)
    assert sorted(standing["winners"]) == ["Hall", "Library"] and standing["share"] == 0.8


def test_ballot_checks():
    house, people = CreateHouseWithParticipants(3)
    topic = _RankedTopic(house, people)
    for bad in ([], ["Library", "Library"], ["Moon"]):
        try:
            house.CastBallot(topic.id, people[1].id, "Reason.", START, ranking=bad)
            assert False, bad
        except InvalidTopic:
            pass
    try:
        house.CastVote(topic.id, people[1].id, VoteChoice.YES, "Reason.", START)
        assert False
    except InvalidTopic:
        pass
    for kind, extra in ((RANKED, {"seats": 3}), (RANKED, {"seats": 0}), (POINTS, {"points": 0})):
        try:
            house.CreateTopic(people[0].id, Subsection.FORUM, "X", START, poll_question="Q?", vote_kind=kind,
                              choices=["A", "B", "C"], **extra)
            assert False, extra
        except InvalidTopic:
            pass
    try:
        house.CreateTopic(people[0].id, Subsection.FORUM, "X", START, poll_question="Q?", vote_kind=RANKED, choices=["A"])
        assert False
    except InvalidTopic:
        pass


# --- Distribute the Points ----------------------------------------------------------


def test_distribute_the_points_gives_totals_and_no_winner():
    house, people = CreateHouseWithParticipants(4)
    topic = house.CreateTopic(
        people[0].id, Subsection.FORUM, "Budget", START, poll_question="How shall we spend it?",
        vote_kind=POINTS, choices=["Hosting", "Map", "Printing"], points=10,
    )
    house.CastBallot(topic.id, people[0].id, "Hosting first.", START, points={"Hosting": 10})
    house.CastBallot(topic.id, people[1].id, "Spread it.", START, points={"Hosting": 4, "Map": 3, "Printing": 3})
    try:
        house.CastBallot(topic.id, people[2].id, "Too many.", START, points={"Hosting": 11})
        assert False
    except InvalidTopic:
        pass
    try:
        house.CastBallot(topic.id, people[2].id, "None.", START, points={})
        assert False
    except InvalidTopic:
        pass
    standing = house.BallotStanding(topic, START)
    assert standing["totals"] == {"Hosting": 14, "Map": 3, "Printing": 3}
    _Close(house, topic)
    assert topic.result is PollResult.PASSED and topic.outcome["totals"]["Hosting"] == 14


def test_ballots_survive_a_restart(tmp_path):
    house, people = CreateHouseWithParticipants(3)
    topic = _RankedTopic(house, people)
    house.CastBallot(topic.id, people[1].id, "Reason.", START, ranking=["Park", "Hall"])
    conn = persistence.Connect(str(tmp_path / "t.db"))
    for person in people:
        persistence.SaveParticipant(conn, person)
    persistence.SaveTopic(conn, topic)
    again = persistence.LoadHouse(conn).topics[topic.id]
    assert again.vote_kind == RANKED and again.choices == ["Library", "Hall", "Park"]
    assert again.CurrentVote(people[1].id).ranking == ["Park", "Hall"]


# --- Rules Discussions ------------------------------------------------------------------


def test_a_rules_discussion_can_take_its_question_later():
    house, people = CreateHouseWithParticipants(4)
    topic = house.CreateTopic(people[0].id, Subsection.RULES, "Is the Jury bar too low?", START)
    assert not topic.HasPoll()
    try:
        house.AttachQuestion(topic.id, people[1].id, "Raise it?", START)
        assert False, "a Rules Question is a setting or a software change"
    except InvalidTopic:
        pass
    change = RuleChange(Subsection.JURY, "approval_fraction", 0.21)
    house.AttachRulesQuestion(topic.id, people[1].id, START + Days(1), proposed_change=change)
    assert topic.HasPoll() and topic.pollster_id == people[1].id and topic.proposed_change == change
    for person in people:
        house.CastVote(topic.id, person.id, VoteChoice.YES, "Yes.", START + Days(1))
    _Close(house, topic)
    assert house.current_rules[Subsection.JURY].approval_fraction == 0.21


# --- What a Dismissal leaves behind ----------------------------------------------------------


def _Dismiss(house, people, target):
    jury = house.CreateTopic(people[0].id, Subsection.JURY, "", START, target_participant_id=target.id)
    for person in people[:3]:
        house.CastVote(jury.id, person.id, VoteChoice.YES, "Yes.", START)
    return _Close(house, jury)


def test_a_dismissed_initiator_s_conversation_is_withdrawn_if_nobody_else_took_part():
    house, people = CreateHouseWithParticipants(5)
    target = people[4]
    alone = house.CreateTopic(target.id, Subsection.FORUM, "My idea", START, description="Hear me out.")
    joined = house.CreateTopic(target.id, Subsection.FORUM, "Our idea", START, description="Let's talk.")
    house.AddPost(joined.id, target.id, "My own Comment.", START)
    house.AddPost(joined.id, people[1].id, "A reply.", START)
    _Dismiss(house, people, target)
    assert alone.withdrawn and alone.closed and alone.result is None
    assert not joined.closed and joined.title == "Our idea" and joined.description_removed_by
    assert [p.text for p in joined.posts if p.removed_by is None] == ["A reply."]


def test_a_dismissed_pollster_s_question_stays_only_if_someone_voted():
    house, people = CreateHouseWithParticipants(5)
    target = people[4]
    voted = house.CreateTopic(people[1].id, Subsection.FORUM, "Paint", START)
    house.AttachQuestion(voted.id, target.id, "Blue?", START)
    house.CastVote(voted.id, people[2].id, VoteChoice.YES, "Yes.", START)
    quiet = house.CreateTopic(people[1].id, Subsection.FORUM, "Rug", START)
    house.AttachQuestion(quiet.id, target.id, "Red?", START)
    _Dismiss(house, people, target)
    assert voted.HasPoll() and voted.pollster_id == target.id
    assert not quiet.HasPoll() and quiet.pollster_id is None


# --- On the site ------------------------------------------------------------------------------


def test_ranked_choice_and_points_on_the_site(client):
    test_client, app_module = client
    jane, jane_device = Join(test_client, app_module, "janedoe", "Jane Doe")
    resp = test_client.post("/topic/new/forum", data={
        "title": "Gathering", "poll_question": "Where shall we meet?", "vote_kind": "ranked",
        "choices": "Library\nHall\nPark", "seats": "1",
    })
    topic_id = resp.headers["Location"].rsplit("/", 1)[-1]
    topic = app_module.house.topics[topic_id]
    assert topic.vote_kind == "ranked"
    page = _Text(test_client.get(f"/topic/{topic_id}"))
    assert "Ranked Choice" in page and 'name="rank_0"' in page
    i = {c: topic.choices.index(c) for c in topic.choices}
    test_client.post(f"/topic/{topic_id}/vote", data={f"rank_{i['Hall']}": "1", f"rank_{i['Park']}": "2", "comment": "Closest."})
    assert topic.CurrentVote(jane).ranking == ["Hall", "Park"]
    test_client.post(f"/topic/{topic_id}/vote", data={f"rank_{i['Hall']}": "1", f"rank_{i['Park']}": "1", "comment": "Oops."})
    assert topic.CurrentVote(jane).ranking == ["Hall", "Park"]  # two 1sts refused

    resp = test_client.post("/topic/new/forum", data={
        "title": "Budget", "poll_question": "How shall we spend it?", "vote_kind": "points",
        "choices": "Hosting\nMap", "points": "10",
    })
    budget_id = resp.headers["Location"].rsplit("/", 1)[-1]
    budget = app_module.house.topics[budget_id]
    page = _Text(test_client.get(f"/topic/{budget_id}"))
    assert "The boxes start empty" in page and 'value=""' in page
    j = {c: budget.choices.index(c) for c in budget.choices}
    test_client.post(f"/topic/{budget_id}/vote", data={f"points_{j['Hosting']}": "7", f"points_{j['Map']}": "", "comment": "Bills first."})
    assert budget.CurrentVote(jane).points == {"Hosting": 7}


def test_the_new_pages_and_links(client):
    test_client, app_module = client
    front = _Text(test_client.get("/"))
    assert 'href="/words"' in front  # the Glossary, in the About menu
    glossary = _Text(test_client.get("/words"))
    for path in ("/ranked-choice", "/distribute-the-points"):
        assert f'href="{path}"' in glossary  # linked from the Glossary (and each Vote), not the front page
        assert test_client.get(path).status_code == 200
    words = _Text(test_client.get("/words"))
    names = ("Approval", "Contacter", "Rude", "Seasoning Time", "Threshold", "Voter")
    assert all(name in words for name in names)
    rows = [words.index(f"<strong>{name}</strong>") for name in names]
    assert rows == sorted(rows)
    assert "Transgressor" not in words and "Touch" not in words


def test_a_rules_discussion_on_the_site(client):
    test_client, app_module = client
    Join(test_client, app_module, "janedoe", "Jane Doe")
    resp = test_client.post("/topic/new/rules", data={"kind": "discussion", "title": "Is the Jury bar too low?"})
    topic_id = resp.headers["Location"].rsplit("/", 1)[-1]
    topic = app_module.house.topics[topic_id]
    assert not topic.HasPoll()
    page = _Text(test_client.get(f"/topic/{topic_id}"))
    assert "Change a setting" in page
    test_client.post(f"/topic/{topic_id}/question", data={"kind": "setting", "change": "Jury:approval_fraction:21"})
    assert topic.HasPoll() and topic.proposed_change.value == 0.21


def test_archive_searches(client):
    test_client, app_module = client
    jane, jane_device = Join(test_client, app_module, "janedoe", "Jane Doe")
    test_client.get("/logout")
    bob, bob_device = Join(test_client, app_module, "bob", "Bob Roe")
    resp = test_client.post("/topic/new/forum", data={"title": "Paint the hall", "poll_question": "Blue?"})
    topic_id = resp.headers["Location"].rsplit("/", 1)[-1]
    test_client.post(f"/topic/{topic_id}/vote", data={"choice": "Yes", "comment": "Blue is calm."})
    test_client.post(f"/topic/{topic_id}/post", data={"text": "I like the sky."})
    As(test_client, "janedoe", jane_device)
    test_client.get(f"/topic/{topic_id}")
    test_client.post(f"/topic/{topic_id}/vote", data={"choice": "No", "comment": "Too cold."})

    page = _Text(test_client.get("/archive?group=A"))
    assert "2 Members in Group A" in page and "Jane Doe" in page and "Bob Roe" in page
    page = _Text(test_client.get(f"/archive?topic={topic_id}&answer=Yes"))
    assert "1 Member answered Yes" in page and "Blue is calm." in page and "Too cold." not in page
    page = _Text(test_client.get(f"/archive?member={bob}"))
    assert "Conversations Bob Roe started (1)" in page and "I like the sky." in page and "Blue is calm." in page


def test_a_big_conversation_pages_searches_marks_new_and_samples_reasons(client):
    test_client, app_module = client
    jane, jane_device = Join(test_client, app_module, "janedoe", "Jane Doe")
    resp = test_client.post("/topic/new/forum", data={"title": "Paint the hall", "poll_question": "Blue?"})
    topic_id = resp.headers["Location"].rsplit("/", 1)[-1]
    house = app_module.house
    topic = house.topics[topic_id]
    start = topic.created_at
    voters = []
    for i in range(30):
        p = house.RegisterParticipant(f"Voter {i}")
        p.SignForm(signed_date=start.date())
        voters.append(p)
        when = start - dt.timedelta(minutes=60 - i)  # all before Jane first looks
        house.AddPost(topic_id, p.id, f"Comment number {i}", when)
        house.CastVote(topic_id, p.id, VoteChoice.YES if i % 3 else VoteChoice.NO, f"Reason {i}", when)
    page = _Text(test_client.get(f"/topic/{topic_id}"))
    assert "Comment number 29" in page and "Comment number 5" not in page  # the newest 25 of 60
    assert "Show 25 earlier" in page and "35 earlier in all" in page
    assert "Reasons, by answer" in page and "Show all 20" in page
    page = _Text(test_client.get(f"/topic/{topic_id}?show=50"))
    assert "Comment number 5" in page
    page = _Text(test_client.get(f"/topic/{topic_id}?search=number 7"))
    assert "Comment number 7" in page and "Comment number 8" not in page
    page = _Text(test_client.get(f"/topic/{topic_id}?answer=Yes"))
    assert all(f"Reason {i}" in page for i in range(30) if i % 3)
    # Jane looked a moment ago; a new Comment is marked NEW next time.
    house.AddPost(topic_id, voters[0].id, "Something new.", app_module.Now() + dt.timedelta(seconds=5))
    page = _Text(test_client.get(f"/topic/{topic_id}"))
    assert "1 since you last looked" in page and "NEW</span> Voter 0" in page


# --- ID-check companies and the Fiscal Host -------------------------------------


def test_rules_votes_add_and_remove_a_company_and_choose_the_fiscal_host(tmp_path):
    house, people = CreateHouseWithParticipants(4)
    conn = persistence.Connect(str(tmp_path / "c.db"))
    add = house.CreateTopic(people[0].id, Subsection.RULES, None, START, decision={"kind": "company_add", "company": "didit"})
    host = house.CreateTopic(people[0].id, Subsection.RULES, None, START,
                             decision={"kind": "fiscal_host", "name": "Open Source Collective", "url": "https://oscollective.org"})
    assert add.title == "Add didit to the approved ID-check companies" and add.poll_question == "Adopt this change?"
    for topic in (add, host):
        for person in people:
            house.CastVote(topic.id, person.id, VoteChoice.YES, "Yes.", START)
    _Close(house, add)
    for entry in house.event_log:
        persistence.LogEvent(conn, entry)
    assert persistence.ApprovedCompanies(conn, []) == ["didit"]
    assert persistence.FiscalHost(conn)["name"] == "Open Source Collective"

    remove = house.CreateTopic(people[1].id, Subsection.RULES, None, START + Days(60), decision={"kind": "company_remove", "company": "didit"})
    for person in people:
        house.CastVote(remove.id, person.id, VoteChoice.YES, "Yes.", START + Days(60))
    before = len(house.event_log)
    _Close(house, remove)
    for entry in house.event_log[before:]:
        persistence.LogEvent(conn, entry)
    assert persistence.ApprovedCompanies(conn, []) == []


def test_a_rules_question_decides_one_thing():
    house, people = CreateHouseWithParticipants(2)
    try:
        house.CreateTopic(people[0].id, Subsection.RULES, "Two things", START, software_ref="a" * 40,
                          decision={"kind": "company_add", "company": "didit"})
        assert False
    except InvalidTopic as exc:
        assert "decides one thing" in str(exc)
