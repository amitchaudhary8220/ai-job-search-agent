"""Sending (SMTP) and reading replies (IMAP) with Python's built-in email libraries.

Gmail allows both with an App Password. Mail sent through Gmail's SMTP also shows up in your
Sent folder, so replies and threads look normal in Gmail.
"""

import imaplib
import smtplib
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

from .config import settings


def resume_filename() -> str:
    name = "_".join(settings.sender_name.split()) or "My"
    return f"{name}_Resume.pdf"


def build_message(to: str, subject: str, body: str, attachment: Path,
                  in_reply_to: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((settings.sender_name, settings.gmail_address or "me@example.com"))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=(settings.gmail_address or "x@local").split("@")[-1])
    if in_reply_to:  # makes the follow-up land in the same Gmail thread as the first email
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    # Whatever version it is (GenAI, Backend...), HR sees a neutral file name.
    msg.add_attachment(Path(attachment).read_bytes(), maintype="application", subtype="pdf",
                       filename=resume_filename())
    return msg


def write_eml(msg: EmailMessage, label: str) -> Path:
    """Dry run: save the exact email as a .eml file (double-click it to open in Mail)."""
    settings.outbox_dir.mkdir(parents=True, exist_ok=True)
    path = settings.outbox_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{label}.eml"
    path.write_bytes(bytes(msg))
    return path


class Smtp:
    """One SMTP connection for a whole batch:  with Smtp() as s: s.send(msg)"""

    def __enter__(self):
        cls = smtplib.SMTP_SSL if settings.smtp_ssl else smtplib.SMTP
        self.conn = cls(settings.smtp_host, settings.smtp_port, timeout=30)
        self.conn.ehlo()
        if self.conn.has_extn("auth"):  # Gmail: yes. The local test server: no.
            self.conn.login(settings.gmail_address, settings.gmail_app_password)
        return self

    def send(self, msg: EmailMessage) -> None:
        self.conn.send_message(msg)

    def __exit__(self, *exc):
        try:
            self.conn.quit()
        except smtplib.SMTPException:
            pass


def _imap_date(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%d-%b-%Y")  # IMAP wants "21-Dec-2026"


def find_replies(checks: list[tuple[str, str, str | None]]) -> dict[str, str]:
    """checks = [(hr_email, first_sent_at, our Message-ID)].
    Returns {hr_email (lowercase): "replied" | "bounced"} for the ones with news.
    A reply counts if it comes FROM the HR address, or from anyone else in the same thread
    (recruiters often answer from their own address instead of hiring@...)."""
    found: dict[str, str] = {}
    me = settings.gmail_address
    imap = imaplib.IMAP4_SSL(settings.imap_host)
    try:
        imap.login(settings.gmail_address, settings.gmail_app_password)
        if imap.select('"[Gmail]/All Mail"', readonly=True)[0] != "OK":  # replies you archived count too
            imap.select("INBOX", readonly=True)
        for hr_email, sent_at, message_id in checks:
            since = _imap_date(sent_at)
            if message_id:
                query = ["SINCE", since, "NOT", "FROM", f'"{me}"',
                         "OR", "FROM", f'"{hr_email}"', "HEADER", "References", f'"{message_id}"']
            else:
                query = ["SINCE", since, "FROM", f'"{hr_email}"']
            _, data = imap.search(None, *query)
            if data and data[0]:
                found[hr_email.lower()] = "replied"
                continue
            _, data = imap.search(None, "SINCE", since, "FROM", '"mailer-daemon"', "TEXT", f'"{hr_email}"')
            if data and data[0]:
                found[hr_email.lower()] = "bounced"
    finally:
        try:
            imap.logout()
        except imaplib.IMAP4.error:
            pass
    return found
