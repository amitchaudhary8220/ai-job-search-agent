"""SQLite storage with the built-in sqlite3 module and plain SQL (like better-sqlite3 in Node).

Two tables:
  leads  = one hiring post: company, role, HR email, the post text, the LLM's fit score.
  emails = what we send for a lead: the first email, later maybe one follow-up.

Times are local-time ISO strings ("2026-12-21T10:15:00"), so "sent today" is a simple prefix match.
"""

import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS resumes (
    id          INTEGER PRIMARY KEY,
    label       TEXT NOT NULL UNIQUE,      -- "GenAI", "Backend", "Full-stack"
    use_for     TEXT NOT NULL DEFAULT '',  -- which jobs it suits; the LLM reads this to pick one
    path        TEXT NOT NULL,             -- the PDF on disk
    is_default  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS leads (
    id          INTEGER PRIMARY KEY,
    company     TEXT,
    role        TEXT,
    hr_name     TEXT,
    hr_email    TEXT NOT NULL,
    location    TEXT,
    experience  TEXT,
    post_url    TEXT,
    post_text   TEXT,
    posted      TEXT,                      -- as LinkedIn shows it: "2d", "1w"
    source      TEXT NOT NULL DEFAULT 'manual',
    fit_score   INTEGER,                   -- 0-10 from the LLM
    fit_reason  TEXT,
    red_flags   TEXT NOT NULL DEFAULT '',  -- "; "-separated
    resume_id   INTEGER REFERENCES resumes(id) ON DELETE SET NULL,  -- which resume to attach (null = default)
    status      TEXT NOT NULL DEFAULT 'active',  -- active | replied | bounced | skipped
    note        TEXT,                      -- why it was skipped, when the reply came, ...
    created_at  TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS leads_post_url ON leads(post_url) WHERE post_url IS NOT NULL;

CREATE TABLE IF NOT EXISTS emails (
    id          INTEGER PRIMARY KEY,
    lead_id     INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,             -- first | followup
    subject     TEXT NOT NULL,
    body        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'draft',   -- draft | approved | sent | failed
    message_id  TEXT,                      -- the Message-ID header, so the follow-up lands in the same thread
    attached    TEXT,                      -- label of the resume that went out with it
    error       TEXT,
    created_at  TEXT NOT NULL,
    sent_at     TEXT
);
CREATE INDEX IF NOT EXISTS emails_lead ON emails(lead_id);

CREATE TABLE IF NOT EXISTS replies (
    id          INTEGER PRIMARY KEY,
    lead_id     INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    from_name   TEXT,
    from_addr   TEXT NOT NULL,
    subject     TEXT,
    body        TEXT,                      -- their message, without the quoted earlier emails
    message_id  TEXT UNIQUE,               -- theirs: our answer sets In-Reply-To to it, so it stays in the thread
    refs        TEXT,                      -- their References header
    received_at TEXT,
    auto        INTEGER NOT NULL DEFAULT 0,  -- 1 = an automatic acknowledgement ("added to our talent pool")
    status      TEXT NOT NULL DEFAULT 'new', -- new (needs an answer) | sent | done (no answer needed)
    draft       TEXT NOT NULL DEFAULT '',  -- our answer: Claude's draft, then your edits
    error       TEXT,
    sent_at     TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS replies_lead ON replies(lead_id);
"""

LEAD_COLUMNS = ("company", "role", "hr_name", "hr_email", "location", "experience", "post_url",
                "post_text", "posted", "source", "fit_score", "fit_reason", "red_flags", "resume_id",
                "status", "note", "apply_url")


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def days_ago(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")


@contextmanager
def connect():
    """One short-lived connection per unit of work: commit on success, always close."""
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(settings.db_path, timeout=15)
    con.row_factory = sqlite3.Row  # rows behave like dicts: row["company"]
    con.execute("PRAGMA foreign_keys = ON")
    try:
        yield con
        con.commit()
    finally:
        con.close()


def init() -> None:
    with connect() as con:
        con.execute("PRAGMA journal_mode = WAL")  # the UI can read while a send is writing
        con.executescript(SCHEMA)
        # Added for job boards (YC, Wellfound): where you apply when the post has no email
        if "apply_url" not in [r[1] for r in con.execute("PRAGMA table_info(leads)")]:
            con.execute("ALTER TABLE leads ADD COLUMN apply_url TEXT")
        # Added for "what is your expected CTC?" replies: the pay research and the range it led to (JSON)
        if "pay" not in [r[1] for r in con.execute("PRAGMA table_info(replies)")]:
            con.execute("ALTER TABLE replies ADD COLUMN pay TEXT")
        # Replies you chose not to answer (spam, a company you don't want), and who never to email again
        if "reject_reason" not in [r[1] for r in con.execute("PRAGMA table_info(replies)")]:
            con.execute("ALTER TABLE replies ADD COLUMN reject_reason TEXT")
        con.execute("""CREATE TABLE IF NOT EXISTS blocked (
            id INTEGER PRIMARY KEY, kind TEXT NOT NULL, value TEXT NOT NULL, label TEXT, reason TEXT,
            reply_id INTEGER, created_at TEXT NOT NULL, UNIQUE (kind, value))""")
        # A send that was interrupted (Mac slept, process killed) left "sending": it may or may not have gone out.
        con.execute("""UPDATE emails SET status = 'failed', error = 'interrupted while sending: check Gmail Sent before approving again'
                       WHERE status = 'sending' AND sent_at < ?""",
                    ((datetime.now() - timedelta(minutes=15)).isoformat(timespec="seconds"),))
        con.execute("""UPDATE replies SET status = 'new', error = 'interrupted while sending: check Gmail Sent before sending again'
                       WHERE status = 'sending'""")
        # First run: the resume from RESUME_PATH in .env becomes the default one.
        if not con.execute("SELECT 1 FROM resumes").fetchone() and settings.resume_path.is_file():
            con.execute("INSERT INTO resumes (label, use_for, path, is_default, created_at) VALUES (?, ?, ?, 1, ?)",
                        (settings.resume_label, settings.resume_use_for, str(settings.resume_path), now()))


# ---------- replies ----------

def add_reply(con, lead_id: int, m: dict) -> int | None:
    """Save one message an HR sent us. Returns its id, or None if it was saved before."""
    cur = con.execute("""INSERT OR IGNORE INTO replies (lead_id, from_name, from_addr, subject, body, message_id, refs,
                         received_at, auto, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                      (lead_id, m.get("from_name"), m["from_addr"], m.get("subject"), m.get("body"), m.get("message_id") or None,
                       m.get("references"), m.get("received_at"), int(bool(m.get("auto"))),
                       "done" if m.get("auto") else "new", now()))
    return cur.lastrowid if cur.rowcount else None


# ---------- resumes ----------

def list_resumes(con) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM resumes ORDER BY is_default DESC, label")]


def add_resume(con, label: str, use_for: str, path: str) -> int:
    first = not con.execute("SELECT 1 FROM resumes").fetchone()
    return con.execute("INSERT INTO resumes (label, use_for, path, is_default, created_at) VALUES (?, ?, ?, ?, ?)",
                       (label, use_for, path, int(first), now())).lastrowid


def update_resume(con, resume_id: int, label: str | None, use_for: str | None, make_default: bool) -> None:
    con.execute("UPDATE resumes SET label = COALESCE(?, label), use_for = COALESCE(?, use_for) WHERE id = ?",
                (label, use_for, resume_id))
    if make_default:
        con.execute("UPDATE resumes SET is_default = (id = ?)", (resume_id,))


def delete_resume(con, resume_id: int) -> None:
    was_default = con.execute("SELECT is_default FROM resumes WHERE id = ?", (resume_id,)).fetchone()
    con.execute("DELETE FROM resumes WHERE id = ?", (resume_id,))
    if was_default and was_default[0]:  # someone else becomes the default
        con.execute("UPDATE resumes SET is_default = 1 WHERE id = (SELECT MIN(id) FROM resumes)")


def resume_for(con, resume_id: int | None) -> dict | None:
    """The lead's chosen resume, or the default one."""
    row = None
    if resume_id:
        row = con.execute("SELECT * FROM resumes WHERE id = ?", (resume_id,)).fetchone()
    row = row or con.execute("SELECT * FROM resumes ORDER BY is_default DESC, id LIMIT 1").fetchone()
    return dict(row) if row else None


# ---------- leads ----------

def find_duplicate(con, post_url: str | None, hr_email: str | None,
                   company: str | None = None, role: str | None = None) -> sqlite3.Row | None:
    """A lead we already have, inside the cooldown:
      - the same post (by link), or
      - the same HR still in play (a skipped lead doesn't block a DIFFERENT job from that HR), or
      - the same HR + company + role, skipped or not: a job you skipped must never come back."""
    if post_url:
        row = con.execute("SELECT * FROM leads WHERE post_url = ?", (post_url,)).fetchone()
        if row:
            return row
    if not hr_email:  # a job board post you apply to on the site: only the same-job check applies
        return recent_same_job(con, company, role) if company and role else None
    cutoff = days_ago(settings.same_hr_cooldown_days)
    row = con.execute(
        """SELECT * FROM leads WHERE lower(hr_email) = lower(?) AND status != 'skipped'
           AND created_at >= ? ORDER BY id DESC LIMIT 1""", (hr_email, cutoff)).fetchone()
    if row or not (company and role):
        return row
    row = con.execute(
        """SELECT * FROM leads WHERE lower(hr_email) = lower(?) AND lower(trim(company)) = lower(trim(?))
           AND lower(trim(role)) = lower(trim(?)) AND created_at >= ? ORDER BY id DESC LIMIT 1""",
        (hr_email, company, role, cutoff)).fetchone()
    return row or recent_same_job(con, company, role)


# Personal mail providers: block the one address, never the whole domain
FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "outlook.com", "hotmail.com", "live.com",
             "rediffmail.com", "icloud.com", "proton.me", "protonmail.com", "zoho.com", "aol.com"}


def block(con, company: str | None, email: str | None, reason: str, reply_id: int | None = None) -> list[str]:
    """Never email this company again: its name, plus the sender's work domain (or the one address on Gmail etc.)."""
    added = []
    rows = []
    if company and _key(company, LEGAL_WORDS):
        rows.append(("company", _key(company, LEGAL_WORDS), company.strip()))
    if email and "@" in email:
        domain = email.lower().rsplit("@", 1)[1].strip()
        rows.append(("email", email.lower().strip(), email.strip()) if domain in FREE_MAIL else ("domain", domain, domain))
    for kind, value, label in rows:
        cur = con.execute("INSERT OR IGNORE INTO blocked (kind, value, label, reason, reply_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                          (kind, value, label, reason, reply_id, now()))
        if cur.rowcount:
            added.append(label)
    return added


def is_blocked(con, company: str | None, email: str | None) -> sqlite3.Row | None:
    """The block entry that stops this lead, or None."""
    checks = []
    if company and _key(company, LEGAL_WORDS):
        checks.append(("company", _key(company, LEGAL_WORDS)))
    if email and "@" in email:
        checks += [("email", email.lower().strip()), ("domain", email.lower().rsplit("@", 1)[1].strip())]
    for kind, value in checks:
        row = con.execute("SELECT * FROM blocked WHERE kind = ? AND value = ?", (kind, value)).fetchone()
        if row:
            return row
    return None


LEGAL_WORDS = {"pvt", "private", "ltd", "limited", "inc", "llp", "llc", "corp", "corporation", "co", "the"}
SYNONYMS = {"sr": "senior", "jr": "junior", "dev": "developer", "engg": "engineer"}


def _key(text: str | None, drop: set[str] = frozenset()) -> str:
    """Spelling-proof form of a company or role: no (brackets), punctuation, spaces, legal suffixes or plural s.
    'Glow Apps Private Limited (Bharat Jagriti)' and 'Glow Apps' -> 'glowapp';
    'Full-Stack Developers (React.js)' and 'Full Stack Developer' -> 'fullstackdeveloper'."""
    text = re.sub(r"\([^)]*\)", " ", (text or "").lower()).replace(".js", "js")
    words = [SYNONYMS.get(w, w) for w in re.findall(r"[a-z0-9+#]+", text) if w not in drop]
    return "".join(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words)


def job_key(company: str | None, role: str | None) -> str | None:
    c, r = _key(company, LEGAL_WORDS), _key(role)
    return f"{c}|{r}" if c and r else None


def recent_same_job(con, company: str | None, role: str | None, exclude_lead: int | None = None,
                    sent_only: bool = False) -> dict | None:
    """Another lead for the same company + role inside SAME_JOB_COOLDOWN_DAYS (default 7), whoever posted it.
    sent_only: only count one whose first email already went out (the last check before sending)."""
    key = job_key(company, role)
    if not key:
        return None
    cutoff = days_ago(settings.same_job_cooldown_days)
    rows = con.execute("""
        SELECT l.id, l.company, l.role, l.status, l.created_at,
               (SELECT MAX(sent_at) FROM emails WHERE lead_id = l.id AND kind IN ('first', 'note')
                AND status = 'sent') AS sent_at
        FROM leads l WHERE l.id != ? ORDER BY l.id DESC""", (exclude_lead or 0,)).fetchall()
    for r in rows:
        when = r["sent_at"] if sent_only else max(r["created_at"], r["sent_at"] or "")
        if when and when >= cutoff and job_key(r["company"], r["role"]) == key:
            return dict(r)
    return None


def insert_lead(con, lead: dict) -> int:
    cols = [c for c in LEAD_COLUMNS if lead.get(c) is not None]
    cur = con.execute(
        f"INSERT INTO leads ({', '.join(cols)}, created_at) VALUES ({', '.join('?' * len(cols))}, ?)",
        [lead[c] for c in cols] + [now()])
    return cur.lastrowid


def get_lead(con, lead_id: int) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()


def set_lead_status(con, lead_id: int, status: str, note: str | None = None) -> None:
    con.execute("UPDATE leads SET status = ?, note = COALESCE(?, note) WHERE id = ?", (status, note, lead_id))


def leads_with_latest_email(con) -> list[dict]:
    """Every lead plus its newest email (if any) and when its first email went out."""
    rows = con.execute("""
        SELECT l.*, r.label AS resume_label,
               e.id AS email_id, e.kind, e.subject, e.body, e.status AS email_status, e.error,
               e.sent_at AS email_sent_at,
               (SELECT MIN(sent_at) FROM emails WHERE lead_id = l.id AND status = 'sent') AS first_sent_at
        FROM leads l
        LEFT JOIN resumes r ON r.id = l.resume_id
        LEFT JOIN emails e ON e.id = (SELECT MAX(id) FROM emails WHERE lead_id = l.id)
        ORDER BY l.id DESC""").fetchall()
    return [dict(r) for r in rows]


# ---------- emails ----------

def add_email(con, lead_id: int, kind: str, subject: str, body: str, status: str = "draft") -> int:
    cur = con.execute(
        "INSERT INTO emails (lead_id, kind, subject, body, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (lead_id, kind, subject, body, status, now()))
    return cur.lastrowid


def get_email(con, email_id: int) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM emails WHERE id = ?", (email_id,)).fetchone()


def emails_for(con, lead_id: int) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM emails WHERE lead_id = ? ORDER BY id", (lead_id,)).fetchall()


def sent_today(con) -> int:
    today = datetime.now().date().isoformat()
    return con.execute("""SELECT COUNT(*) FROM emails WHERE status IN ('sent', 'sending') AND kind != 'note'
                          AND sent_at LIKE ?""", (today + "%",)).fetchone()[0]  # notes go via a site, not Gmail


def last_sent_to(con, hr_email: str, exclude_lead: int) -> sqlite3.Row | None:
    """A first email already sent to this address from another lead, inside the cooldown."""
    return con.execute(
        """SELECT e.sent_at, l.company, l.role FROM emails e JOIN leads l ON l.id = e.lead_id
           WHERE lower(l.hr_email) = lower(?) AND l.id != ? AND e.status = 'sent' AND e.sent_at >= ?
           ORDER BY e.sent_at DESC LIMIT 1""",
        (hr_email, exclude_lead, days_ago(settings.same_hr_cooldown_days))).fetchone()
