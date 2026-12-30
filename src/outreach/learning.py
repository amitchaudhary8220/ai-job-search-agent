"""Learning log: what you learned each day, and posts for LinkedIn and X that you publish yourself.

Sources: today's Claude Code sessions (your own messages, read from ~/.claude/projects) plus anything you paste
(ChatGPT chats, Colab notes). One Claude call turns them into an entry and two drafts. The app never posts."""
import json
from datetime import date, datetime, timezone
from pathlib import Path

from . import db, llm
from .config import settings

SCHEMA = """CREATE TABLE IF NOT EXISTS learning (
    id          INTEGER PRIMARY KEY,
    day         TEXT NOT NULL,
    title       TEXT NOT NULL,
    learned     TEXT NOT NULL DEFAULT '[]',   -- JSON list
    built       TEXT NOT NULL DEFAULT '[]',   -- JSON list
    sources     TEXT NOT NULL DEFAULT '',
    linkedin    TEXT NOT NULL DEFAULT '',
    x           TEXT NOT NULL DEFAULT '',
    linkedin_posted_at TEXT,
    x_posted_at TEXT,
    created_at  TEXT NOT NULL)"""
MAX_CHARS = 14000          # what goes to Claude: enough for a day, cheap


def _ensure(con) -> None:
    con.execute(SCHEMA)


def _me_file() -> Path:
    return settings.db_path.parent / "me.json"


def me() -> dict:
    try:
        saved = json.loads(_me_file().read_text())
    except (OSError, ValueError):
        saved = {}
    return {"linkedin_url": saved.get("linkedin_url", settings.sender_linkedin or ""), "x_url": saved.get("x_url", "")}


def save_me(linkedin_url: str | None, x_url: str | None) -> dict:
    cur = me()
    if linkedin_url is not None:
        cur["linkedin_url"] = linkedin_url.strip()
    if x_url is not None:
        cur["x_url"] = x_url.strip()
    _me_file().parent.mkdir(parents=True, exist_ok=True)
    _me_file().write_text(json.dumps(cur, indent=2))
    return cur


def _local_day(ts: str) -> str | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return None


def claude_messages(day: str, root: Path | None = None) -> list[str]:
    """Your own messages from Claude Code sessions on `day` (local time): the questions show what you worked on.
    Tool output, reminders and pasted blocks are left out; each message is cut to 400 characters."""
    root = root or settings.claude_projects_dir
    out: list[str] = []
    if not root.is_dir():
        return out
    for f in sorted(root.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime):
        if datetime.fromtimestamp(f.stat().st_mtime).date().isoformat() < day:
            continue
        project = f.parent.name.split("-")[-1] or f.parent.name
        try:
            lines = f.read_text(errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") != "user" or o.get("isMeta") or _local_day(o.get("timestamp", "")) != day:
                continue
            content = (o.get("message") or {}).get("content")
            if isinstance(content, list):             # the editor extensions store a list of blocks
                if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in content):
                    continue
                content = " ".join(x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") == "text"
                                   and not x.get("text", "").lstrip().startswith("<"))
            if not isinstance(content, str) or content.lstrip().startswith("<") or len(content.strip()) < 15:
                continue
            where = Path(o.get("cwd") or "").name or project
            out.append(f"[{where}] " + " ".join(content.split())[:400])
    return out


def entries() -> list[dict]:
    with db.connect() as con:
        _ensure(con)
        rows = con.execute("SELECT * FROM learning ORDER BY day DESC, id DESC").fetchall()
    out = []
    for r in rows:
        e = dict(r)
        e["learned"], e["built"] = json.loads(e["learned"]), json.loads(e["built"])
        out.append(e)
    return out


def draft(day: str | None, notes: str, use_claude: bool = True) -> dict:
    day = day or date.today().isoformat()
    parts, sources = [], []
    if use_claude:
        msgs = claude_messages(day)
        if msgs:
            parts.append("My messages in Claude Code sessions today:\n" + "\n".join(f"- {m}" for m in msgs))
            sources.append(f"{len(msgs)} Claude Code messages")
    if notes.strip():
        parts.append("My notes, ChatGPT chats or Colab work (pasted):\n" + notes.strip())
        sources.append("your pasted notes")
    if not parts:
        raise ValueError("Nothing to write from: no Claude Code sessions that day and no notes. Paste a ChatGPT chat or your notes.")
    material = "\n\n".join(parts)[:MAX_CHARS]
    d = llm.draft_learning(day, material)
    with db.connect() as con:
        _ensure(con)
        cur = con.execute("""INSERT INTO learning (day, title, learned, built, sources, linkedin, x, created_at)
                             VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                          (day, d.title, json.dumps(d.learned), json.dumps(d.built), ", ".join(sources),
                           d.linkedin_post, d.x_post, db.now()))
        eid = cur.lastrowid
    return next(e for e in entries() if e["id"] == eid)


def update(eid: int, linkedin: str | None = None, x: str | None = None, posted: str | None = None,
           unposted: str | None = None) -> dict:
    with db.connect() as con:
        _ensure(con)
        if not con.execute("SELECT 1 FROM learning WHERE id = ?", (eid,)).fetchone():
            raise KeyError(eid)
        if linkedin is not None:
            con.execute("UPDATE learning SET linkedin = ? WHERE id = ?", (linkedin, eid))
        if x is not None:
            con.execute("UPDATE learning SET x = ? WHERE id = ?", (x, eid))
        for site, value in ((posted, db.now()), (unposted, None)):
            if site in ("linkedin", "x"):
                con.execute(f"UPDATE learning SET {site}_posted_at = ? WHERE id = ?", (value, eid))
    return next(e for e in entries() if e["id"] == eid)


def delete(eid: int) -> None:
    with db.connect() as con:
        _ensure(con)
        con.execute("DELETE FROM learning WHERE id = ?", (eid,))
