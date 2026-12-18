"""Replying to the Stewards' list by email.

Every message on the Stewards' list is emailed to the others on the list.
Each of those emails carries a reply address that belongs to the one
Steward it was sent to, like

    stewards+3f9c0a1b2d4e5f60@meetinghouse.ai

The part after the "+" is that Steward's own list key: a random secret that
only ever goes to their own mailbox. A reply is posted to the list only when
it comes back to a Steward's own key *and* from the email address on record
for that same Steward, so someone who merely forges a From line can't post.
Replies go on the list exactly as if written on the site: public, in the
public log, and emailed to the others.

How mail comes back is set in config.py:

    MEETINGHOUSE_LIST_ADDRESS        # e.g. "stewards@meetinghouse.ai"; unset = no reply addresses
    MEETINGHOUSE_LIST_IMAP_HOST, MEETINGHOUSE_LIST_IMAP_PORT (default 993),
    MEETINGHOUSE_LIST_IMAP_USER, MEETINGHOUSE_LIST_IMAP_PASSWORD

The mailbox must accept "plus" addresses (stewards+anything@...) into the
one mailbox. The cron job (tick.py), or the site's own background loop,
reads the mailbox every few minutes and deletes each message once handled.
Auto-replies (vacation notices and bounces) are dropped, so they never loop.
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import logging
import os
import re
import secrets
from email.utils import getaddresses, parseaddr

import stewards

log = logging.getLogger("meetinghouse.stewardmail")

MAX_LENGTH = 20000
_KEY = re.compile(r"\+([0-9a-f]{16})@", re.I)
_QUOTE_STARTS = (
    re.compile(r"^On .{0,200}wrote:\s*$"),  # Gmail, Apple Mail, Thunderbird
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}", re.I),  # Outlook
    re.compile(r"^_{10,}\s*$"),  # Outlook on the web
    re.compile(r"^From: .+"),  # a forwarded or quoted header block
    re.compile(r"^This message is also in Meetinghouse's public log"),  # our own footer
    re.compile(r"^Reply to this email to write to the Stewards' list"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS steward_list_keys (
    participant_id TEXT PRIMARY KEY,
    key TEXT NOT NULL UNIQUE
);
"""


def InitSchema(conn):
    conn.executescript(SCHEMA)


def ListAddress():
    return os.environ.get("MEETINGHOUSE_LIST_ADDRESS", "").strip()


def ReplyAddress(conn, participant_id):
    """The reply address for list emails sent to this Steward, or None when
    replying by email isn't set up."""
    address = ListAddress()
    if "@" not in address:
        return None
    InitSchema(conn)
    row = conn.execute("SELECT key FROM steward_list_keys WHERE participant_id = ?", (participant_id,)).fetchone()
    if row:
        key = row["key"]
    else:
        key = secrets.token_hex(8)
        conn.execute("INSERT INTO steward_list_keys (participant_id, key) VALUES (?, ?)", (participant_id, key))
        conn.commit()
    local, domain = address.rsplit("@", 1)
    return f"{local}+{key}@{domain}"


def EmailSteward(conn, participant_id, subject, body, reply_to=None):
    """Email one person on the list, saying how to reply when they can."""
    import mailer
    import security

    member = security.GetMember(conn, participant_id)
    if not member or not member["email"]:
        return
    footer = "\n\nThis message is also in Meetinghouse's public log and Daily Summary."
    if reply_to:
        footer = (
            "\n\nReply to this email to write to the Stewards' list. Your reply is public, like everything on the list,"
            " and goes in Meetinghouse's public log and Daily Summary. Please don't forward this email: its reply"
            " address is yours alone."
        )
    mailer.Send(member["email"], subject, body + footer, reply_to=reply_to)


def _KeyOwner(conn, key):
    InitSchema(conn)
    row = conn.execute("SELECT participant_id FROM steward_list_keys WHERE key = ?", (key.lower(),)).fetchone()
    return row["participant_id"] if row else None


def _IsAutomatic(message):
    auto = (message.get("Auto-Submitted") or "no").strip().lower()
    precedence = (message.get("Precedence") or "").strip().lower()
    sender = parseaddr(message.get("From", ""))[1].lower()
    return (
        auto != "no"
        or precedence in ("bulk", "junk", "list", "auto_reply")
        or message.get("X-Autoreply") is not None
        or message.get("X-Autorespond") is not None
        or sender.startswith(("mailer-daemon@", "postmaster@"))
        or not sender
    )


def _HtmlToText(markup):
    from html.parser import HTMLParser

    class Strip(HTMLParser):
        def __init__(self):
            super().__init__()
            self.parts = []
            self.skip = 0

        def handle_starttag(self, tag, attrs):
            if tag in ("style", "script", "head"):
                self.skip += 1
            if tag in ("br", "p", "div", "li", "tr", "blockquote"):
                self.parts.append("\n")
            if tag == "blockquote":
                self.parts.append("\n> ")

        def handle_endtag(self, tag):
            if tag in ("style", "script", "head"):
                self.skip = max(0, self.skip - 1)

        def handle_data(self, data):
            if not self.skip:
                self.parts.append(data)

    s = Strip()
    s.feed(markup)
    return "".join(s.parts)


def NewWords(message):
    """The words the Steward wrote, without the quoted message below them."""
    body = message.get_body(preferencelist=("plain", "html"))
    if body is None:
        return ""
    try:
        text = body.get_content()
    except Exception:
        return ""
    if body.get_content_subtype() == "html":
        text = _HtmlToText(text)
    kept = []
    for line in text.replace("\r\n", "\n").split("\n"):
        stripped = line.strip()
        if stripped.startswith(">") or any(p.match(stripped) for p in _QUOTE_STARTS):
            break
        kept.append(line.rstrip())
    words = "\n".join(kept).strip()
    words = re.sub(r"\n-- ?\n.*\Z", "", words, flags=re.S).strip()  # a signature
    words = re.sub(r"\n{3,}", "\n\n", words)
    return words[:MAX_LENGTH]


def HandleReply(house, conn, raw, now, send=None):
    """One email that came back to the list mailbox. Posts it to the list when
    it's a real reply from a Steward; returns what happened, for the cron log:
    "posted", or a short reason it wasn't."""
    message = email.message_from_bytes(raw, policy=email.policy.default)
    if _IsAutomatic(message):
        return "automatic reply, dropped"
    recipients = getaddresses(
        message.get_all("To", []) + message.get_all("Cc", []) + message.get_all("Delivered-To", [])
        + message.get_all("X-Original-To", [])
    )
    owner = None
    for _, address in recipients:
        found = _KEY.search(address or "")
        if found:
            owner = _KeyOwner(conn, found.group(1))
            if owner:
                break
    sender = parseaddr(message.get("From", ""))[1].strip().lower()
    import security

    if owner is None:
        return "not sent to a Steward's reply address, dropped"
    member = security.GetMember(conn, owner)
    on_record = (member["email"] or "").strip().lower() if member else ""
    if not on_record or sender != on_record:
        return "not from that Steward's email address, dropped"
    words = NewWords(message)
    if not words:
        return "no words found, dropped"
    try:
        stewards.PostToList(house, conn, owner, words, now, send=send, via="email")
    except stewards.StewardError as exc:
        if send:
            send(owner, "Your email didn't reach the Stewards' list", f"{exc}\n\nWhat you wrote:\n\n{words}", None)
        return f"refused: {exc}"
    return "posted"


def FetchMessages():
    """Every message waiting in the list mailbox, as (raw bytes, delete())
    pairs; [] when the mailbox isn't set up or can't be reached."""
    host = os.environ.get("MEETINGHOUSE_LIST_IMAP_HOST", "").strip()
    if not host or not ListAddress():
        return []
    try:
        imap = imaplib.IMAP4_SSL(host, int(os.environ.get("MEETINGHOUSE_LIST_IMAP_PORT", "993")), timeout=30)
        imap.login(os.environ.get("MEETINGHOUSE_LIST_IMAP_USER", ""), os.environ.get("MEETINGHOUSE_LIST_IMAP_PASSWORD", ""))
        imap.select("INBOX")
        _, data = imap.search(None, "ALL")
        found = []
        for number in (data[0] or b"").split():
            _, parts = imap.fetch(number, "(RFC822)")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
            if raw:
                found.append((raw, number))
    except Exception as exc:
        log.exception("Could not read the Stewards' list mailbox: %s", exc)
        return []

    def Done():
        try:
            for _, number in found:
                imap.store(number, "+FLAGS", "\\Deleted")
            imap.expunge()
            imap.logout()
        except Exception as exc:
            log.exception("Could not tidy the Stewards' list mailbox: %s", exc)

    return [raw for raw, _ in found], Done


def CheckMailbox(handle):
    """Read the mailbox, give each message to `handle(raw)`, then delete them.
    Returns the list of what `handle` returned."""
    fetched = FetchMessages()
    if not fetched:
        return []
    messages, done = fetched
    results = []
    for raw in messages:
        try:
            results.append(handle(raw))
        except Exception as exc:  # one bad message never blocks the rest
            log.exception("Could not handle a Stewards' list email: %s", exc)
            results.append(f"error: {exc}")
    done()
    return results
