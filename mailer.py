"""Sending email (welcome, reminders, recovery).

How mail goes out is set in config.py:

    MEETINGHOUSE_MAIL = "smtp"     # send through the SMTP server below
    MEETINGHOUSE_SMTP_HOST, MEETINGHOUSE_SMTP_PORT (default 587),
    MEETINGHOUSE_SMTP_USER, MEETINGHOUSE_SMTP_PASSWORD,
    MEETINGHOUSE_MAIL_FROM          # e.g. "Meetinghouse <hello@meetinghouse.ai>"

Anything else (the default) only records the message, which is what
local testing wants: OUTBOX keeps the most recent ones in memory.
A failure to send is logged, never shown to the person as an error,
since every email here is a courtesy copy of something also on the site.
"""

from __future__ import annotations

import logging
import os
import smtplib
from email.message import EmailMessage

OUTBOX = []
log = logging.getLogger("meetinghouse.mail")


def Send(to, subject, body, reply_to=None):
    if not to:
        return False
    sender = os.environ.get("MEETINGHOUSE_MAIL_FROM", "Meetinghouse <no-reply@meetinghouse.ai>")
    if os.environ.get("MEETINGHOUSE_MAIL") != "smtp":
        OUTBOX.append({"to": to, "subject": subject, "body": body, "reply_to": reply_to})
        del OUTBOX[:-200]
        log.info("Email (not sent: MEETINGHOUSE_MAIL isn't 'smtp') to %s: %s", to, subject)
        return True
    try:
        _Deliver(sender, to, subject, body, reply_to)
        return True
    except Exception as exc:  # never break a page because mail failed
        log.exception("Could not send email to %s: %s", to, exc)
        return False


def Test(to, site):
    """Send one test email now and say plainly what happened: (sent?, message).
    Unlike Send, this reports the failure, since finding it is the point."""
    if not to:
        return False, "No error-report address is set (MEETINGHOUSE_ERROR_EMAIL in the config file), so there's nobody to send to."
    if os.environ.get("MEETINGHOUSE_MAIL") != "smtp":
        return False, 'Email is turned off: in the config file, MEETINGHOUSE_MAIL needs to be "smtp".'
    if not os.environ.get("MEETINGHOUSE_SMTP_HOST"):
        return False, "No mail server is set: fill in MEETINGHOUSE_SMTP_HOST in the config file."
    sender = os.environ.get("MEETINGHOUSE_MAIL_FROM", "Meetinghouse <no-reply@meetinghouse.ai>")
    try:
        _Deliver(sender, to, "Meetinghouse test email",
                 f"This is a test email from {site}. If you're reading it, email works.\n")
    except smtplib.SMTPAuthenticationError:
        return False, "The mail server turned down the login: check MEETINGHOUSE_SMTP_USER and the password in the config file."
    except Exception as exc:
        return False, f"It didn't send. The mail server said: {exc}"
    return True, "Sent to the error-report address. Check that inbox (and its spam folder) in a minute."


def _Deliver(sender, to, subject, body, reply_to=None):
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    message["Subject"] = subject
    if reply_to:
        message["Reply-To"] = reply_to
    message.set_content(body)
    port = int(os.environ.get("MEETINGHOUSE_SMTP_PORT", "587"))
    with smtplib.SMTP(os.environ["MEETINGHOUSE_SMTP_HOST"], port, timeout=20) as smtp:
        if port != 25:
            smtp.starttls()
        if os.environ.get("MEETINGHOUSE_SMTP_USER"):
            smtp.login(os.environ["MEETINGHOUSE_SMTP_USER"], os.environ.get("MEETINGHOUSE_SMTP_PASSWORD", ""))
        smtp.send_message(message)
