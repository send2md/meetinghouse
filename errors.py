"""Error reports: when something goes wrong on the server, write it down and email it.

Every error the site hits (a page that fails, a sandbox rebuild that fails,
the regular tick job failing) is appended to an error log and emailed to the
addresses in MEETINGHOUSE_ERROR_EMAIL, so problems are seen with their real
cause instead of guessed at.

    MEETINGHOUSE_ERROR_EMAIL   # e.g. "you@example.com"; several, separated by commas; unset = log only
    MEETINGHOUSE_ERROR_LOG     # default: errors.log beside the database

A report holds the time, which site, the page's method and path (never its
query string, form fields or cookies, so no passwords or codes), and the
Python traceback. The error page shows the visitor the same report, with
email addresses blanked and the server's folders shortened (app._ShareableReport). The same error is emailed at most once an hour, and no
more than MAX_EMAILS_A_DAY emails go out in a day; every one is still logged.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import traceback

log = logging.getLogger("meetinghouse.errors")

SAME_ERROR_GAP = dt.timedelta(hours=1)
MAX_EMAILS_A_DAY = 20


def _LogPath():
    default = os.path.join(
        os.path.dirname(os.path.abspath(os.environ.get("MEETINGHOUSE_DB", "meetinghouse.db"))), "errors.log"
    )
    return os.environ.get("MEETINGHOUSE_ERROR_LOG") or default


def _Site():
    return "sandbox.meetinghouse.ai" if os.environ.get("MEETINGHOUSE_SANDBOX") == "1" else "meetinghouse.ai"


def _ShouldEmail(signature, now):
    """Throttle, shared by every process through a small file beside the log."""
    path = _LogPath() + ".sent.json"
    try:
        with open(path) as f:
            sent = json.load(f)
    except (OSError, ValueError):
        sent = {}
    today = now.date().isoformat()
    if sent.get("day") != today:
        sent = {"day": today, "count": 0, "last": {}}
    last = sent["last"].get(signature)
    if last and now - dt.datetime.fromisoformat(last) < SAME_ERROR_GAP:
        return False
    if sent["count"] >= MAX_EMAILS_A_DAY:
        return False
    sent["count"] += 1
    sent["last"][signature] = now.isoformat()
    try:
        with open(path, "w") as f:
            json.dump(sent, f)
    except OSError:
        pass
    return True


def Recent(count=5):
    """The newest error reports in the log, newest first (for the sandbox only)."""
    try:
        with open(_LogPath()) as f:
            text = f.read()[-200_000:]
    except OSError:
        return []
    reports = [r.strip() for r in text.split("=" * 70) if r.strip()]
    return list(reversed(reports))[:count]


def Record(where, exc=None, method="", path="", now=None):
    """Write down the error being handled (or `exc`) and email it if it's due.
    Returns {"ref", "summary", "report"} for showing on the error page, or None.
    Never raises: reporting an error must not cause another."""
    try:
        now = now or dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        if exc is not None:
            trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            last_line = f"{type(exc).__name__}: {exc}"
        else:
            trace = traceback.format_exc()
            last_line = trace.strip().splitlines()[-1] if trace.strip() else "unknown error"
        page = f"{method} {path}".strip()
        ref = now.strftime("%Y%m%d-%H%M%S") + "-" + format(abs(hash(trace)) % 4096, "03x")
        report = (
            f"Reference: {ref}\nTime: {now.isoformat()} UTC\nSite: {_Site()}\nWhere: {where}\n"
            + (f"Page: {page}\n" if page else "")
            + f"\n{trace}"
        )
        try:
            with open(_LogPath(), "a") as f:
                f.write("=" * 70 + "\n" + report + "\n")
        except OSError:
            log.exception("Could not write the error log")
        log.error("%s on %s: %s", where, page or "-", last_line)
        to = [a.strip() for a in os.environ.get("MEETINGHOUSE_ERROR_EMAIL", "").split(",") if a.strip()]
        frame = traceback.extract_tb(exc.__traceback__)[-1] if exc is not None and exc.__traceback__ else None
        signature = f"{where}|{last_line[:120]}|{frame.filename if frame else ''}:{frame.lineno if frame else ''}"
        if to and _ShouldEmail(signature, now):
            import mailer

            subject = f"Meetinghouse error on {_Site()}: {last_line[:80]}"
            body = (
                report
                + "\nThis was sent because MEETINGHOUSE_ERROR_EMAIL names you. The same error is emailed"
                " at most once an hour; every one is in the error log on the server.\n"
            )
            for address in to:
                mailer.Send(address, subject, body)
        return {"ref": ref, "summary": last_line[:200], "report": report}
    except Exception:  # noqa: BLE001
        log.exception("Could not report an error")
        return None
