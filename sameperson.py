"""Same-person checks after the first round (the design's "When a face matches
a current Member").

When the first Jury round gives no clear answer (neither Yes nor No outnumbers
the other two answers together), the newcomer is not refused yet. They get an
email with the matching Member's photo and a private link: through it they can
send the Jury a photo (with their twin, say, or an old one of the two of them)
and say why they are a different person. Each matching current Member gets an
email with the newcomer's photo and a private link of their own, asking for a
new photo and any comments. Everything sent appears on a second Jury
Conversation, open until 2 weeks pass with nothing new. If that one is still
unclear, the newcomer is refused and can try again a year later.

The private links are long random tokens. Each works only for its own person
and Conversation, and only while that Conversation is open.
"""

from __future__ import annotations

import datetime as dt
import secrets

import mailer
import persistence

# A newcomer refused after the second round can try again after this long.
REFUSAL_WAIT = dt.timedelta(days=365)

SCHEMA = """
CREATE TABLE IF NOT EXISTS same_person_links (
    token TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL,
    participant_id TEXT NOT NULL,
    role TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

NEWCOMER = "newcomer"
MATCH = "match"


def InitSchema(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def NewLink(conn, topic_id, participant_id, role, now):
    InitSchema(conn)
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO same_person_links (token, topic_id, participant_id, role, created_at) VALUES (?, ?, ?, ?, ?)",
        (token, topic_id, participant_id, role, now.isoformat()),
    )
    conn.commit()
    return token


def GetLink(conn, token):
    InitSchema(conn)
    if not token:
        return None
    return conn.execute("SELECT * FROM same_person_links WHERE token = ?", (token,)).fetchone()


def StartSecondRound(house, conn, first, now, site, email_of):
    """Open the second Jury Conversation and email both people their private links.

    `email_of(participant id)` gives someone's email address, or "".
    Returns the new Conversation.
    """
    prev_len = len(house.event_log)
    second = house.CreateSamePersonCheck(
        first.target_participant_id, first.same_as_id, now,
        also=first.also_same_as, round=2, previous_round_id=first.id,
    )
    persistence.SaveTopic(conn, second)
    for entry in house.event_log[prev_len:]:
        persistence.LogEvent(conn, entry)

    newcomer = house.participants[first.target_participant_id]
    matches = [house.participants[pid] for pid in [first.same_as_id, *first.also_same_as] if pid in house.participants]
    names = " and ".join(m.name for m in matches)
    conversation = f"{site}/topic/{second.id}"

    address = email_of(newcomer.id)
    if address:
        token = NewLink(conn, second.id, newcomer.id, NEWCOMER, now)
        photos = "\n".join(f"  {m.name}: {site}/photo/{m.id}" for m in matches)
        mailer.Send(
            address,
            "Your Meetinghouse membership: one more step",
            f"Dear {newcomer.name},\n\n"
            f"The Jury Committee couldn't tell whether you and {names} are the same person, so you aren't a Member yet. "
            "You haven't been refused: there is a second look, and you can help.\n\n"
            f"Here is the photo that matches yours:\n{photos}\n\n"
            "If you have a twin or a look-alike, please send the Jury a photo of the two of you together, or an old photo "
            "with both of you in it, and tell them why you are a different person. Use this private link (it's only for you):\n"
            f"  {site}/same-person/{token}\n\n"
            f"Everything you send appears on the Jury Conversation, which everyone can read:\n  {conversation}\n\n"
            "The Jury has at least 2 weeks to look at it, and every time something new comes in they get 2 more.\n\nMeetinghouse",
        )
    for match in matches:
        if match.HasLeft():
            continue
        address = email_of(match.id)
        if not address:
            continue
        token = NewLink(conn, second.id, match.id, MATCH, now)
        mailer.Send(
            address,
            "Someone joining Meetinghouse looks like you",
            f"Dear {match.name},\n\n"
            f"{newcomer.name} is joining Meetinghouse, and their face closely matches yours. The Jury Committee couldn't tell "
            "whether you are the same person, so they are taking a second look.\n\n"
            f"Here is {newcomer.name}'s photo:\n  {site}/photo/{newcomer.id}\n\n"
            "To help them compare, please send a new photo of yourself, and any comments about the match "
            "(do you know this person? a twin?). Use this private link (it's only for you):\n"
            f"  {site}/same-person/{token}\n\n"
            f"Everything you send appears on the Jury Conversation, which everyone can read:\n  {conversation}\n\nMeetinghouse",
        )
    return second
