"""Meetinghouse: an online emulation of a Quaker Meeting for Business.

The Meetinghouse has three subsections that share common Topic/Poll
mechanics: Forum (outside matters), Rules (how Meetinghouse itself
works, including its software), and Jury (temporarily dismissing a
Participant).

Time is passed in explicitly as a `now` argument to every action,
rather than read from the system clock inside this module. A caller
(a web handler, a periodic job, a test) supplies `now`; this keeps the
whole engine deterministic and easy to test by simply constructing
later datetimes, and keeps scheduling, persistence, and delivery of
the Daily Summary as someone else's job.

The design these rules implement is recorded in the "Meetinghouse
Design" document (October 2026). In brief:

Words. The design document's words differ from some names in this
code, which predate them. In code a `Topic` is a Conversation, a
`subsection` is a Committee, a `DiscussionPost` is a Comment, the
`poll_question` is the Question, `quiet_time` is the Seasoning Time,
`topic.readers` are the Contacters, `voter_fraction` is the Threshold
and `approval_fraction` the Approval.

* Forum Questions are answered Yes / Abstain / No (Abstain, "standing
  aside", counts with Yes), by Ranked Choice, or by Distribute the
  Points, as the Pollster chooses. Rules and Jury votes are Yes / No.
* A Forum or Rules Conversation may start without a Question; any
  Contacter may attach one later and becomes its Pollster. Jury
  Conversations always start with one, asked by their Initiator.
* A Conversation closes once its Question has been attached for its
  Minimum Life and it has then gone without new activity for its
  Seasoning Time. Each person's first 5 votes and first 5 Comments
  restart that clock; after that they still count but no longer keep
  the Conversation open. A Comment nearly identical to one the same
  person already made there uses up one of their 5 but never restarts
  it. A Conversation without a Question never closes.
* The Threshold is Voters / Contacters. A Contacter is a current
  Member who has Touched the Conversation (opened it, commented or
  voted). A paused Member (yearly check lapsed: a year and 3 weeks
  since the last one) is not a Contacter and
  their Votes don't count until they return; then all of it comes back.
* A Rules Conversation changes ONE setting (Threshold or Approval) of
  one Committee, by at most 5% of its current value or 5% of what is
  left up to 100%, whichever is smaller, in tenths of a percent (always
  at least 0.1 point), so it nears 0% or 100% but never reaches them; only
  one open Conversation per setting at a time. Seasoning Time and
  Minimum Life are fixed. A Rules Conversation may instead approve a
  software change.
* Only one Jury Topic per person may be open. A passed one dismisses
  the person (2 weeks, doubling each time, never permanently); their
  Comments, Votes and Contacter status come off every open Topic, whose
  quiet clock restarts and which then carry a note naming them. A
  Conversation they started keeps its Title if anyone else took part
  (otherwise it is withdrawn); a Question they attached stays if anyone
  has Voted (otherwise it comes off). When the dismissal ends they
  return quietly, with all rights; old Comments and Votes stay removed.
* A Topic/Poll with no Readers, or no live votes, FAILS rather than
  raising an error.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import difflib
import math
import re
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional


class Subsection(Enum):
    """Which of the Meetinghouse's three subsections a Topic belongs to."""

    FORUM = "Forum"
    RULES = "Rules"
    JURY = "Jury"


class VoteChoice(Enum):
    """The ways a Participant may Vote on a Poll (Abstain: Forum only)."""

    YES = "Yes"
    ABSTAIN = "Abstain"
    NO = "No"


class PollResult(Enum):
    """The outcome of an evaluated Poll."""

    PASSED = "PASSED"
    FAILED = "FAILED"


# Each person's first RESTART_LIMIT votes, and separately their first
# RESTART_LIMIT discussion posts, restart a Topic's quiet clock.
RESTART_LIMIT = 5

# Two posts by the same person on the same Topic at least this similar
# (after ignoring case, punctuation and spacing) count as near-identical.
NEAR_IDENTICAL_RATIO = 0.9

# A Rules Conversation may move a setting by at most this share of its
# current value, or of what is left up to 100%, whichever is smaller.
RULE_STEP = 0.05

# The settings a Rules Conversation may change, and their names.
SETTING_NAMES = {"voter_fraction": "Threshold", "approval_fraction": "Approval"}

# Settings move in tenths of a percent, at least one tenth per Vote, and
# never reach 0% or 100%: the step shrinks as a number nears either end.
SETTING_MIN = 0.001
SETTING_MAX = 0.999
SETTING_LIMITS = {
    (subsection, setting): (SETTING_MIN, SETTING_MAX)
    for subsection in Subsection
    for setting in SETTING_NAMES
}


def StepSize(current):
    """How far one Vote may move a setting at `current` (a fraction), as a fraction:
    5% of it or 5% of what is left up to 100%, whichever is smaller, and at least 0.1 point."""
    return max(0.001, min(RULE_STEP * current, RULE_STEP * (1 - current)))


def AllowedRange(current, low=SETTING_MIN, high=SETTING_MAX):
    """The lowest and highest values, in percent to one decimal place, that one Vote
    may move a setting at `current` to. 66.7% gives (65.1, 68.3); 25% gives (23.8, 26.2)."""
    step = StepSize(current)
    down = math.ceil(round((current - step) * 1000, 6)) / 10
    up = math.floor(round((current + step) * 1000, 6)) / 10
    return max(down, round(low * 100, 1)), min(up, round(high * 100, 1))


def AllowedValues(current, low=SETTING_MIN, high=SETTING_MAX):
    """Every tenth of a percent a setting at `current` may change to, as fractions."""
    lo, hi = AllowedRange(current, low, high)
    tenths = range(round(lo * 10), round(hi * 10) + 1)
    return [t / 1000 for t in tenths if abs(t / 1000 - current) > 1e-9]

_EPSILON = 1e-9


def UtcNow():
    """The current time in UTC, without a time-zone label (how every time here is stored)."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def Percent(fraction):
    """Format a fraction the way people read it: 0.667 -> '66.7%', 0.5 -> '50%'."""
    text = f"{fraction * 100:.1f}"
    return (text[:-2] if text.endswith(".0") else text) + "%"


class MeetinghouseError(Exception):
    """Base class for every domain error this module raises."""


class NotAParticipant(MeetinghouseError):
    """Raised when a person without a current, signed form tries to act."""


class ParticipantDismissed(MeetinghouseError):
    """Raised when a currently-dismissed Participant tries to act."""


class TopicClosed(MeetinghouseError):
    """Raised when an action targets a Topic that has already closed."""


class NoPollOnTopic(MeetinghouseError):
    """Raised when a Vote is attempted on a Topic that carries no Poll."""


class InvalidTopic(MeetinghouseError):
    """Raised when a Topic is created without the fields its subsection requires."""


class NotInGroup(InvalidTopic):
    """Raised when someone outside a Conversation's group tries to take part in it."""


class InvalidRuleChange(InvalidTopic):
    """Raised when a proposed Rules change is out of bounds or too big a step."""


class DuplicateTopic(InvalidTopic):
    """Raised when an open Topic about the same thing already exists."""

    def __init__(self, message, existing_topic_id):
        super().__init__(message)
        self.existing_topic_id = existing_topic_id


@dataclass(frozen=True)
class RuleConfig:
    """The Rule governing one subsection.

    A Topic captures a snapshot of its subsection's RuleConfig at the
    moment it is created, and follows that snapshot for its entire
    lifetime, even if the Rule changes while the Topic is still open.
    """

    quiet_time: dt.timedelta
    min_life: dt.timedelta
    voter_fraction: float
    approval_fraction: float

    def __post_init__(self):
        if not 0 <= self.voter_fraction <= 1:
            raise ValueError("voter_fraction must be in [0, 1]")
        if not 0 <= self.approval_fraction <= 1:
            raise ValueError("approval_fraction must be in [0, 1]")


@dataclass(frozen=True)
class RuleChange:
    """What a Rules Topic proposes: one setting of one subsection, to one value."""

    subsection: Subsection
    setting: str
    value: float

    def Describe(self):
        return f"{self.subsection.value} {SETTING_NAMES.get(self.setting, self.setting)}"


# Fixed for every Committee: no Rules vote can change these.
# Who starts the Conversations the site starts by itself (same-person checks).
MEETINGHOUSE_ID = "meetinghouse"
# A same-person Question ("Are these the same person?") is answered Yes,
# No or "I can't tell", each counted on its own. It closes once 2 weeks pass
# with no new Vote, and has no Threshold. Yes wins if it outnumbers No and
# "I can't tell" together; No wins the same way; fewer than 3 Votes lets the
# newcomer in; anything else goes to a second round.
SAME_PERSON_TIME = dt.timedelta(weeks=2)
SAME_PERSON_MIN_VOTES = 3

# How a Question is answered. Forum Pollsters choose; elsewhere it's Yes or No.
YES_NO = "yes_no"
RANKED = "ranked"
POINTS = "points"
VOTE_KINDS = {YES_NO: "Yes, Abstain or No", RANKED: "Ranked Choice", POINTS: "Distribute the Points"}
MAX_CHOICES = 20
MAX_POINTS = 10000

SEASONING_TIME = dt.timedelta(weeks=3)
MINIMUM_LIFE = dt.timedelta(weeks=3)

# A Member's yearly check is due a year after the last one; they are paused
# only once a further RENEWAL_GRACE has passed without it.
RENEWAL_YEAR = dt.timedelta(days=365)
RENEWAL_GRACE = dt.timedelta(weeks=3)


def DefaultRules():
    """Build the starting RuleConfig for each subsection, per the spec."""
    return {
        Subsection.FORUM: RuleConfig(
            quiet_time=SEASONING_TIME,
            min_life=MINIMUM_LIFE,
            voter_fraction=1 / 4,
            approval_fraction=2 / 3,
        ),
        Subsection.RULES: RuleConfig(
            quiet_time=SEASONING_TIME,
            min_life=MINIMUM_LIFE,
            voter_fraction=1 / 2,
            approval_fraction=51 / 100,
        ),
        Subsection.JURY: RuleConfig(
            quiet_time=SEASONING_TIME,
            min_life=MINIMUM_LIFE,
            voter_fraction=1 / 5,
            approval_fraction=1 / 5,
        ),
    }


@dataclass
class ParticipationForm:
    """A signed participation form (or its online equivalent)."""

    signed_date: dt.date
    scan_ref: str = ""
    id: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass
class Dismissal:
    """One period of temporary dismissal, imposed by a passed Jury Poll."""

    start: dt.datetime
    end: dt.datetime
    ordinal: int
    topic_id: str


@dataclass
class Participant:
    """A person who has signed a participation form for the Meetinghouse."""

    name: str
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    forms: List[ParticipationForm] = field(default_factory=list)
    dismissals: List[Dismissal] = field(default_factory=list)
    # When they left Meetinghouse, if they did. Leaving is for good; to come
    # back they join again as a new Member.
    left_at: Optional[dt.datetime] = None

    def HasLeft(self):
        return self.left_at is not None

    def SignForm(self, signed_date, scan_ref=""):
        """Record a freshly signed participation form."""
        form = ParticipationForm(signed_date=signed_date, scan_ref=scan_ref)
        self.forms.append(form)
        return form

    def LatestFormDate(self):
        """Return the date of this Participant's most recently signed form."""
        if not self.forms:
            return None
        return max(form.signed_date for form in self.forms)

    def HasCurrentForm(self, now):
        """Return whether the latest yearly check is less than a year old,
        or the year ran out less than RENEWAL_GRACE (3 weeks) ago."""
        latest_date = self.LatestFormDate()
        if latest_date is None:
            return False
        return now.date() - latest_date <= RENEWAL_YEAR + RENEWAL_GRACE

    def IsDismissed(self, now):
        """Return whether this Participant is currently under dismissal."""
        return any(dismissal.start <= now < dismissal.end for dismissal in self.dismissals)

    def CurrentDismissal(self, now):
        """Return the Dismissal in effect right now, if any."""
        for dismissal in self.dismissals:
            if dismissal.start <= now < dismissal.end:
                return dismissal
        return None

    def NextDismissalDuration(self):
        """Return how long a new dismissal would last: 2 weeks, doubling each time."""
        if not self.dismissals:
            return dt.timedelta(weeks=2)
        most_recent = self.dismissals[-1]
        return (most_recent.end - most_recent.start) * 2

    def IsParticipant(self, now):
        """Return whether this person currently holds valid Participant status."""
        return not self.HasLeft() and self.HasCurrentForm(now)

    def IsActive(self, now):
        """Return whether this person may currently vote, comment, or author."""
        return self.IsParticipant(now) and not self.IsDismissed(now)


@dataclass
class VoteRecord:
    """One Vote, with its required explanatory comment.

    Revoking a Vote sets `revoked`; a dismissal sets `removed_by` (the
    Jury Topic's id). Either way the record stays in the archive.
    """

    participant_id: str
    choice: Optional[VoteChoice]
    comment: str
    timestamp: dt.datetime
    revoked: bool = False
    revoked_at: Optional[dt.datetime] = None
    removed_by: Optional[str] = None
    # A Ranked Choice ballot: choices, most preferred first.
    ranking: Optional[List[str]] = None
    # A Distribute the Points ballot: {choice: points}.
    points: Optional[Dict[str, int]] = None

    def IsLive(self):
        return not self.revoked and self.removed_by is None


@dataclass
class DiscussionPost:
    """One contribution to a Topic's discussion, separate from voting.

    `extended` records whether it restarted the quiet clock;
    `near_identical_to` is the time of the same person's earlier post
    it nearly repeats, if any.
    """

    participant_id: str
    text: str
    timestamp: dt.datetime
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    extended: bool = False
    near_identical_to: Optional[dt.datetime] = None
    # The Jury Conversation whose Dismissal took this Comment off, if one did.
    removed_by: Optional[str] = None


@dataclass
class DismissalNote:
    """Shown on a Topic whose tally changed because someone was dismissed."""

    participant_id: str
    jury_topic_id: str
    at: dt.datetime
    removed_choice: Optional[VoteChoice] = None


@dataclass
class Topic:
    """A named subject of discussion, with an optional Poll to vote on."""

    id: str
    subsection: Subsection
    author_id: str
    title: str
    description: Optional[str]
    poll_question: Optional[str]
    created_at: dt.datetime
    rules: RuleConfig
    target_subsection: Optional[Subsection] = None
    target_participant_id: Optional[str] = None
    proposed_change: Optional[RuleChange] = None
    software_ref: Optional[str] = None
    readers: Dict[str, dt.datetime] = field(default_factory=dict)
    votes: Dict[str, List[VoteRecord]] = field(default_factory=dict)
    posts: List[DiscussionPost] = field(default_factory=list)
    restarts: Dict[str, Dict[str, int]] = field(default_factory=dict)
    dismissal_notes: List[DismissalNote] = field(default_factory=list)
    dismissal_effects: List[dict] = field(default_factory=list)
    closed: bool = False
    closed_at: Optional[dt.datetime] = None
    result: Optional[PollResult] = None
    last_activity_at: dt.datetime = field(default=None)
    pollster_id: Optional[str] = None
    question_attached_at: Optional[dt.datetime] = None
    # Members already asked "Would you like to vote?" here (asked once each).
    asked_to_vote: List[str] = field(default_factory=list)
    # A same-person check: "Is target_participant_id (joining) the same person
    # as same_as_id?" Yes / No / "I can't tell" (stored as ABSTAIN).
    same_as_id: Optional[str] = None
    # The group a Conversation belongs to: "A" is all of Meetinghouse; after a
    # split, "AA" and "AB" are its halves, and so on. Only the group's Members
    # can be its Contacters and Vote. A split Conversation ("Should Group X
    # split?") names the group in split_group.
    group: str = "A"
    split_group: Optional[str] = None
    group_flags: List[str] = field(default_factory=list)
    # How the Question is answered (YES_NO, RANKED or POINTS), and for the
    # last two its choices, how many win (Ranked Choice) and how many points
    # each Voter gives (Distribute the Points).
    vote_kind: str = YES_NO
    choices: List[str] = field(default_factory=list)
    seats: int = 1
    points: int = 0
    # What the count found when it closed: Ranked Choice winners and their
    # share, Distribute the Points totals, or a same-person answer.
    outcome: dict = field(default_factory=dict)
    # Withdrawn: its Initiator was Dismissed before anyone else took part.
    withdrawn: bool = False
    # A Rules Question deciding something other than a setting or software:
    # {"kind": "company_add" | "company_remove", "company": name} for the
    # approved ID-check companies, or {"kind": "fiscal_host", "name": ...,
    # "url": ...} for the Fiscal Host. Each is a Yes-or-No Rules Vote.
    decision: Optional[dict] = None
    # Ranked Choice: how many times a tie re-opened the Vote among the tied
    # choices (once at most; a second tie names all the tied winners).
    tie_reruns: int = 0
    # The Jury Conversation whose Dismissal took the Initiator's opening words off.
    description_removed_by: Optional[str] = None
    # Same-person checks: everyone else whose face matched, which round this is,
    # the first round's Conversation, and what the two people sent the Jury.
    also_same_as: List[str] = field(default_factory=list)
    round: int = 1
    previous_round_id: Optional[str] = None
    evidence: List[dict] = field(default_factory=list)

    def __post_init__(self):
        if self.last_activity_at is None:
            self.last_activity_at = self.created_at
        if self.poll_question is not None and self.question_attached_at is None:
            self.question_attached_at = self.created_at
        if self.poll_question is not None and self.pollster_id is None:
            self.pollster_id = self.author_id

    def HasPoll(self):
        """Return whether this Topic carries a Poll question."""
        return self.poll_question is not None

    def IsBallot(self):
        """Whether Votes here are Ranked Choice or Distribute the Points ballots."""
        return self.vote_kind in (RANKED, POINTS)

    def AllowedChoices(self):
        """Forum keeps Abstain ("standing aside"); Rules and Jury are Yes or No."""
        if self.subsection is Subsection.FORUM or self.same_as_id:
            return [VoteChoice.YES, VoteChoice.ABSTAIN, VoteChoice.NO]
        return [VoteChoice.YES, VoteChoice.NO]

    def CurrentVote(self, participant_id):
        """Return the given Participant's live Vote (not revoked, not removed), if any."""
        for record in reversed(self.votes.get(participant_id, [])):
            if record.IsLive():
                return record
            if record.removed_by is not None:
                return None
        return None

    def RawVotes(self):
        """Return every Participant's live Vote, ignoring dismissal status."""
        results = []
        for participant_id in self.votes:
            record = self.CurrentVote(participant_id)
            if record is not None:
                results.append(record)
        return results

    def RestartsUsed(self, participant_id, kind):
        """How many of this person's votes ('votes') or posts ('posts') restarted the clock."""
        return self.restarts.get(participant_id, {}).get(kind, 0)

    def RestartsLeft(self, participant_id, kind):
        return max(0, RESTART_LIMIT - self.RestartsUsed(participant_id, kind))


def _Normalize(text):
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


def NearlyIdentical(a, b):
    """Whether two posts say essentially the same thing in essentially the same words."""
    na, nb = _Normalize(a), _Normalize(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= NEAR_IDENTICAL_RATIO


DECISION_KINDS = ("company_add", "company_remove", "fiscal_host", "group_name")


def CheckDecision(decision):
    """Check the shape of a company or Fiscal Host decision; return it tidied."""
    if not isinstance(decision, dict) or decision.get("kind") not in DECISION_KINDS:
        raise InvalidTopic("Choose what the Rules Question decides.")
    if decision["kind"] == "group_name":
        group = (decision.get("group") or "").strip()
        name = " ".join((decision.get("name") or "").split())
        if not group or group == "A":
            raise InvalidTopic("Choose which group to rename. Group A, all of Meetinghouse, has no animal name.")
        if not re.fullmatch(r"[A-Za-z][A-Za-z '\-]{1,29}", name):
            raise InvalidTopic("A group's name is 2 to 30 letters, and may have spaces, hyphens and apostrophes.")
        return {"kind": "group_name", "group": group, "name": name}
    if decision["kind"] == "fiscal_host":
        name = (decision.get("name") or "").strip()
        if not name:
            raise InvalidTopic("Name the Fiscal Host.")
        return {"kind": "fiscal_host", "name": name, "url": (decision.get("url") or "").strip()}
    company = (decision.get("company") or "").strip()
    if not company:
        raise InvalidTopic("Name the ID-check company.")
    return {"kind": decision["kind"], "company": company}


def DescribeDecision(decision):
    if decision["kind"] == "company_add":
        return f"Add {decision['company']} to the approved ID-check companies"
    if decision["kind"] == "company_remove":
        return f"Remove {decision['company']} from the approved ID-check companies"
    if decision["kind"] == "group_name":
        return f"Call Group {decision['group']} the {decision['name']}"
    return f"Make {decision['name']} the Fiscal Host"


class Meetinghouse:
    """The engine coordinating Participants, Topics, Polls, and Rules."""

    def __init__(self, rules=None):
        self.participants: Dict[str, Participant] = {}
        self.topics: Dict[str, Topic] = {}
        self.current_rules: Dict[Subsection, RuleConfig] = rules or DefaultRules()
        self.event_log: List[dict] = []
        # Which group each Member is in (their own smallest group); "A" if not listed.
        self.member_groups: Dict[str, str] = {}

    # --- Groups -------------------------------------------------------------------

    def GroupOf(self, participant_id):
        return self.member_groups.get(participant_id, "A")

    def InGroup(self, participant_id, group):
        """A Member belongs to their own group and every group above it."""
        return self.GroupOf(participant_id).startswith(group or "A")

    def GroupsOf(self, participant_id):
        """Every group this Member belongs to, the whole Meetinghouse first."""
        own = self.GroupOf(participant_id)
        return [own[:n] for n in range(1, len(own) + 1)]

    def _RequireInGroup(self, topic, participant_id):
        if not self.InGroup(participant_id, topic.group):
            raise NotInGroup(f"This Conversation is for Group {topic.group}; only its Members can take part.")

    def OpenSplitTopicFor(self, group):
        for topic in self.topics.values():
            if not topic.closed and topic.split_group == group:
                return topic
        return None

    def RegisterParticipant(self, name):
        """Create and track a new Participant, with no signed form yet."""
        participant = Participant(name=name)
        self.participants[participant.id] = participant
        return participant

    def Leave(self, participant_id, now):
        """A Member leaves Meetinghouse, for good.

        Their Comments and Votes come off every open Conversation, with no
        note naming them, and Seasoning Time starts over in each one where
        they had a Comment or a Vote, so everyone can see the change and
        respond. That holds even if they had used up their 5.

        A Conversation they started, or attached the Question to, goes on:
        its Title, opening words and Question stay, under their name.
        Closed Conversations are untouched. A Jury Conversation about them
        goes on to its result.

        Returns the open Conversations that changed.
        """
        participant = self.participants.get(participant_id)
        if participant is None or participant.HasLeft():
            return []
        participant.left_at = now
        changed = []
        for topic in self.topics.values():
            if topic.closed:
                continue
            had_vote = participant_id in topic.votes
            posts = [post for post in topic.posts if post.participant_id == participant_id]
            topic.votes.pop(participant_id, None)
            topic.posts = [post for post in topic.posts if post.participant_id != participant_id]
            topic.readers.pop(participant_id, None)
            topic.restarts.pop(participant_id, None)
            if had_vote or posts:
                topic.last_activity_at = now
                changed.append(topic)
        self._Log("member_left", now, participant_id=participant_id, changed_topic_ids=[t.id for t in changed])
        return changed

    def _RequireActive(self, participant_id, now):
        """Return the named Participant, raising if they may not currently act."""
        participant = self.participants.get(participant_id)
        if participant is None or not participant.IsParticipant(now):
            raise NotAParticipant(f"{participant_id} is not a current Participant")
        if participant.IsDismissed(now):
            dismissal = participant.CurrentDismissal(now)
            raise ParticipantDismissed(
                f"{participant.name} is dismissed until {dismissal.end.isoformat()}"
            )
        return participant

    # --- Rules changes ----------------------------------------------------------

    def CheckRuleChange(self, change):
        """Raise InvalidRuleChange unless `change` may be proposed right now."""
        if change.setting not in SETTING_NAMES:
            raise InvalidRuleChange(
                "Only the Threshold and the Approval can be changed; Seasoning Time and Minimum Life are fixed."
            )
        low, high = SETTING_LIMITS[(change.subsection, change.setting)]
        current = getattr(self.current_rules[change.subsection], change.setting)
        name = change.Describe()
        if not low - _EPSILON <= change.value <= high + _EPSILON:
            raise InvalidRuleChange(f"{name} can come close to 0% or 100%, but never reach them.")
        if abs(change.value * 1000 - round(change.value * 1000)) > 1e-6:
            raise InvalidRuleChange(f"{name} is changed in tenths of a percent, such as 65.1% or 68.3%.")
        if abs(change.value - current) < _EPSILON:
            raise InvalidRuleChange(f"{name} is already {Percent(current)}.")
        lo, hi = AllowedRange(current, low, high)
        if not lo - 1e-6 <= change.value * 100 <= hi + 1e-6:
            raise InvalidRuleChange(
                f"{name} can change by at most 5% of its value, or 5% of what is left up to 100%, "
                f"whichever is smaller, at a time: it is {Percent(current)} now, "
                f"so this Conversation can propose {lo:g}% to {hi:g}%."
            )

    def OpenRulesTopicFor(self, subsection, setting):
        for topic in self.topics.values():
            change = topic.proposed_change
            if (
                not topic.closed
                and topic.subsection is Subsection.RULES
                and change is not None
                and change.subsection is subsection
                and change.setting == setting
            ):
                return topic
        return None

    def OpenJuryTopicFor(self, participant_id):
        for topic in self.topics.values():
            if not topic.closed and topic.subsection is Subsection.JURY and topic.target_participant_id == participant_id:
                return topic
        return None

    # --- Topics, reading, voting, discussion ------------------------------------

    def CreateTopic(
        self,
        author_id,
        subsection,
        title,
        now,
        description=None,
        poll_question=None,
        target_subsection=None,
        target_participant_id=None,
        proposed_change=None,
        software_ref=None,
        decision=None,
        group="A",
        split_group=None,
        vote_kind=YES_NO,
        choices=None,
        seats=1,
        points=None,
    ):
        """Author a new Topic, enforcing each subsection's required fields."""
        author = self._RequireActive(author_id, now)
        group = group or "A"
        if not self.InGroup(author.id, group):
            raise NotInGroup(f"You can start a Conversation only in your own groups, not Group {group}.")

        if subsection is Subsection.RULES and split_group:
            # "Should Group X split?" Each group decides its own split.
            if not self.InGroup(author.id, split_group):
                raise NotInGroup(f"Only Members of Group {split_group} can propose splitting it.")
            existing = self.OpenSplitTopicFor(split_group)
            if existing is not None:
                raise DuplicateTopic(
                    f"There's already an open Conversation about splitting Group {split_group} — join that one instead.",
                    existing.id,
                )
            group = split_group
            title = f"Should Group {split_group} split?"
            poll_question = f"Do we split Group {split_group} into two groups?"
            proposed_change = software_ref = decision = None
        elif subsection is Subsection.RULES and isinstance(decision, dict) and decision.get("kind") == "group_name":
            # A group renames itself: only its own Members decide.
            decision = CheckDecision(decision)
            if not self.InGroup(author.id, decision["group"]):
                raise NotInGroup(f"Only Members of Group {decision['group']} can propose its name.")
            group = decision["group"]
            title = title or DescribeDecision(decision)
            poll_question = f"Shall Group {decision['group']} be called the {decision['name']}?"
            proposed_change = software_ref = None
            target_subsection = None
        elif subsection is Subsection.RULES:
            group = "A"  # the Rules are global, decided by all of Meetinghouse
            if sum(x is not None and x != "" for x in (proposed_change, software_ref, decision)) > 1:
                raise InvalidTopic(
                    "A Rules Question decides one thing: one setting, one software change, "
                    "one ID-check company, or the Fiscal Host."
                )
            if decision is not None:
                decision = CheckDecision(decision)
                title = title or DescribeDecision(decision)
            if proposed_change is not None:
                existing = self.OpenRulesTopicFor(proposed_change.subsection, proposed_change.setting)
                if existing is not None:
                    raise DuplicateTopic(
                        f"There's already an open Conversation about {proposed_change.Describe()} "
                        "— join that one instead.",
                        existing.id,
                    )
                self.CheckRuleChange(proposed_change)
                target_subsection = proposed_change.subsection
                current = getattr(self.current_rules[proposed_change.subsection], proposed_change.setting)
                title = title or (
                    f"Change {proposed_change.Describe()} from {Percent(current)} to {Percent(proposed_change.value)}"
                )
            else:
                target_subsection = None
            # Without a change or software to approve, it is a Discussion; a
            # Question can be attached later.
            poll_question = "Adopt this change?" if (proposed_change or software_ref or decision) else None
        if subsection is Subsection.JURY:
            if target_participant_id is None or target_participant_id not in self.participants:
                raise InvalidTopic("A Jury Conversation must name an existing Member.")
            existing = self.OpenJuryTopicFor(target_participant_id)
            if existing is not None:
                raise DuplicateTopic(
                    f"There's already an open Jury Conversation about {self.participants[target_participant_id].name} "
                    "— join that one instead.",
                    existing.id,
                )
            poll_question = "Do we dismiss them?"
            title = self.participants[target_participant_id].name
        if poll_question is not None and not poll_question.strip():
            poll_question = None
        if not title or not title.strip():
            raise InvalidTopic("Every Conversation needs a Title.")
        ballot = {}
        if poll_question is not None and subsection is Subsection.FORUM:
            ballot = self._CheckBallotKind(vote_kind, choices, seats, points)
        elif vote_kind not in (None, YES_NO):
            raise InvalidTopic("Ranked Choice and Distribute the Points are for Forum Questions.")

        topic = Topic(
            id=str(uuid.uuid4()),
            subsection=subsection,
            author_id=author.id,
            title=title,
            description=description,
            poll_question=poll_question,
            created_at=now,
            rules=self.current_rules[subsection],
            target_subsection=target_subsection,
            target_participant_id=target_participant_id,
            proposed_change=proposed_change,
            software_ref=software_ref or None,
            decision=decision if subsection is Subsection.RULES else None,
            pollster_id=author.id if poll_question else None,
            question_attached_at=now if poll_question else None,
            group=group,
            split_group=split_group if subsection is Subsection.RULES else None,
            **ballot,
        )
        self.topics[topic.id] = topic
        self._Log("topic_created", now, topic_id=topic.id, author_id=author.id, group=group)
        self.MarkRead(topic.id, author.id, now)
        return topic

    def _CheckBallotKind(self, vote_kind, choices, seats, points):
        """Check a Forum Pollster's choice of how the Question is answered; return the Topic fields."""
        vote_kind = vote_kind or YES_NO
        if vote_kind not in VOTE_KINDS:
            raise InvalidTopic("Choose how the Question is answered.")
        if vote_kind == YES_NO:
            return {"vote_kind": YES_NO}
        cleaned = []
        for choice in choices or []:
            choice = " ".join(str(choice).split())
            if choice and choice.lower() not in (c.lower() for c in cleaned):
                cleaned.append(choice)
        if len(cleaned) < 2:
            raise InvalidTopic("List at least two different choices.")
        if len(cleaned) > MAX_CHOICES:
            raise InvalidTopic(f"List at most {MAX_CHOICES} choices.")
        if vote_kind == RANKED:
            try:
                seats = int(1 if seats in (None, "") else seats)
            except (TypeError, ValueError):
                raise InvalidTopic("Say how many choices will win.")
            if not 1 <= seats < len(cleaned):
                raise InvalidTopic("The number of winners must be at least 1 and fewer than the number of choices.")
            return {"vote_kind": RANKED, "choices": cleaned, "seats": seats}
        try:
            points = int(points)
        except (TypeError, ValueError):
            raise InvalidTopic("Say how many points each Voter has to give.")
        if not 1 <= points <= MAX_POINTS:
            raise InvalidTopic(f"Each Voter's points must be between 1 and {MAX_POINTS}.")
        return {"vote_kind": POINTS, "choices": cleaned, "points": points}

    def OpenSamePersonCheck(self, newcomer_id):
        for topic in self.topics.values():
            if not topic.closed and topic.same_as_id and topic.target_participant_id == newcomer_id:
                return topic
        return None

    def CreateSamePersonCheck(self, newcomer_id, member_id, now, also=(), round=1, previous_round_id=None):
        """The site's own Jury Conversation when a newcomer's face still matches
        someone's after a new selfie: "Are these the same person?".

        `member_id` is the closest match and `also` anyone else who matched.
        Round 2 follows a first round that ended without a clear answer, with
        whatever the two people send the Jury.
        """
        existing = self.OpenSamePersonCheck(newcomer_id)
        if existing is not None:
            return existing
        newcomer = self.participants[newcomer_id]
        member = self.participants[member_id]
        others = [pid for pid in also if pid != member_id and pid in self.participants]
        names = " and ".join([member.name] + [self.participants[pid].name for pid in others])
        question = f"Is {newcomer.name} (joining) the same person as {names}?"
        description = (
            f"{newcomer.name} passed their ID check, but their face closely matches {names}'s, "
            "even after a new selfie. Software can't tell twins or look-alikes from one person joining twice, "
            "so the Meeting decides. Yes: they are the same person. No: they are different people. "
            "If you can't tell, say so. Each answer is counted on its own; the Conversation closes once "
            "2 weeks pass with no new Vote."
        )
        if round > 1:
            description = (
                f"Second look. The first round didn't give a clear answer, so {newcomer.name} and {names} "
                "were asked for more: a photo, and why they are different people or the same one. "
                "What they sent is below. " + description
            )
        topic = Topic(
            id=str(uuid.uuid4()),
            subsection=Subsection.JURY,
            author_id=MEETINGHOUSE_ID,
            title=f"Same person? {newcomer.name} and {names}" + (" (second look)" if round > 1 else ""),
            description=description,
            poll_question=question,
            created_at=now,
            rules=RuleConfig(quiet_time=SAME_PERSON_TIME, min_life=SAME_PERSON_TIME, voter_fraction=0.0, approval_fraction=0.5),
            target_participant_id=newcomer_id,
            same_as_id=member_id,
            also_same_as=others,
            pollster_id=MEETINGHOUSE_ID,
            question_attached_at=now,
            round=round,
            previous_round_id=previous_round_id,
        )
        self.topics[topic.id] = topic
        self._Log("topic_created", now, topic_id=topic.id, author_id=MEETINGHOUSE_ID, same_person=True, round=round)
        return topic

    def AddEvidence(self, topic_id, role, participant_id, text, photo_path, now):
        """What a newcomer or their match sends the Jury in a same-person second round."""
        topic = self._GetOpenTopic(topic_id)
        if not topic.same_as_id:
            raise InvalidTopic("Only a same-person Conversation takes photos and words from the two people.")
        if not (text or "").strip() and not photo_path:
            raise InvalidTopic("Send a photo, some words, or both.")
        topic.evidence.append(
            {"role": role, "participant_id": participant_id, "text": (text or "").strip(), "photo_path": photo_path or "", "at": now}
        )
        topic.last_activity_at = now  # the Jury gets a full 2 weeks to look at it
        self._Log("same_person_evidence", now, topic_id=topic_id, participant_id=participant_id, role=role)

    def FlagWrongGroup(self, topic_id, participant_id, now):
        """A Contacter says this Conversation is in the wrong group (first week only)."""
        topic = self._GetOpenTopic(topic_id)
        if now - topic.created_at > dt.timedelta(weeks=1):
            raise InvalidTopic("A Conversation can be flagged as being in the wrong group only during its first week.")
        if participant_id not in topic.readers:
            raise InvalidTopic("Only its Contacters can flag a Conversation.")
        if participant_id not in topic.group_flags:
            topic.group_flags.append(participant_id)
            self._Log("group_flagged", now, topic_id=topic_id, participant_id=participant_id)

    def MoveToGroup(self, topic_id, participant_id, group, now):
        """The Initiator moves a flagged Forum or Jury Conversation to another of their own groups (first week only)."""
        topic = self._GetOpenTopic(topic_id)
        if participant_id != topic.author_id:
            raise InvalidTopic("Only the Initiator can move a Conversation to another group.")
        if topic.subsection is Subsection.RULES:
            raise InvalidTopic("Rules Conversations belong to all of Meetinghouse.")
        if now - topic.created_at > dt.timedelta(weeks=1):
            raise InvalidTopic("A Conversation can be moved only during its first week.")
        if not self.InGroup(participant_id, group):
            raise NotInGroup(f"You can move it only to one of your own groups, not Group {group}.")
        old = topic.group
        topic.group = group
        topic.group_flags = []
        topic.last_activity_at = now  # everyone in the new group gets a full Seasoning Time
        self._Log("topic_moved", now, topic_id=topic_id, from_group=old, to_group=group)

    def MarkRead(self, topic_id, participant_id, now):
        """Record that the given Participant has read this Topic.

        Returns True the first time they touch it.
        """
        topic = self._GetOpenTopic(topic_id)
        self._RequireActive(participant_id, now)
        if participant_id in topic.readers:
            return False
        if topic.same_as_id and participant_id in (topic.target_participant_id, topic.same_as_id, *topic.also_same_as):
            return False  # the people it's about aren't its Contacters
        if not self.InGroup(participant_id, topic.group):
            return False  # only the group's Members are its Contacters
        topic.readers[participant_id] = now
        return True

    def AttachQuestion(self, topic_id, participant_id, question, now, vote_kind=YES_NO, choices=None, seats=1, points=None):
        """Attach the Question to a Forum Conversation that has none; the asker becomes its Pollster.

        The Pollster chooses how it is answered: Yes, Abstain or No, Ranked
        Choice, or Distribute the Points. Attaching it starts its Minimum
        Life, so it is shown to everyone for at least that long before it
        can close. (Rules Questions are attached with AttachRulesQuestion.)
        """
        if not question or not question.strip():
            raise InvalidTopic("Write the Question you'd like the Meeting to decide.")
        topic = self._GetOpenTopic(topic_id)
        if topic.HasPoll():
            raise InvalidTopic("This Conversation already has its Question. There can be only one.")
        if topic.subsection is not Subsection.FORUM:
            raise InvalidTopic("A Rules Question changes one setting or approves a software change.")
        self._RequireActive(participant_id, now)
        self._RequireInGroup(topic, participant_id)
        ballot = self._CheckBallotKind(vote_kind, choices, seats, points)
        for name, value in ballot.items():
            setattr(topic, name, value)
        topic.readers.setdefault(participant_id, now)
        topic.poll_question = question.strip()
        topic.pollster_id = participant_id
        topic.question_attached_at = now
        topic.last_activity_at = now
        self._Log("question_attached", now, topic_id=topic_id, participant_id=participant_id, vote_kind=topic.vote_kind)
        return topic

    def AttachRulesQuestion(self, topic_id, participant_id, now, proposed_change=None, software_ref=None, decision=None):
        """Attach the Question to a Rules Conversation that started as a Discussion:
        one setting's new value, one exact software version to approve, or one
        ID-check company or Fiscal Host decision."""
        topic = self._GetOpenTopic(topic_id)
        if topic.subsection is not Subsection.RULES or topic.split_group:
            raise InvalidTopic("Only a Rules Discussion takes a setting change or a software change.")
        if topic.HasPoll():
            raise InvalidTopic("This Conversation already has its Question. There can be only one.")
        if sum(x is not None and x != "" for x in (proposed_change, software_ref, decision)) != 1:
            raise InvalidTopic(
                "Choose one thing to decide: one setting and its new value, one software version, "
                "one ID-check company, or the Fiscal Host."
            )
        if decision is not None:
            decision = CheckDecision(decision)
        self._RequireActive(participant_id, now)
        if proposed_change is not None:
            existing = self.OpenRulesTopicFor(proposed_change.subsection, proposed_change.setting)
            if existing is not None:
                raise DuplicateTopic(
                    f"There's already an open Conversation about {proposed_change.Describe()} — join that one instead.",
                    existing.id,
                )
            self.CheckRuleChange(proposed_change)
            topic.proposed_change = proposed_change
            topic.target_subsection = proposed_change.subsection
        elif decision is not None:
            topic.decision = decision
        else:
            topic.software_ref = software_ref
        topic.readers.setdefault(participant_id, now)
        topic.poll_question = "Adopt this change?"
        topic.pollster_id = participant_id
        topic.question_attached_at = now
        topic.last_activity_at = now
        self._Log("question_attached", now, topic_id=topic_id, participant_id=participant_id, vote_kind=YES_NO)
        return topic

    def _UseRestart(self, topic, participant_id, kind):
        """Use one of this person's restarts of `kind` if any are left; say whether it was."""
        used = topic.restarts.setdefault(participant_id, {"votes": 0, "posts": 0})
        if used.get(kind, 0) >= RESTART_LIMIT:
            return False
        used[kind] = used.get(kind, 0) + 1
        return True

    def CastVote(self, topic_id, participant_id, choice, comment, now):
        """Cast, or replace, a Participant's Vote on this Topic's Poll.

        Every Vote must carry a comment explaining it. Only the person's
        first RESTART_LIMIT votes on this Topic restart its quiet clock.
        """
        if not comment or not comment.strip():
            raise InvalidTopic("Every Vote needs its reason. Please write why you're Voting this way.")
        topic = self._GetOpenTopic(topic_id)
        if not topic.HasPoll():
            raise NoPollOnTopic("This Conversation has no Question to Vote on yet.")
        if topic.IsBallot():
            raise InvalidTopic(f"This Question is answered by {VOTE_KINDS[topic.vote_kind]}: fill in the ballot.")
        if choice not in topic.AllowedChoices():
            raise InvalidTopic(f"Abstain isn't an option in the {topic.subsection.value} Committee: Vote Yes or No.")
        self._RequireActive(participant_id, now)
        if topic.same_as_id and participant_id in (topic.target_participant_id, topic.same_as_id, *topic.also_same_as):
            raise InvalidTopic("This Conversation is about you, so it's for the rest of the Meeting to decide.")
        self._RequireInGroup(topic, participant_id)

        topic.readers.setdefault(participant_id, now)
        record = VoteRecord(
            participant_id=participant_id, choice=choice, comment=comment, timestamp=now
        )
        topic.votes.setdefault(participant_id, []).append(record)
        if self._UseRestart(topic, participant_id, "votes"):
            topic.last_activity_at = now
        self._Log(
            "vote_cast", now, topic_id=topic_id, participant_id=participant_id, choice=choice.value
        )
        return record

    def CastBallot(self, topic_id, participant_id, comment, now, ranking=None, points=None):
        """Cast, or replace, a Ranked Choice or Distribute the Points ballot.

        Like every Vote it needs its reason, and only the person's first 5
        Votes restart the Seasoning Time.
        """
        if not comment or not comment.strip():
            raise InvalidTopic("Every Vote needs its reason. Please write why you're Voting this way.")
        topic = self._GetOpenTopic(topic_id)
        if not topic.HasPoll():
            raise NoPollOnTopic("This Conversation has no Question to Vote on yet.")
        if not topic.IsBallot():
            raise InvalidTopic("This Question is answered Yes or No.")
        self._RequireActive(participant_id, now)
        self._RequireInGroup(topic, participant_id)
        record = VoteRecord(participant_id=participant_id, choice=None, comment=comment, timestamp=now)
        if topic.vote_kind == RANKED:
            ranking = [c for c in (ranking or []) if c]
            if not ranking:
                raise InvalidTopic("Rate at least one choice 1st.")
            if len(set(ranking)) != len(ranking) or any(c not in topic.choices for c in ranking):
                raise InvalidTopic("Rate each choice at most once, using the choices listed.")
            record.ranking = list(ranking)
        else:
            given = {}
            for choice, amount in (points or {}).items():
                if choice not in topic.choices:
                    raise InvalidTopic("Give points only to the choices listed.")
                try:
                    amount = int(amount or 0)
                except (TypeError, ValueError):
                    raise InvalidTopic("Points are whole numbers.")
                if amount < 0:
                    raise InvalidTopic("Points can't be less than zero.")
                if amount:
                    given[choice] = amount
            total = sum(given.values())
            if total == 0:
                raise InvalidTopic("Give at least one point.")
            if total > topic.points:
                raise InvalidTopic(f"You have {topic.points} points to give, and these add up to {total}.")
            record.points = given
        topic.readers.setdefault(participant_id, now)
        topic.votes.setdefault(participant_id, []).append(record)
        if self._UseRestart(topic, participant_id, "votes"):
            topic.last_activity_at = now
        self._Log("vote_cast", now, topic_id=topic_id, participant_id=participant_id, choice=topic.vote_kind)
        return record

    def RevokeVote(self, topic_id, participant_id, now):
        """Revoke a Participant's current Vote, returning them to Reader status.

        The revoked record stays in the archive, marked revoked, and does
        not restart the Quiet-time clock.
        """
        topic = self._GetOpenTopic(topic_id)
        self._RequireActive(participant_id, now)
        record = topic.CurrentVote(participant_id)
        if record is None:
            return
        record.revoked = True
        record.revoked_at = now
        self._Log("vote_revoked", now, topic_id=topic_id, participant_id=participant_id)

    def AddPost(self, topic_id, participant_id, text, now):
        """Add a discussion post. Unlimited, but only the first few keep the Topic open.

        A post nearly identical to one this person already made on this
        Topic is posted and uses up one of their restarts, but never
        restarts the quiet clock.
        """
        if not text or not text.strip():
            raise InvalidTopic("A Comment can't be empty.")
        topic = self._GetOpenTopic(topic_id)
        self._RequireActive(participant_id, now)
        self._RequireInGroup(topic, participant_id)
        topic.readers.setdefault(participant_id, now)

        earlier = next(
            (
                p
                for p in reversed(topic.posts)
                if p.participant_id == participant_id and NearlyIdentical(p.text, text)
            ),
            None,
        )
        used_restart = self._UseRestart(topic, participant_id, "posts")
        post = DiscussionPost(
            participant_id=participant_id,
            text=text.strip(),
            timestamp=now,
            extended=used_restart and earlier is None,
            near_identical_to=earlier.timestamp if earlier else None,
        )
        topic.posts.append(post)
        if post.extended:
            topic.last_activity_at = now
        self._Log("post_added", now, topic_id=topic_id, participant_id=participant_id, extended=post.extended)
        return post

    def _GetOpenTopic(self, topic_id):
        """Return the named Topic, raising if it does not exist or has closed."""
        topic = self.topics.get(topic_id)
        if topic is None:
            raise InvalidTopic(f"No such Conversation: {topic_id}")
        if topic.closed:
            raise TopicClosed("This Conversation has already closed.")
        return topic

    # --- Counting -----------------------------------------------------------------

    def _Counts(self, participant_id, topic, now):
        """Whether this person counts in this Conversation right now: a current
        Member of its group, not paused (yearly check lapsed) and not dismissed."""
        participant = self.participants.get(participant_id)
        return (
            participant is not None
            and participant.IsParticipant(now)
            and not participant.IsDismissed(now)
            and self.InGroup(participant_id, topic.group)
        )

    def EffectiveReaders(self, topic, now):
        """This Topic's Contacters who count toward the Threshold right now.

        A paused Member isn't one until they return, and a dismissed one isn't.
        """
        return {pid for pid in topic.readers if self._Counts(pid, topic, now)}

    def EffectiveVotes(self, topic, now):
        """Every live Vote or ballot that counts right now."""
        records = []
        for participant_id in topic.votes:
            record = topic.CurrentVote(participant_id)
            if record is not None and self._Counts(participant_id, topic, now):
                records.append(record)
        return records

    def EffectiveVoteCounts(self, topic, now):
        """Live Yes / Abstain / No counts. (Ballots are counted by BallotStanding.)"""
        counts = {choice: 0 for choice in VoteChoice}
        for record in self.EffectiveVotes(topic, now):
            if record.choice is not None:
                counts[record.choice] += 1
        return counts

    def BallotStanding(self, topic, now):
        """How a Ranked Choice or Distribute the Points Question stands right now.

        Ranked Choice: choices are dropped, fewest 1st ratings first, until only
        the winners are left; `share` is the part of all ballots counting for
        them at the end. In the Forum they need the Forum's Approval.
        Distribute the Points: each choice's total. There is no winner.
        """
        import ranked

        records = self.EffectiveVotes(topic, now)
        if topic.vote_kind == RANKED:
            ballots = [r.ranking or [] for r in records]
            if not ballots:
                return {"kind": RANKED, "ballots": 0, "winners": [], "share": 0.0, "rounds": [], "final": {}, "first": {}}
            counted = ranked.Count(ballots, topic.choices, topic.seats, to_end=True)
            final = counted["rounds"][-1]["counts"] if counted["rounds"] else {}
            share = sum(final.get(w, 0) for w in counted["winners"]) / len(ballots)
            return {
                "kind": RANKED,
                "ballots": len(ballots),
                "winners": counted["winners"],
                "share": share,
                "tied": counted["tied"],
                "tied_share": counted["tied_counting"] / len(ballots),
                "rounds": counted["rounds"],
                "final": final,
                "first": counted["rounds"][0]["counts"] if counted["rounds"] else {},
            }
        totals = {choice: 0 for choice in topic.choices}
        for record in records:
            for choice, amount in (record.points or {}).items():
                if choice in totals:
                    totals[choice] += amount
        return {"kind": POINTS, "ballots": len(records), "totals": totals, "given": sum(totals.values())}

    def SamePersonCounts(self, topic, now):
        """Yes, No and "I can't tell", each counted on its own."""
        counts = self.EffectiveVoteCounts(topic, now)
        return {"yes": counts[VoteChoice.YES], "no": counts[VoteChoice.NO], "cant_tell": counts[VoteChoice.ABSTAIN]}

    def SamePersonAnswer(self, topic, now):
        """"same", "different" or "unsure" (no clear answer: a second round, or after it a refusal)."""
        c = self.SamePersonCounts(topic, now)
        total = c["yes"] + c["no"] + c["cant_tell"]
        if total < SAME_PERSON_MIN_VOTES:
            return "different"  # too few Votes: a quiet Jury never keeps a real person out
        if c["yes"] > c["no"] + c["cant_tell"]:
            return "same"
        if c["no"] > c["yes"] + c["cant_tell"]:
            return "different"
        return "unsure"

    def DismissedCount(self, topic, now):
        """How many people this Topic lost to a dismissal that is still in effect."""
        people = {
            note.participant_id
            for note in topic.dismissal_notes
            if note.participant_id in self.participants and self.participants[note.participant_id].IsDismissed(now)
        }
        return len(people)

    def _EligibleForClosure(self, topic, now):
        """Return whether this Topic has satisfied its minimum life and Quiet time."""
        if topic.closed or not topic.HasPoll():
            return False
        if now - (topic.question_attached_at or topic.created_at) < topic.rules.min_life:
            return False
        return now - topic.last_activity_at >= topic.rules.quiet_time

    def Evaluate(self, topic, now):
        """Compute PASSED or FAILED for this Topic's Poll, per its Rule snapshot.

        A same-person Question PASSES when the answer is "same"; see
        SamePersonAnswer. Distribute the Points PASSES once its Threshold is
        met (its totals then stand); Ranked Choice also needs its winners'
        share to reach the Approval.
        """
        if topic.same_as_id:
            return PollResult.PASSED if self.SamePersonAnswer(topic, now) == "same" else PollResult.FAILED
        readers = self.EffectiveReaders(topic, now)
        voters = len(self.EffectiveVotes(topic, now))

        if not readers:
            return PollResult.FAILED
        if voters / len(readers) < topic.rules.voter_fraction:
            return PollResult.FAILED

        if topic.vote_kind == POINTS:
            return PollResult.PASSED if voters else PollResult.FAILED
        if topic.vote_kind == RANKED:
            standing = self.BallotStanding(topic, now)
            share = standing["tied_share"] if standing["tied"] else standing["share"]
            if standing["winners"] and share >= topic.rules.approval_fraction - _EPSILON:
                return PollResult.PASSED
            return PollResult.FAILED

        counts = self.EffectiveVoteCounts(topic, now)
        required = topic.rules.approval_fraction
        favorable = counts[VoteChoice.YES] + counts[VoteChoice.ABSTAIN]
        total_decided = favorable + counts[VoteChoice.NO]
        if total_decided == 0:
            return PollResult.FAILED

        approval = favorable / total_decided
        if approval >= required - _EPSILON:
            return PollResult.PASSED
        return PollResult.FAILED

    # --- Closing ------------------------------------------------------------------

    def Tick(self, now):
        """Close and evaluate every Topic whose Quiet time has elapsed.

        Jury Topics go first, so a dismissal's restart of other Topics'
        quiet clocks takes effect before those Topics are considered.
        Returns the list of Topics closed by this call.
        """
        newly_closed = []
        ordered = sorted(self.topics.values(), key=lambda t: t.subsection is not Subsection.JURY)
        for topic in ordered:
            if self._EligibleForClosure(topic, now):
                if self._CloseTopic(topic, now) is not False:
                    newly_closed.append(topic)
        return newly_closed

    def _RerunTie(self, topic, now):
        """A Forum Ranked Choice tie that met the Approval re-opens the Vote:
        only the choices still standing, the tied ones among them, are offered,
        and it stays open until another Seasoning Time passes. Ballots stand,
        counted among those choices, and anyone may Vote again."""
        standing = self.BallotStanding(topic, now)
        remaining = [c for c in topic.choices if c in set(standing["winners"]) | set(standing["tied"])]
        topic.choices = remaining
        topic.tie_reruns += 1
        topic.last_activity_at = now
        self._Log("ranked_tie_rerun", now, topic_id=topic.id, choices=remaining)

    def _CloseTopic(self, topic, now):
        """Evaluate, close, and apply the side effects of a decided Topic."""
        if topic.vote_kind == RANKED and topic.subsection is Subsection.FORUM and not topic.tie_reruns:
            standing = self.BallotStanding(topic, now)
            if standing["tied"] and self.Evaluate(topic, now) is PollResult.PASSED:
                self._RerunTie(topic, now)
                return False
        topic.result = self.Evaluate(topic, now)
        if topic.same_as_id:
            topic.outcome = {"same_person": self.SamePersonAnswer(topic, now), **self.SamePersonCounts(topic, now)}
        elif topic.IsBallot():
            standing = self.BallotStanding(topic, now)
            standing.pop("rounds", None)
            if standing.get("tied"):
                # Still tied after the second Vote: all the tied winners are announced.
                standing["winners"] = [c for c in topic.choices if c in set(standing["winners"]) | set(standing["tied"])]
                standing["share"] = standing["tied_share"]
            topic.outcome = standing
        topic.closed = True
        topic.closed_at = now
        self._Log("topic_closed", now, topic_id=topic.id, result=topic.result.value, **(
            {"winners": topic.outcome.get("winners")} if topic.vote_kind == RANKED else {}))

        if topic.result is not PollResult.PASSED:
            return True
        if topic.subsection is Subsection.RULES:
            self._ApplyRuleChange(topic, now)
        if topic.subsection is Subsection.JURY and not topic.same_as_id:
            self._ApplyDismissal(topic, now)

    def _ApplyRuleChange(self, topic, now):
        """Install a passed Rules Topic's change, re-checking it against today's rules."""
        if topic.software_ref:
            self._Log("software_change_approved", now, topic_id=topic.id, ref=topic.software_ref)
            return
        if topic.decision:
            d = topic.decision
            if d["kind"] == "group_name":
                self._Log("group_named", now, topic_id=topic.id, group=d["group"], name=d["name"], by="vote")
            elif d["kind"] == "fiscal_host":
                self._Log("fiscal_host_changed", now, topic_id=topic.id, name=d["name"], url=d.get("url", ""))
            else:
                kind = "id_company_added" if d["kind"] == "company_add" else "id_company_removed"
                self._Log(kind, now, topic_id=topic.id, company=d["company"])
            return
        change = topic.proposed_change
        if change is None:
            return
        try:
            self.CheckRuleChange(change)
        except InvalidRuleChange as exc:
            self._Log("rule_change_rejected", now, topic_id=topic.id, reason=str(exc))
            return
        current = self.current_rules[change.subsection]
        self.current_rules[change.subsection] = dataclasses.replace(current, **{change.setting: change.value})
        self._Log(
            "rule_changed",
            now,
            topic_id=topic.id,
            target_subsection=change.subsection.value,
            setting=change.setting,
            old=getattr(current, change.setting),
            new=change.value,
        )

    def _ApplyDismissal(self, topic, now):
        """Dismiss a passed Jury Topic's target, and take them off every open Topic.

        Their Comments, Votes and Contacter status come off, except that a
        Conversation they started keeps its Title (under "Initiated by …,
        who has been Dismissed") if anyone else has taken part, and is
        withdrawn if nobody has; and a Question they attached stays if anyone
        has Voted on it, and comes off if nobody has.
        """
        participant = self.participants[topic.target_participant_id]
        ordinal = len(participant.dismissals) + 1
        duration = participant.NextDismissalDuration()
        dismissal = Dismissal(start=now, end=now + duration, ordinal=ordinal, topic_id=topic.id)
        participant.dismissals.append(dismissal)
        pid = participant.id

        affected = []
        withdrawn = []
        for other in self.topics.values():
            if other.closed or other.id == topic.id:
                continue
            own_posts = [p for p in other.posts if p.participant_id == pid and p.removed_by is None]
            involved = (
                pid in other.readers
                or other.CurrentVote(pid) is not None
                or own_posts
                or other.author_id == pid
                or other.pollster_id == pid
            )
            if not involved:
                continue
            others_took_part = any(
                p.participant_id != pid and p.removed_by is None for p in other.posts
            ) or any(vid != pid and other.CurrentVote(vid) is not None for vid in other.votes)
            if other.author_id == pid and not others_took_part:
                other.withdrawn = True
                other.closed = True
                other.closed_at = now
                for post in own_posts:
                    post.removed_by = topic.id
                withdrawn.append(other)
                self._Log("topic_withdrawn", now, topic_id=other.id, jury_topic_id=topic.id)
                continue
            live = other.CurrentVote(pid)
            for record in other.votes.get(pid, []):
                if record.IsLive():
                    record.removed_by = topic.id
            for post in own_posts:
                post.removed_by = topic.id
            if other.author_id == pid and other.description:
                other.description_removed_by = topic.id
            if other.pollster_id == pid and other.HasPoll() and not other.same_as_id:
                someone_voted = any(vid != pid and other.CurrentVote(vid) is not None for vid in other.votes)
                if not someone_voted and other.subsection is Subsection.FORUM:
                    other.poll_question = None
                    other.pollster_id = None
                    other.question_attached_at = None
                    other.vote_kind, other.choices, other.seats, other.points = YES_NO, [], 1, 0
                    self._Log("question_detached", now, topic_id=other.id, jury_topic_id=topic.id)
            other.readers.pop(pid, None)
            other.restarts.pop(pid, None)
            other.dismissal_notes.append(
                DismissalNote(
                    participant_id=pid,
                    jury_topic_id=topic.id,
                    at=now,
                    removed_choice=live.choice if live else None,
                )
            )
            other.last_activity_at = now
            affected.append(other)

        topic.dismissal_effects = []
        for other in affected:
            counts = self.EffectiveVoteCounts(other, now)
            topic.dismissal_effects.append(
                {
                    "topic_id": other.id,
                    "title": other.title,
                    "subsection": other.subsection.value,
                    "votes": {choice.value: count for choice, count in counts.items()},
                    "dismissed": self.DismissedCount(other, now),
                }
            )
        for other in withdrawn:
            topic.dismissal_effects.append(
                {"topic_id": other.id, "title": other.title, "subsection": other.subsection.value, "withdrawn": True}
            )
        self._Log(
            "participant_dismissed",
            now,
            topic_id=topic.id,
            participant_id=participant.id,
            ordinal=ordinal,
            duration_days=duration.days,
            affected_topic_ids=[t.id for t in affected],
            withdrawn_topic_ids=[t.id for t in withdrawn],
        )

    # --- Reading the record ---------------------------------------------------------

    def SearchArchive(self, query):
        """Return every Topic whose title, description, Poll, comments or posts match."""
        needle = query.lower()
        hits = []
        for topic in self.topics.values():
            comments = (record.comment for history in topic.votes.values() for record in history)
            posts = (post.text for post in topic.posts)
            haystack = " ".join(
                filter(None, [topic.title, topic.description or "", topic.poll_question or "", *comments, *posts])
            ).lower()
            if needle in haystack:
                hits.append(topic)
        return hits

    def DailySummary(self, participant_id, now):
        """Build one Participant's Daily Summary: open Topics, closings and dismissals today."""
        self._RequireActive(participant_id, now)
        today = now.date()

        open_items = []
        for topic in self.topics.values():
            if topic.closed:
                continue
            counts = self.EffectiveVoteCounts(topic, now)
            open_items.append(
                {
                    "topic_id": topic.id,
                    "subsection": topic.subsection.value,
                    "title": topic.title,
                    "age": now - topic.created_at,
                    "has_question": topic.HasPoll(),
                    "ballot": VOTE_KINDS[topic.vote_kind] if topic.HasPoll() and topic.IsBallot() else None,
                    "ballots": len(self.EffectiveVotes(topic, now)),
                    "votes": {choice.value: count for choice, count in counts.items()},
                    "dismissed": self.DismissedCount(topic, now),
                }
            )

        closed_today = []
        dismissals_today = []
        for topic in self.topics.values():
            if topic.closed and topic.closed_at.date() == today:
                closed_today.append(
                    {
                        "topic_id": topic.id,
                        "subsection": topic.subsection.value,
                        "title": topic.title,
                        "result": topic.result.value,
                    }
                )
                if topic.subsection is Subsection.JURY and topic.result is PollResult.PASSED:
                    dismissals_today.append(
                        {
                            "topic_id": topic.id,
                            "participant_id": topic.target_participant_id,
                            "effects": topic.dismissal_effects,
                        }
                    )

        return {
            "date": today.isoformat(),
            "open": open_items,
            "closed_today": closed_today,
            "dismissals_today": dismissals_today,
        }

    def _Log(self, kind, now, **fields):
        """Append one entry to the in-memory event log, for archival/audit use."""
        self.event_log.append({"kind": kind, "at": now, **fields})
