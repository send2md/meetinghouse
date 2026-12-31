#!/usr/bin/env python3
"""Check the live site and the sandbox after a deploy, the way a visitor would.

    python3 site_check.py                 # both sites, and a sandbox rebuild
    python3 site_check.py --no-rebuild    # skip the sandbox rebuild
    python3 site_check.py --only live     # or: --only sandbox

It opens every important page on meetinghouse.ai and sandbox.meetinghouse.ai,
follows a link into a Conversation, a group split and a Steward Vote when
there is one, and on the sandbox presses "Rebuild the pretend Meeting" with
its current settings, waits for the rebuild, and checks the pages again.
Any page that doesn't load, or shows an error, is listed, and the script
ends with "FAILED" (exit code 1); otherwise it ends with "All good".

Needs only Python 3, which macOS has; nothing to install. It changes
nothing on the live site. On the sandbox, the rebuild replaces the pretend
Meeting, as the button does.
"""

from __future__ import annotations

import argparse
import html
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

LIVE = "https://meetinghouse.ai"
SANDBOX = "https://sandbox.meetinghouse.ai"

PAGES = [
    "/", "/look", "/subsection/forum", "/subsection/rules", "/subsection/jury", "/current-rules",
    "/stewards", "/treasury", "/groups", "/map", "/archive", "/log", "/download", "/design", "/words",
    "/ranked-choice", "/distribute-the-points", "/from-the-founder", "/login",
]
SANDBOX_PAGES = ["/sandbox/controls"]
ERROR_SIGNS = ("Unhandled Exception", "Internal Server Error", "Something went wrong", "Traceback (most recent call last)")
REBUILD_WAIT = 600  # seconds
TIMEOUT = 60


class Checker:
    def __init__(self):
        self.failures = []
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        self.opener.addheaders = [("User-Agent", "Meetinghouse site check")]

    def Fetch(self, url, data=None):
        """(status, text, seconds), never raising."""
        started = time.monotonic()
        try:
            body = urllib.parse.urlencode(data).encode() if data is not None else None
            with self.opener.open(url, data=body, timeout=TIMEOUT) as response:
                return response.status, response.read().decode("utf-8", "replace"), time.monotonic() - started
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace"), time.monotonic() - started
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            if "CERTIFICATE_VERIFY_FAILED" in text:
                text += " (Python can't check web certificates: run 'Install Certificates.command' in your Python folder)"
            return None, text, time.monotonic() - started

    def Page(self, base, path, data=None):
        status, text, seconds = self.Fetch(base + path, data)
        problem = None
        if status != 200:
            problem = f"status {status}" if status else text[:200]
        else:
            sign = next((s for s in ERROR_SIGNS if s in text), None)
            if sign:
                problem = f'the page says "{sign}"'
        mark = "ok  " if problem is None else "FAIL"
        print(f"  {mark} {path:<34} {seconds:5.1f}s" + (f"   {problem}" if problem else ""))
        if problem:
            self.failures.append(f"{base}{path}: {problem}")
            summary = re.search(r'What went wrong: <code>(.*?)</code><br>Reference: <code>(.*?)</code>', text or "")
            if summary:
                print(f"       What went wrong: {html.unescape(summary.group(1))}  (reference {summary.group(2)})")
            if status == 500 and "sandbox" in base:
                _, report, _ = self.Fetch(base + "/sandbox/errors")
                newest = report.split("=" * 70)[0].strip().splitlines()
                if newest and newest[0] != "No errors recorded.":
                    print("       The sandbox's newest error report:")
                    for line in newest[:40]:
                        print("       | " + line)
        return text if problem is None else ""

    def FirstLink(self, text, pattern):
        found = re.search(r'href="(' + pattern + r')"', text)
        return html.unescape(found.group(1)) if found else None

    def CheckSite(self, base, sandbox):
        texts = {}
        for path in PAGES + (SANDBOX_PAGES if sandbox else []):
            texts[path] = self.Page(base, path)
        followed = [
            self.FirstLink(texts.get("/subsection/forum", ""), r"/topic/[^\"/]+"),
            self.FirstLink(texts.get("/subsection/rules", ""), r"/topic/[^\"/]+"),
            self.FirstLink(texts.get("/groups", ""), r"/split/[^\"/]+"),
            self.FirstLink(texts.get("/stewards", ""), r"/stewards/vote/[^\"/]+"),
        ]
        for path in followed:
            if path:
                self.Page(base, path)
        return texts

    def Rebuild(self, base, controls):
        settings = dict(re.findall(r'<input type="number" name="(\w+)" value="(\d+)"', controls))
        if not settings:
            self.failures.append(f"{base}/sandbox/controls: couldn't read the current settings")
            print("  FAIL couldn't read the sandbox's settings")
            return False
        print(f"  Rebuilding with {settings} ...")
        self.Page(base, "/sandbox/controls", data=settings)
        waited = 0
        while waited < REBUILD_WAIT:
            time.sleep(10)
            waited += 10
            status, text, _ = self.Fetch(base + "/sandbox/controls")
            if status == 200 and "Rebuilding now" not in text:
                found = re.search(r"(\d+) pretend Members in (\d+) group", text)
                members = found.group(1) if found else "?"
                if members != settings.get("members"):
                    problem = f"after the rebuild the sandbox has {members} Members, not {settings.get('members')}"
                    print(f"  FAIL {problem}")
                    self.failures.append(f"{base}: {problem}")
                    return False
                print(f"  ok   rebuilt in about {waited}s: {members} Members in {found.group(2)} groups")
                return True
        problem = f"the rebuild didn't finish within {REBUILD_WAIT // 60} minutes"
        print(f"  FAIL {problem}")
        self.failures.append(f"{base}: {problem}")
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check meetinghouse.ai and its sandbox after a deploy.")
    parser.add_argument("--only", choices=["live", "sandbox"])
    parser.add_argument("--no-rebuild", action="store_true", help="don't press the sandbox's rebuild button")
    parser.add_argument("--live", default=LIVE)
    parser.add_argument("--sandbox", default=SANDBOX)
    args = parser.parse_args(argv)
    checker = Checker()
    if args.only != "sandbox":
        print(f"{args.live}")
        checker.CheckSite(args.live, sandbox=False)
    if args.only != "live":
        print(f"{args.sandbox}")
        texts = checker.CheckSite(args.sandbox, sandbox=True)
        if not args.no_rebuild and texts.get("/sandbox/controls"):
            if checker.Rebuild(args.sandbox, texts["/sandbox/controls"]):
                print(f"{args.sandbox} (after the rebuild)")
                checker.CheckSite(args.sandbox, sandbox=True)
    print()
    if checker.failures:
        print(f"FAILED: {len(checker.failures)} problem(s)")
        for failure in checker.failures:
            print(f"  - {failure}")
        return 1
    print("All good.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
