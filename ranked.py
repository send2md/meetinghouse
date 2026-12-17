"""The Ranked Choice Vote (instant-runoff counting), used to choose Stewards,
to split a group, and in the Forum when a Pollster chooses it.

Each ballot rates some or all of the choices 1st, 2nd, 3rd and so on. If more
than half the ballots still counting rate the same choice 1st, it wins.
Otherwise the choice with the fewest 1st ratings is dropped, and each ballot
that rated it 1st counts for its next choice still in the running. A ballot
stops counting once all its choices are dropped.

To fill several seats at once (the first Steward Vote fills three), choices are
dropped the same way until only that many are left; they are then put in order
by how many ballots rate them first in that last round.

With `to_end`, a single winner is also found by dropping choices until it
alone is left (the winner is the same), so the last round shows every
ballot still counting for it: the Forum needs that share to reach its
Approval.

Ties are broken the same way every time, so anyone can check the count: drop
the choice with fewer 1st ratings in the first round; if still tied, drop the
one that came forward last (later in `choices`). When such a tie decides who
wins (the last choice dropped was tied with one left standing), the count
says so in `tied`: the Forum and group splits then hold a second Vote among
the tied choices (see the design's "Ranked Choice" and "Choosing how to
split").
"""

from __future__ import annotations


def Count(ballots, choices, seats=1, to_end=False):
    """Count `ballots` (each a list of choices, most preferred first) among
    `choices` (in the order they came forward). Returns
    {"winners": [...], "rounds": [{"counts": {choice: n}, "dropped": choice or None, "counting": n}],
     "tied": [...], "tied_counting": n}.
    `tied` lists the choices whose tie decided the last place among the
    winners (empty if no tie did), and `tied_counting` how many ballots
    counted for the winners and the tied choices together in that round.
    """
    choices = list(choices)
    running = list(choices)
    ballots = [[c for c in ballot if c in choices] for ballot in ballots]
    first_round = None
    rounds = []
    tied, tied_counting = [], 0
    while True:
        counts = {c: 0 for c in running}
        counting = 0
        for ballot in ballots:
            top = next((c for c in ballot if c in counts), None)
            if top is not None:
                counts[top] += 1
                counting += 1
        if first_round is None:
            first_round = dict(counts)
        leader = max(running, key=lambda c: (counts[c], -choices.index(c))) if running else None
        majority = seats == 1 and not to_end and leader is not None and counting > 0 and counts[leader] * 2 > counting
        if majority or len(running) <= seats:
            rounds.append({"counts": counts, "dropped": None, "counting": counting})
            if majority:
                return {"winners": [leader], "rounds": rounds, "tied": [], "tied_counting": 0}
            ordered = sorted(running, key=lambda c: (-counts[c], -first_round.get(c, 0), choices.index(c)))
            return {"winners": ordered[:seats], "rounds": rounds, "tied": tied, "tied_counting": tied_counting}
        dropped = min(running, key=lambda c: (counts[c], first_round.get(c, 0), -choices.index(c)))
        rounds.append({"counts": counts, "dropped": dropped, "counting": counting})
        running.remove(dropped)
        if len(running) == seats:
            key = (counts[dropped], first_round.get(dropped, 0))
            level = [c for c in running if (counts[c], first_round.get(c, 0)) == key]
            if level:
                tied = level + [dropped]
                tied_counting = sum(counts[c] for c in running) + counts[dropped]
            else:
                tied, tied_counting = [], 0
