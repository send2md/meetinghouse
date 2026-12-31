#!/usr/bin/env python3
"""Cron entry point: closes eligible Topics/Polls without a live web request.

Meant for hosts (like TigerTech shared hosting) where a background
thread inside the web process can't be relied on to keep running, so
Tick() is instead driven by a periodic cron job calling this script.
Prints nothing when nothing closes, per good cron etiquette; prints
one line per closed Topic when something does, so a MAILTO'd cron
digest is actually informative.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import config  # noqa: F401  (optional; sets os.environ — see config.example.py)
except ImportError:
    pass

import persistence
import tick_runner
from meetinghouse import UtcNow

DB_PATH = os.environ.get("MEETINGHOUSE_DB", os.path.join(os.path.dirname(__file__), "meetinghouse.db"))


def main():
    conn = persistence.Connect(DB_PATH)
    house = persistence.LoadHouse(conn)
    now = UtcNow()
    import security

    security.InitSchema(conn)
    persistence.NoteCodeVersion(conn, tick_runner.CodeVersion(), now)
    import geo

    geo_path = os.environ.get("MEETINGHOUSE_GEO", os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "postal.db"))
    try:
        if geo.RebuildIfOld(geo_path):
            print("Rebuilt the map's list of postal codes and towns")
    except Exception as exc:
        import errors

        errors.Record("rebuilding the map's postal codes and towns", exc=exc)
    closed = tick_runner.RunTick(house, conn, now, tick_runner.SpotFinder(conn, geo.Locator(geo_path)))
    tick_runner.SendRenewalReminders(house, conn, now)
    for topic in closed:
        print(f"{topic.subsection.value}: '{topic.title}' closed {topic.result.value}")
    import steward_mail

    send = lambda *a: steward_mail.EmailSteward(conn, *a)  # noqa: E731
    for result in steward_mail.CheckMailbox(lambda raw: steward_mail.HandleReply(house, conn, raw, UtcNow(), send=send)):
        if result != "posted":
            print(f"Stewards' list email: {result}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import errors

        errors.Record("tick (closing Conversations, renewal reminders, Stewards' mail)", exc=exc)
        raise
