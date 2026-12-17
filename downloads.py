"""Downloads: everything anyone can already see on the site, as files that
spreadsheets and statistics programs can read (see the design's "Anyone can
download it all").

Two downloads:

* Votes as they stood at any moment: one row per Member with a live Vote, for
  one Conversation or all of them, with what they chose (Yes, Abstain or No,
  their ranking, or their points), their reason, and when.
* Everything: a .zip of CSV files (Members, Conversations, Comments, every
  Vote ever cast, the Rules, the Stewards and their list, the treasury) and
  the public log.

Email addresses, face prints, passkeys, ID-check details and other private
records are never included. Like the site, a Member who is away on a
Dismissal shows as "a Member who is away", and Comments and Votes the Jury
took off stay off.
"""

from __future__ import annotations

import csv
import io
import json
import zipfile

from meetinghouse import POINTS, RANKED, Subsection

AWAY = "a Member who is away"


def _Csv(header, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    writer.writerows(rows)
    return out.getvalue()


def _Name(house, participant_id, now):
    person = house.participants.get(participant_id)
    if person is None:
        return "Meetinghouse" if participant_id == "meetinghouse" else "(unknown)"
    if person.IsDismissed(now):
        return AWAY
    return person.name


def _Iso(value):
    return value.isoformat() if value else ""


def _Removed(house, record, at):
    """Whether the Jury had taken this Vote or Comment off by `at`."""
    if not record.removed_by:
        return False
    jury = house.topics.get(record.removed_by)
    return jury is None or jury.closed_at is None or jury.closed_at <= at


def VoteAsOf(house, topic, participant_id, at):
    """This Member's Vote on `topic` as it stood at `at`, or None."""
    for record in reversed(topic.votes.get(participant_id, [])):
        if record.timestamp > at:
            continue
        if record.revoked and record.revoked_at and record.revoked_at <= at:
            return None
        if _Removed(house, record, at):
            return None
        return record
    return None


def _Answer(topic, record):
    if topic.vote_kind == RANKED:
        return " > ".join(record.ranking or [])
    if topic.vote_kind == POINTS:
        return "; ".join(f"{choice}: {n}" for choice, n in (record.points or {}).items())
    return record.choice.value if record.choice else ""


VOTE_HEADER = ["conversation_id", "conversation", "committee", "group", "how_answered", "member_id", "member",
               "answer", "reason", "voted_at"]


def VotesAt(house, at, now, topic_id=None):
    """CSV text: every Vote live at `at`, for one Conversation or all of them."""
    topics = [house.topics[topic_id]] if topic_id else sorted(house.topics.values(), key=lambda t: t.created_at)
    rows = []
    for topic in topics:
        if not topic.HasPoll() or topic.created_at > at:
            continue
        for participant_id in topic.votes:
            record = VoteAsOf(house, topic, participant_id, at)
            if record is None:
                continue
            name = _Name(house, participant_id, now)
            rows.append([
                topic.id, topic.title, topic.subsection.value, topic.group, topic.vote_kind, "" if name == AWAY else participant_id,
                name, _Answer(topic, record), "" if name == AWAY else record.comment, _Iso(record.timestamp),
            ])
    return _Csv(VOTE_HEADER, rows)


def Everything(house, now, members, log_lines, extra=None):
    """The .zip of everything public, as bytes.

    `members`: [{"id", "town"}] for everyone on record (from the site's own
    tables; no email, face print or ID details). `log_lines`: the public log,
    one JSON object per line. `extra`: {"file.csv": (header, rows)} more
    public tables (Stewards, their list, the treasury).
    """
    files = {}
    towns = {m["id"]: m.get("town", "") for m in members}
    rows = []
    for pid, person in sorted(house.participants.items(), key=lambda kv: kv[1].name.lower()):
        if person.HasLeft():
            status = "left"
        elif person.IsDismissed(now):
            status = "away"
        elif not person.IsParticipant(now):
            status = "paused"
        else:
            status = "member"
        away = status == "away"
        rows.append([
            "" if away else pid, AWAY if away else person.name, "" if away or person.HasLeft() else towns.get(pid, ""),
            house.GroupOf(pid), status,
        ])
    files["members.csv"] = _Csv(["member_id", "name", "town", "group", "status"], rows)

    topics = sorted(house.topics.values(), key=lambda t: t.created_at)
    files["conversations.csv"] = _Csv(
        ["conversation_id", "committee", "group", "title", "opening_words", "initiator", "question", "how_answered",
         "choices", "created_at", "closed_at", "result", "withdrawn"],
        [[
            t.id, t.subsection.value, t.group, t.title,
            "" if t.description_removed_by else (t.description or ""), _Name(house, t.author_id, now),
            t.poll_question or "", t.vote_kind if t.HasPoll() else "", " | ".join(t.choices), _Iso(t.created_at),
            _Iso(t.closed_at), t.result.value if t.result else "", "yes" if t.withdrawn else "",
        ] for t in topics],
    )
    files["comments.csv"] = _Csv(
        ["conversation_id", "member_id", "member", "comment", "at"],
        [[
            t.id, "" if _Name(house, p.participant_id, now) == AWAY else p.participant_id,
            _Name(house, p.participant_id, now), p.text, _Iso(p.timestamp),
        ] for t in topics for p in t.posts if p.removed_by is None and _Name(house, p.participant_id, now) != AWAY],
    )
    vote_rows = []
    for t in topics:
        for participant_id, records in t.votes.items():
            name = _Name(house, participant_id, now)
            if name == AWAY:
                continue
            for r in records:
                if r.removed_by:
                    continue
                vote_rows.append([
                    t.id, t.title, t.subsection.value, t.vote_kind, participant_id, name, _Answer(t, r), r.comment,
                    _Iso(r.timestamp), _Iso(r.revoked_at) if r.revoked else "",
                ])
    files["votes_every_change.csv"] = _Csv(
        ["conversation_id", "conversation", "committee", "how_answered", "member_id", "member", "answer", "reason",
         "voted_at", "withdrawn_at"],
        vote_rows,
    )
    files["votes_now.csv"] = VotesAt(house, now, now)
    files["rules.csv"] = _Csv(
        ["committee", "threshold", "approval", "seasoning_time_days", "minimum_life_days"],
        [[s.value, r.voter_fraction, r.approval_fraction, r.quiet_time.days, r.min_life.days]
         for s, r in house.current_rules.items()],
    )
    for name, (header, rows) in (extra or {}).items():
        files[name] = _Csv(header, rows)
    files["public_log.jsonl"] = "\n".join(log_lines) + "\n"
    files["README.txt"] = README

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files.items():
            z.writestr(name, text)
    return out.getvalue()


README = """Everything anyone can see on Meetinghouse, at the moment you downloaded it.

members.csv              everyone on record: name, town, group and status (member, paused, away, left)
conversations.csv        every Conversation, its Question and its result
comments.csv             every Comment still on the record
votes_now.csv            every Vote as it stands now
votes_every_change.csv   every Vote ever cast, including ones changed or withdrawn later
rules.csv                each Committee's Threshold, Approval, Seasoning Time and Minimum Life
stewards.csv             everyone who has served as a Steward
stewards_list.csv        everything said on the Stewards' list
treasury.csv             every donation and bill
public_log.jsonl         the public log; anyone can recompute its fingerprints (see the log page)

Votes as they stood at any other moment: /download/votes.csv?at=2027-03-01
(add &topic=<conversation id> for one Conversation).

Email addresses, face prints, passkeys, ID-check details and other private
records are never included. A Member who is away on a Dismissal shows as
"a Member who is away".
"""
