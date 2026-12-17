#!/usr/bin/env python3
"""Launch Meetinghouse: remove the last administrator powers, for good.

Before launch, an admin login (MEETINGHOUSE_ADMIN_PASSWORD) can see who is
joining and run the closing job by hand, for testing. Launching writes
"site_launched" in the public log; from then on the admin pages are gone,
and nothing can bring them back, because the log can't be changed without
it showing. Run it once, on the server, with the app's own Python:

    venv/bin/python3 launch.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import config  # noqa: F401  (optional; sets os.environ)
except ImportError:
    pass

import persistence
from meetinghouse import UtcNow

DB_PATH = os.environ.get("MEETINGHOUSE_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "meetinghouse.db"))


def Launch(conn, now):
    """Write the launch in the public log (once). Returns True if this call launched."""
    if persistence.Launched(conn):
        return False
    persistence.LogEvent(conn, {"kind": "site_launched", "at": now})
    return True


def main():
    conn = persistence.Connect(DB_PATH)
    if Launch(conn, UtcNow()):
        print("Launched: the admin pages are gone for good, and the launch is in the public log.")
    else:
        print("Already launched.")


if __name__ == "__main__":
    main()
