"""The treasury's public record."""

from __future__ import annotations

import datetime as dt

import persistence
import treasury

T0 = dt.datetime(2027, 3, 1, 12, 0)


def test_donations_bills_payments_and_the_next_bill(tmp_path):
    conn = persistence.Connect(str(tmp_path / "t.db"))
    treasury.InitSchema(conn)
    treasury.Record(conn, treasury.DONATION, 50000, "From a Member", "s1", T0)
    hosting = treasury.Record(conn, treasury.BILL, 12000, "Hosting, 2027", "s1", T0, due_date=dt.date(2027, 4, 1))
    treasury.Record(conn, treasury.BILL, 2000, "meetinghouse.ai, 2027", "s1", T0, due_date=dt.date(2027, 3, 15))
    summary = treasury.Summary(conn, T0.date())
    assert summary["balance"] == 50000 and summary["next_bill"]["description"] == "meetinghouse.ai, 2027"
    treasury.Record(conn, treasury.PAYMENT, 12000, "Paid the hosting", "s1", T0, bill_id=hosting)
    summary = treasury.Summary(conn, dt.date(2027, 3, 20))
    assert summary["balance"] == 38000 and [b["description"] for b in summary["unpaid"]] == ["meetinghouse.ai, 2027"]
    assert summary["next_bill"]["overdue"]
    assert [e["kind"] for e in persistence.AllLogEntries(conn)] == [
        "treasury_donation", "treasury_bill", "treasury_bill", "treasury_payment"]
    try:
        treasury.Record(conn, treasury.PAYMENT, 100, "No bill", "s1", T0)
        assert False
    except treasury.TreasuryError:
        pass
    assert treasury.ParseAmount("1,234.50") == 123450


def test_only_a_steward_writes_but_everyone_reads(client):
    from testkit import Join

    test_client, app_module = client
    jane, _ = Join(test_client, app_module, "janedoe", "Jane Doe")
    resp = test_client.post("/treasury", data={"kind": "donation", "amount": "10", "description": "Me"}, follow_redirects=True)
    assert b"Only a serving Steward" in resp.data
    now = app_module.Now()
    app_module.conn.execute(
        "INSERT INTO stewards (id, participant_id, starts_at, ends_at, election_id) VALUES ('s', ?, ?, ?, 'e')",
        (jane, (now - dt.timedelta(days=1)).isoformat(), (now + dt.timedelta(days=300)).isoformat()),
    )
    app_module.conn.commit()
    resp = test_client.post("/treasury", data={"kind": "donation", "amount": "10", "description": "First gift"}, follow_redirects=True)
    assert b"Written in the treasury record" in resp.data
    test_client.get("/logout")
    page = test_client.get("/treasury").data.decode()
    assert "First gift" in page and "10.00" in page
    assert "10.00" in test_client.get("/subsection/rules").data.decode()
