"""Groups, circles, and splitting a group."""

from __future__ import annotations

import datetime as dt

import groups
import persistence
import security
from meetinghouse import Subsection, VoteChoice

TOWNS = {  # four towns 30-60 km apart
    "north": (42.90, -76.50),
    "south": (42.10, -76.50),
    "east": (42.50, -75.90),
    "west": (42.50, -77.10),
}


def _Spots(counts):
    spots = {}
    for town, n in counts.items():
        lat, lon = TOWNS[town]
        for i in range(n):
            spots[f"{town}{i:02d}"] = (lat + 0.01 * (i % 3), lon + 0.01 * (i // 3))
    return spots


def test_circles_follow_the_towns():
    circles = groups.Circles(_Spots({"north": 10, "south": 10, "east": 10, "west": 10}))
    assert len(circles) == 4
    assert all(len(c["members"]) == 10 for c in circles)
    assert circles[0]["lat"] > circles[-1]["lat"]  # numbered north to south


def test_a_lone_member_counts_with_the_nearest_circle():
    spots = _Spots({"north": 10, "south": 10})
    spots["stray"] = (42.80, -76.50)  # 10 km south of "north" is still near it
    spots["far"] = (42.50, -76.50)  # alone in the middle
    circles = groups.Circles(spots)
    assert len(circles) == 2 and sum(len(c["members"]) for c in circles) == 22


def test_a_circle_with_more_than_60_percent_is_cut():
    spots = _Spots({"north": 30, "south": 5})
    for i in range(30):  # spread "north" out east to west so it can be cut
        spots[f"north{i:02d}"] = (42.90, -76.80 + 0.02 * i)
    circles = groups.Circles(spots)
    assert all(len(c["members"]) <= 0.6 * 35 for c in circles)


def test_software_ways_and_checking_a_suggestion():
    circles = groups.Circles(_Spots({"north": 10, "south": 10, "east": 10, "west": 10}))
    ways = groups.SoftwareWays(circles)
    assert len(ways) == 2
    for _, first in ways:
        assert groups.CheckWay(first, circles) is None
    north = next(i for i, c in enumerate(circles) if c["lat"] > 42.8)
    assert "40% and 60%" in groups.CheckWay([north], circles, even=True)  # the software's own ways are even
    assert groups.CheckWay([north], circles) is None  # a Member may suggest an uneven way
    assert "at least one circle" in groups.CheckWay([], circles)


def _House(tmp_path, n_per_town=8):
    conn = persistence.Connect(str(tmp_path / "g.db"))
    security.InitSchema(conn)
    groups.InitSchema(conn)
    house = persistence.LoadHouse(conn)
    spots = {}
    t0 = dt.datetime(2027, 1, 1)
    for town, (lat, lon) in TOWNS.items():
        for i in range(n_per_town):
            p = house.RegisterParticipant(f"{town.title()} {i}")
            p.SignForm(signed_date=t0.date())
            security.CreatePendingStatus(conn, p.id)
            security.MarkActivated(conn, p.id, t0)
            spots[p.id] = (lat + 0.01 * (i % 3), lon + 0.01 * (i // 3))
    return house, conn, spots, t0


def test_splitting_a_group_from_start_to_finish(tmp_path):
    house, conn, spots, t0 = _House(tmp_path)
    people = sorted(spots)
    assert groups.CanProposeSplit(house, conn, "A", people[0], t0) is None
    topic = house.CreateTopic(people[0], Subsection.RULES, None, t0, split_group="A")
    assert topic.title == "Should Group A split?" and topic.group == "A"
    split_id = groups.StartDeciding(house, conn, topic, t0, spots.get)
    assert "already deciding" in groups.CanProposeSplit(house, conn, "A", people[1], t0)
    for pid in people[:20]:
        house.CastVote(topic.id, pid, VoteChoice.YES, "It's too big to know each other.", t0)
    house.Tick(t0 + dt.timedelta(weeks=4))
    t1 = t0 + dt.timedelta(weeks=4)
    groups.Tick(house, conn, t1, spots.get)
    split = groups.Split(conn, split_id)
    assert split["phase"] == "suggesting" and len(split["circles"]) == 4
    choices = groups.Choices(conn, split_id)
    assert len(choices) == 2
    # A Member suggests the same as a software way: refused.
    try:
        groups.Suggest(house, conn, split_id, people[0], choices[0]["first_half"], t1)
        assert False
    except groups.SplitError as exc:
        assert "exactly as Choice 1" in str(exc)
    t2 = t1 + dt.timedelta(weeks=3)
    groups.Tick(house, conn, t2, spots.get)
    assert groups.Split(conn, split_id)["phase"] == "rating"
    for pid in people[:5]:
        groups.CastBallot(house, conn, split_id, pid, [choices[1]["id"], choices[0]["id"]], "East and west fits the roads.", t2)
    groups.Tick(house, conn, t2 + dt.timedelta(weeks=3), spots.get)
    split = groups.Split(conn, split_id)
    assert split["phase"] == "done" and split["result"]["winner"] == choices[1]["id"]
    assert sorted(split["result"]["sizes"]) == ["AA", "AB"]
    assert set(house.member_groups.values()) == {"AA", "AB"}
    a_member = people[0]
    assert house.InGroup(a_member, "A") and house.GroupsOf(a_member)[0] == "A"
    # The groups survive a restart, and a new Member is placed by where they live.
    reloaded = persistence.LoadHouse(conn)
    assert reloaded.member_groups == house.member_groups
    newcomer = house.RegisterParticipant("New Person")
    group = groups.PlaceNewMember(house, conn, newcomer.id, TOWNS["east"])
    east_member = next(pid for pid, s in spots.items() if s[1] > -76.0)
    assert group == house.GroupOf(east_member)


def test_a_group_of_two_can_split_but_not_one_of_one(tmp_path):
    house, conn, spots, t0 = _House(tmp_path, n_per_town=5)
    assert groups.CanProposeSplit(house, conn, "A", sorted(spots)[0], t0) is None
    far = groups.Circles({"tokyo": (35.7, 139.7), "ithaca": (42.4, -76.5)})
    assert len(far) == 2 and groups.SoftwareWays(far)  # two people on opposite sides of the earth
    three = groups.Circles({"a": (35.7, 139.7), "b": (42.4, -76.5), "c": (42.5, -76.4)})
    assert groups.SoftwareWays(three)  # three can split, one and two


def test_group_conversations_are_for_their_group_only(tmp_path):
    house, conn, spots, t0 = _House(tmp_path, n_per_town=2)
    people = sorted(spots)
    house.member_groups.update({people[0]: "AA", people[1]: "AA", people[2]: "AB"})
    topic = house.CreateTopic(people[0], Subsection.FORUM, "Our bus stop", t0, poll_question="Ask for a shelter?", group="AA")
    house.CastVote(topic.id, people[1], VoteChoice.YES, "Yes.", t0)
    try:
        house.CastVote(topic.id, people[2], VoteChoice.YES, "Me too.", t0)
        assert False
    except Exception as exc:
        assert "Group AA" in str(exc)
    assert house.MarkRead(topic.id, people[2], t0) is False
    try:
        house.CreateTopic(people[2], Subsection.FORUM, "Not mine", t0, group="AA")
        assert False
    except Exception as exc:
        assert "your own groups" in str(exc)
    # The Initiator can move it to all of A during its first week.
    house.MarkRead(topic.id, people[1], t0)
    house.FlagWrongGroup(topic.id, people[1], t0)
    house.MoveToGroup(topic.id, people[0], "A", t0 + dt.timedelta(days=2))
    assert topic.group == "A" and topic.group_flags == []
    house.CastVote(topic.id, people[2], VoteChoice.YES, "Me too.", t0 + dt.timedelta(days=2))


def _RatingSplit(tmp_path):
    house, conn, spots, t0 = _House(tmp_path)
    people = sorted(spots)
    topic = house.CreateTopic(people[0], Subsection.RULES, None, t0, split_group="A")
    split_id = groups.StartDeciding(house, conn, topic, t0, spots.get)
    for pid in people[:20]:
        house.CastVote(topic.id, pid, VoteChoice.YES, "Too big.", t0)
    house.Tick(t0 + dt.timedelta(weeks=4))
    t1 = t0 + dt.timedelta(weeks=4)
    groups.Tick(house, conn, t1, spots.get)
    t2 = t1 + dt.timedelta(weeks=3)
    groups.Tick(house, conn, t2, spots.get)
    return house, conn, spots, people, split_id, t2


def test_a_split_vote_short_of_the_approval_goes_back_to_suggestions(tmp_path):
    house, conn, spots, people, split_id, t2 = _RatingSplit(tmp_path)
    import dataclasses
    house.current_rules[Subsection.RULES] = dataclasses.replace(house.current_rules[Subsection.RULES], approval_fraction=0.7)
    choices = groups.Choices(conn, split_id)
    for i, pid in enumerate(people[:6]):  # four one way, two the other: 67%, short of 70%
        groups.CastBallot(house, conn, split_id, pid, [choices[0 if i < 4 else 1]["id"]], "This way.", t2)
    t3 = t2 + dt.timedelta(weeks=3)
    groups.Tick(house, conn, t3, spots.get)
    split = groups.Split(conn, split_id)
    assert split["phase"] == "suggesting" and split["result"]["short"]
    assert groups.Ballots(conn, split_id) == [] and set(house.member_groups.values()) <= {"A"}
    groups.Tick(house, conn, t3 + dt.timedelta(weeks=3), spots.get)
    assert groups.Split(conn, split_id)["phase"] == "rating"  # the Vote runs again


def test_a_tie_for_first_goes_to_a_second_vote_then_the_software_picks(tmp_path):
    house, conn, spots, people, split_id, t2 = _RatingSplit(tmp_path)
    choices = groups.Choices(conn, split_id)
    for i, pid in enumerate(people[:6]):  # three each way
        groups.CastBallot(house, conn, split_id, pid, [choices[i % 2]["id"]], "This way.", t2)
    t3 = t2 + dt.timedelta(weeks=3)
    groups.Tick(house, conn, t3, spots.get)
    split = groups.Split(conn, split_id)
    assert split["phase"] == "rating" and split["result"]["tie_rerun"]  # a second Vote, tied ways only
    assert groups.Ballots(conn, split_id) == [] and len(groups.Choices(conn, split_id)) == 2
    for i, pid in enumerate(people[:6]):  # tied again
        groups.CastBallot(house, conn, split_id, pid, [choices[i % 2]["id"]], "Still this way.", t3)
    groups.Tick(house, conn, t3 + dt.timedelta(weeks=3), spots.get)
    split = groups.Split(conn, split_id)
    assert split["phase"] == "done" and split["result"]["tie_broken_by_software"]
    assert set(house.member_groups.values()) == {"AA", "AB"}


def test_a_member_who_moves_proves_the_new_address_and_changes_group(client):
    import persistence
    from testkit import Join, PracticeCheck

    test_client, app_module = client
    jane, _ = Join(test_client, app_module, "janedoe", "Jane Doe")
    app_module.house.member_groups[jane] = "AB"
    persistence.SetMemberGroup(app_module.conn, jane, "AB")
    test_client.post("/account/move", data={"town": "Ithaca", "zip": "14850", "country": "us", "provider": "practice"})
    start = app_module.security.LatestIdSession(app_module.conn, jane, "move")
    assert start is not None
    page = test_client.post(f"/idcheck/practice/{start['id']}", data={"outcome": "approved"}, follow_redirects=True)
    assert b"new address is proved" in page.data
    member = app_module.security.GetMember(app_module.conn, jane)
    assert (member["town"], member["zip"], member["country"]) == ("Ithaca", "14850", "US")
    assert app_module.house.GroupOf(jane) == "A"  # no group has split, so Group A
    assert persistence.LogEntriesOfKind(app_module.conn, "member_moved")


def test_circles_that_cannot_be_split_evenly_are_cut_until_they_can():
    # Three towns far apart, with 25%, 37% and 38% of the Members: no two halves of 40% to 60%.
    spots = {}
    for town, (lat, lon), count in (("north", (45.0, -93.0), 25), ("middle", (40.0, -85.0), 37), ("south", (33.0, -84.0), 38)):
        for n in range(count):
            spots[f"{town}{n:02d}"] = (lat + n * 0.0001, lon)  # a few metres apart, all in one circle
    circles = groups.Circles(spots)
    assert len(circles) > 3 and sum(len(c["members"]) for c in circles) == 100
    assert groups.SoftwareWays(circles)


def test_new_groups_get_animals_from_where_they_live_never_used_twice(tmp_path):
    import animals

    assert animals.Region(42.44, -76.50) == "northeast"  # Ithaca
    assert animals.Region(-33.87, 151.21) == "australia"  # Sydney
    assert animals.Region(35.68, 139.76) == "east_asia"  # Tokyo
    assert animals.Region(-1.29, 36.82) == "east_africa"  # Nairobi
    first = animals.Pick("AB", -33.87, 151.21, set())
    assert first in animals.ANIMALS["australia"]
    assert animals.Pick("AB", -33.87, 151.21, {first}) != first

    house, conn, spots, t0 = _House(tmp_path)
    circles = groups.Circles(spots)
    assert len(circles) >= 2
    half_of = {i: ("AA" if i == 0 else "AB") for i in range(len(circles))}
    groups.NameHalves(conn, circles, half_of, t0)
    names = persistence.GroupNames(conn)
    assert set(names) == {"A", "AA", "AB"} and names["A"] == "People" and names["AA"] != names["AB"]
    # A later group never gets an animal another group has had, even a replaced one.
    persistence.LogEvent(conn, {"kind": "group_named", "at": t0, "group": "AA", "name": "Narwhals", "by": "vote"})
    old = names["AA"]
    assert old in persistence.UsedGroupNames(conn)
    for _ in range(12):
        assert animals.Pick("ABA", 42.44, -76.50, persistence.UsedGroupNames(conn)) != old
    # A second group Voting for a name already taken doesn't get it.
    persistence.LogEvent(conn, {"kind": "group_named", "at": t0, "group": "AB", "name": "Narwhals", "by": "vote"})
    assert persistence.GroupNames(conn)["AB"] == names["AB"]
    try:
        animals.CheckName("people", [])
        assert False
    except ValueError as exc:
        assert "Group A" in str(exc)
    try:
        animals.CheckName("narwhals", persistence.UsedGroupNames(conn))
        assert False
    except ValueError as exc:
        assert "already taken" in str(exc)


def test_a_group_renames_itself_by_a_vote_of_its_own_members(tmp_path):
    from meetinghouse import NotInGroup, Subsection

    house, conn, spots, t0 = _House(tmp_path)
    members = sorted(spots)
    for pid in members[: len(members) // 2]:
        house.member_groups[pid] = "AA"
    for pid in members[len(members) // 2:]:
        house.member_groups[pid] = "AB"
    topic = house.CreateTopic(members[0], Subsection.RULES, None, t0, decision={"kind": "group_name", "group": "AA", "name": "Snowy Owls"})
    assert topic.group == "AA" and topic.title == "Call Group AA the Snowy Owls"
    try:
        house.CreateTopic(members[-1], Subsection.RULES, None, t0, decision={"kind": "group_name", "group": "AA", "name": "Loons"})
        assert False
    except NotInGroup:
        pass
    house._ApplyRuleChange(topic, t0)
    entry = [e for e in house.event_log if e["kind"] == "group_named"][-1]
    assert entry["group"] == "AA" and entry["name"] == "Snowy Owls" and entry["by"] == "vote"
