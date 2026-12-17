"""The treasury (see the design's "The Treasury").

Meetinghouse's money is held by its Fiscal Host; the site keeps the public
record of it. Every donation and every bill is public, and the Rules Committee
page shows the balance and the next bill due.

The Stewards keep the record: a Steward writes down each donation received,
each bill as it arrives (with its due date), each payment of a bill, and,
if they ever make a mistake, a correction. Nothing is ever deleted; a
correction is a new entry that says what it corrects. Every entry goes in the
public log.

Amounts are whole cents, in the one currency set by MEETINGHOUSE_CURRENCY
(default "USD").
"""

from __future__ import annotations

import datetime as dt
import os
import uuid

import persistence

DONATION = "donation"
BILL = "bill"
PAYMENT = "payment"
CORRECTION = "correction"
KINDS = (DONATION, BILL, PAYMENT, CORRECTION)

SCHEMA = """
CREATE TABLE IF NOT EXISTS treasury (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,               -- donation, bill, payment, correction
    amount_cents INTEGER NOT NULL,    -- a correction may be negative
    description TEXT NOT NULL,
    due_date TEXT,                    -- bills
    bill_id TEXT,                     -- payments: the bill paid
    recorded_by TEXT NOT NULL,
    at TEXT NOT NULL
);
"""


class TreasuryError(Exception):
    """Something the treasury record doesn't allow; the message says why."""


def Currency():
    return os.environ.get("MEETINGHOUSE_CURRENCY", "USD")


def InitSchema(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def ParseAmount(text, allow_negative=False):
    """'12.50' -> 1250 cents."""
    raw = (text or "").strip().replace(",", "").lstrip("$")
    try:
        cents = round(float(raw) * 100)
    except ValueError:
        raise TreasuryError("Give the amount as a number, like 12.50.")
    if cents == 0 or (cents < 0 and not allow_negative):
        raise TreasuryError("Give an amount greater than zero.")
    return cents


def Money(cents):
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100:,}.{abs(cents) % 100:02d} {Currency()}"


def Entries(conn):
    InitSchema(conn)
    rows = conn.execute("SELECT * FROM treasury ORDER BY at, rowid").fetchall()
    entries = []
    for r in rows:
        e = dict(r)
        e["at"] = dt.datetime.fromisoformat(e["at"])
        e["due_date"] = dt.date.fromisoformat(e["due_date"]) if e["due_date"] else None
        entries.append(e)
    return entries


def Record(conn, kind, amount_cents, description, recorded_by, now, due_date=None, bill_id=None):
    """Write one entry down (the caller checks that `recorded_by` is a Steward)."""
    InitSchema(conn)
    if kind not in KINDS:
        raise TreasuryError("Choose a donation, a bill, a payment or a correction.")
    description = (description or "").strip()
    if not description:
        raise TreasuryError("Say what it is: who gave it, what the bill is for, or what the correction corrects.")
    if kind == BILL and due_date is None:
        raise TreasuryError("Give the bill's due date.")
    if kind == PAYMENT:
        bill = next((e for e in Entries(conn) if e["id"] == bill_id and e["kind"] == BILL), None)
        if bill is None:
            raise TreasuryError("Choose the bill this payment pays.")
    entry_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO treasury (id, kind, amount_cents, description, due_date, bill_id, recorded_by, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (entry_id, kind, amount_cents, description, due_date.isoformat() if due_date else None, bill_id, recorded_by, now.isoformat()),
    )
    conn.commit()
    persistence.LogEvent(conn, {
        "kind": "treasury_" + kind, "at": now, "participant_id": recorded_by, "amount_cents": amount_cents,
        "currency": Currency(), "description": description, **({"due_date": due_date.isoformat()} if due_date else {}),
        **({"bill_id": bill_id} if bill_id else {}),
    })
    return entry_id


def Summary(conn, today):
    """The balance, the unpaid bills (soonest due first) and the next one due."""
    entries = Entries(conn)
    balance = 0
    paid = {}
    for e in entries:
        if e["kind"] == DONATION:
            balance += e["amount_cents"]
        elif e["kind"] == PAYMENT:
            balance -= e["amount_cents"]
            paid[e["bill_id"]] = paid.get(e["bill_id"], 0) + e["amount_cents"]
        elif e["kind"] == CORRECTION:
            balance += e["amount_cents"]
    unpaid = []
    for e in entries:
        if e["kind"] == BILL and paid.get(e["id"], 0) < e["amount_cents"]:
            unpaid.append(dict(e, owing=e["amount_cents"] - paid.get(e["id"], 0), overdue=e["due_date"] < today))
    unpaid.sort(key=lambda e: e["due_date"])
    return {
        "balance": balance,
        "unpaid": unpaid,
        "next_bill": unpaid[0] if unpaid else None,
        "donations": sum(e["amount_cents"] for e in entries if e["kind"] == DONATION),
        "entries": entries,
    }
