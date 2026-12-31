"""Sending (SMTP) and reading replies (IMAP) with Python's built-in email libraries.

Gmail allows both with an App Password. Mail sent through Gmail's SMTP also shows up in your
Sent folder, so replies and threads look normal in Gmail.
"""

import email
import email.policy
import html
import imaplib
import re
import smtplib
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path

from .config import settings


def resume_filename() -> str:
    name = "_".join(settings.sender_name.split()) or "My"
    return f"{name}_Resume.pdf"


def build_message(to: str, subject: str, body: str, attachment: Path | None,
                  in_reply_to: str | None = None, references: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((settings.sender_name, settings.gmail_address or "me@example.com"))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=(settings.gmail_address or "x@local").split("@")[-1])
    if in_reply_to:  # makes the follow-up land in the same Gmail thread as the first email
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to
    msg.set_content(body)
    if attachment:  # Whatever version it is (GenAI, Backend...), HR sees a neutral file name.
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


# An automatic acknowledgement ("we've received your resume", "added to our talent pool") is not an answer:
# it needs no reply, and the one follow-up still goes.
AUTO_TEXT = re.compile(
    r"talent pool|we(?:'ve| have) received your (?:resume|cv|application|profile)|received your (?:resume|cv|application)"
    r"|this is an? (?:automated|auto-generated|automatic)|(?:do not|don't|please do not) reply to this"
    r"|auto(?:matic)?[- ]?reply|out of (?:the )?office|on leave until|away from (?:the )?office", re.I)
AUTO_SENDER = re.compile(r"^(?:no-?reply|do-?not-?reply|notifications?|mailer|auto|autoreply)\b", re.I)


def is_automatic(msg, from_addr: str, body: str) -> bool:
    auto_submitted = (msg.get("Auto-Submitted") or "no").strip().lower()
    precedence = (msg.get("Precedence") or "").strip().lower()
    return (auto_submitted != "no" or precedence in ("bulk", "auto_reply", "junk", "list")
            or bool(msg.get("X-Autoreply") or msg.get("X-Autorespond"))
            or bool(AUTO_SENDER.match(from_addr.split("@")[0])) or bool(AUTO_TEXT.search(body)))


QUOTE_START = re.compile(r"\n[ \t]*On [^\n]{0,200}(?:\n[^\n]{0,120})?wrote:[ \t]*\n|\n-{2,}[ \t]*Original Message"
                         r"|\n[ \t]*From: [^\n]+\n[ \t]*(?:Sent|Date): |\n_{10,}\n", re.I)


def text_of(msg) -> str:
    """Their message as plain text, without the quoted earlier emails below it."""
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, UnicodeDecodeError):
        text = part.get_payload(decode=True).decode("utf-8", "replace")
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
        text = re.sub(r"(?i)<br\s*/?>|</(?:p|div|li|tr)>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    text = "\n" + text.replace("\r\n", "\n").replace("\ufeff", "")
    text = QUOTE_START.split(text, maxsplit=1)[0]
    lines = [line.rstrip() for line in text.splitlines() if not line.lstrip().startswith(">")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()[:6000]


def _local_iso(date_header: str | None) -> str:
    try:
        return parsedate_to_datetime(date_header).astimezone().replace(tzinfo=None).isoformat(timespec="seconds")
    except (TypeError, ValueError, IndexError):
        return datetime.now().isoformat(timespec="seconds")


def find_my_sends(checks: list[tuple[str, str]], known: set[str] = frozenset()) -> dict[str, dict]:
    """Emails YOU sent yourself from Gmail: checks = [(hr_email, since_iso)]. Returns, per HR address you wrote to,
    your newest such email {"subject", "body", "message_id", "sent_at"}. Emails the app sent (Message-IDs in `known`)
    don't count. Read-only: nothing is marked read or moved."""
    out: dict[str, dict] = {}
    me = settings.gmail_address
    imap = imaplib.IMAP4_SSL(settings.imap_host)
    try:
        imap.login(settings.gmail_address, settings.gmail_app_password)
        if imap.select('"[Gmail]/All Mail"', readonly=True)[0] != "OK":  # every folder, in any Gmail language
            imap.select('"[Gmail]/Sent Mail"', readonly=True)
        for hr_email, since in checks:
            _, data = imap.search(None, "SINCE", _imap_date(since), "FROM", f'"{me}"', "TO", f'"{hr_email}"')
            for num in reversed((data[0].split() if data and data[0] else [])[-3:]):  # newest first
                _, parts = imap.fetch(num, "(BODY.PEEK[])")
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                if not raw:
                    continue
                msg = email.message_from_bytes(raw, policy=email.policy.default)
                mid = (msg.get("Message-ID") or "").strip()
                if mid and mid in known:
                    continue
                out[hr_email] = {"subject": str(msg.get("Subject") or ""), "body": text_of(msg), "message_id": mid,
                                 "sent_at": _local_iso(msg.get("Date"))}
                break
    finally:
        try:
            imap.logout()
        except imaplib.IMAP4.error:
            pass
    return out


def fetch_replies(checks: list[tuple[str, str, str | None]], known: set[str] = frozenset()) -> list[dict]:
    """checks = [(hr_email, first_sent_at, our Message-ID)]. Returns the messages not in `known` (Message-IDs
    already saved): {"kind": "reply" | "bounce", "hr_email", "from_name", "from_addr", "subject", "body",
    "message_id", "references", "received_at", "auto"}.
    A reply counts if it comes FROM the HR address, or from anyone else in the same thread
    (recruiters often answer from their own address instead of hiring@...). Read-only: nothing is marked read."""
    found: list[dict] = []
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
            kind = "reply"
            _, data = imap.search(None, *query)
            nums = data[0].split() if data and data[0] else []
            if not nums:
                kind = "bounce"
                _, data = imap.search(None, "SINCE", since, "FROM", '"mailer-daemon"', "TEXT", f'"{hr_email}"')
                nums = data[0].split()[-1:] if data and data[0] else []
            for num in nums[-5:]:  # at most the 5 newest per HR
                _, parts = imap.fetch(num, "(BODY.PEEK[])")
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                if not raw:
                    continue
                msg = email.message_from_bytes(raw, policy=email.policy.default)
                mid = (msg.get("Message-ID") or "").strip()
                if mid and mid in known:
                    continue
                name, addr = parseaddr(str(msg.get("From") or ""))
                body = text_of(msg)
                found.append({"kind": kind, "hr_email": hr_email, "from_name": name, "from_addr": addr or hr_email,
                              "subject": str(msg.get("Subject") or ""), "body": body, "message_id": mid,
                              "references": " ".join(str(msg.get("References") or "").split()),
                              "received_at": _local_iso(msg.get("Date")),
                              "auto": kind == "reply" and is_automatic(msg, addr or "", body)})
    finally:
        try:
            imap.logout()
        except imaplib.IMAP4.error:
            pass
    return found
