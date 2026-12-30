"""Learning log: what you learned, and posts for LinkedIn and X that you publish yourself. The app never posts.

Sources, each switched on or off on the page:
  claude   your own messages in Claude Code sessions (~/.claude/projects)        free
  github   your public GitHub activity (pushes, new repos, stars)               free
  chatgpt  chats in one ChatGPT project, read by Claude in your Brave            Claude tokens
  udemy    course progress on "My learning", read by Claude in your Brave        Claude tokens
  notes    anything you paste (Colab, lecture titles)                           free
Two batches a day (scripts/schedule.sh): the day batch at LEARN_DAY_AT (17:30) covers the day, for an X post at 18:00;
the night batch at LEARN_NIGHT_AT (06:30) covers the evening and night, for a LinkedIn post at 07:00-09:00."""
import json
import re
import subprocess
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from . import db, llm
from .config import settings

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"
SOURCES = ("claude", "github", "chatgpt", "udemy")
READ_STATE = {"running": "", "last": ""}     # which Brave read is running, and how the last one ended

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
BATCHES = """CREATE TABLE IF NOT EXISTS learning_batches (
    id          INTEGER PRIMARY KEY,
    day         TEXT NOT NULL,
    slot        TEXT NOT NULL,
    summaries   TEXT NOT NULL,       -- JSON: source label -> its summary (the Summary section)
    created_at  TEXT NOT NULL)"""
READS = """CREATE TABLE IF NOT EXISTS learning_reads (
    id      INTEGER PRIMARY KEY,
    source  TEXT NOT NULL,          -- chatgpt | udemy
    at      TEXT NOT NULL,
    data    TEXT NOT NULL,          -- JSON as Claude returned it (chatgpt: items, udemy: courses)
    text    TEXT NOT NULL DEFAULT '')   -- what goes to the writer: new chats, or progress since the last read"""
SRC_LABEL = {"claude": "Claude Code", "github": "GitHub", "chatgpt": "ChatGPT", "udemy": "Udemy",
             "link": "Chats you picked", "notes": "Your notes"}


def _ensure(con) -> None:
    con.execute(SCHEMA)
    con.execute(READS)
    con.execute(BATCHES)
    if "slot" not in [r[1] for r in con.execute("PRAGMA table_info(learning)")]:
        con.execute("ALTER TABLE learning ADD COLUMN slot TEXT NOT NULL DEFAULT 'manual'")
    if "material" not in [r[1] for r in con.execute("PRAGMA table_info(learning)")]:
        con.execute("ALTER TABLE learning ADD COLUMN material TEXT NOT NULL DEFAULT '{}'")   # JSON: source -> what it gave
    if "batch_id" not in [r[1] for r in con.execute("PRAGMA table_info(learning)")]:
        con.execute("ALTER TABLE learning ADD COLUMN batch_id INTEGER")


def _me_file() -> Path:
    return settings.db_path.parent / "me.json"


def me() -> dict:
    try:
        saved = json.loads(_me_file().read_text())
    except (OSError, ValueError):
        saved = {}
    on = saved.get("sources") or {}
    return {"linkedin_url": saved.get("linkedin_url", settings.sender_linkedin or ""), "x_url": saved.get("x_url", ""),
            "github_user": saved.get("github_user", ""), "chatgpt_project": saved.get("chatgpt_project", "Learning"),
            "sources": {s: bool(on.get(s, s in ("claude", "github"))) for s in SOURCES}}


def save_me(changes: dict) -> dict:
    cur = me()
    for k in ("linkedin_url", "x_url", "github_user", "chatgpt_project"):
        if isinstance(changes.get(k), str):
            cur[k] = changes[k].strip().rstrip("/").split("/")[-1] if k == "github_user" else changes[k].strip()
    for k, v in (changes.get("sources") or {}).items():
        if k in SOURCES:
            cur["sources"][k] = bool(v)
    _me_file().parent.mkdir(parents=True, exist_ok=True)
    _me_file().write_text(json.dumps(cur, indent=2))
    return cur


def _hm(text: str) -> tuple[int, int]:
    h, m = (text or "0:0").split(":")
    return int(h), int(m)


def window(slot: str, now: datetime | None = None) -> tuple[datetime, datetime]:
    """The time a batch covers, local time. day: from the end of the night batch until now; night: from the day batch
    yesterday evening until now; anything else (a click on the page): today so far."""
    now = now or datetime.now()
    at = lambda d, hm: datetime.combine(d, datetime.min.time()).replace(hour=_hm(hm)[0], minute=_hm(hm)[1])  # noqa: E731
    if slot == "day":
        return at(now.date(), settings.learn_night_at), now
    if slot == "night":
        start = at(now.date(), settings.learn_day_at)
        return (start if start < now else start - timedelta(days=1)), now
    return datetime.combine(now.date(), datetime.min.time()), now


def _local(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
    except (ValueError, AttributeError):
        return None


def claude_messages(start: datetime, end: datetime, root: Path | None = None) -> list[str]:
    """Your own messages from Claude Code sessions between start and end (local time): the questions show what you
    worked on. Tool output, reminders and pasted blocks are left out; each message is cut to 400 characters."""
    root = root or settings.claude_projects_dir
    out: list[str] = []
    if not root.is_dir():
        return out
    for f in sorted(root.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime):
        if datetime.fromtimestamp(f.stat().st_mtime) < start:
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
            t = _local(o.get("timestamp", ""))
            if o.get("type") != "user" or o.get("isMeta") or not t or not (start <= t <= end):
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


def github_activity(user: str, start: datetime, end: datetime) -> list[str]:
    """Public GitHub activity between start and end: pushes (with commit messages), new repos, stars, forks, PRs."""
    if not user:
        return []
    r = httpx.get(f"https://api.github.com/users/{user}/events/public", params={"per_page": 100}, timeout=20,
                  headers={"User-Agent": "job-outreach/0.1 (personal job search tool)", "Accept": "application/vnd.github+json"})
    r.raise_for_status()
    out = []
    for e in r.json():
        t, repo, pl = _local(e.get("created_at", "")), e.get("repo", {}).get("name", ""), e.get("payload") or {}
        if not t or not (start <= t <= end):
            continue
        kind = e.get("type")
        if kind == "PushEvent":
            msgs = [c.get("message", "").splitlines()[0] for c in pl.get("commits", [])][:5]
            out.append(f"pushed to {repo}: " + ("; ".join(m for m in msgs if m) or f"{pl.get('size', 1)} commit(s)"))
        elif kind == "CreateEvent" and pl.get("ref_type") == "repository":
            out.append(f"created the repo {repo}" + (f": {pl['description']}" if pl.get("description") else ""))
        elif kind == "WatchEvent":
            out.append(f"starred {repo}")
        elif kind == "ForkEvent":
            out.append(f"forked {repo}")
        elif kind == "PullRequestEvent":
            out.append(f"{pl.get('action')} a pull request in {repo}: {(pl.get('pull_request') or {}).get('title', '')}")
    return out


def _browser_read(prompt: str) -> dict:
    """One read-only Claude run in your Brave (the same set-up as the LinkedIn read)."""
    cmd = [settings.claude_bin, "-p", "--chrome", "--model", settings.claude_model,
           *(["--effort", settings.claude_effort] if settings.claude_effort else []),
           "--tools", "ToolSearch", "--allowedTools", "ToolSearch", "mcp__claude-in-chrome",
           "--permission-mode", "dontAsk", "--no-session-persistence", "--output-format", "json"]
    done = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=20 * 60, cwd=tempfile.gettempdir())
    try:
        out = json.loads(done.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude CLI failed (exit {done.returncode}): {(done.stderr or done.stdout)[:300]}")
    if out.get("is_error"):
        raise RuntimeError(f"Claude stopped: {str(out.get('result'))[:300]}")
    m = re.search(r"\{.*\}", out.get("result") or "", re.S)
    data = json.loads(m.group(0)) if m else {}
    if data.get("error"):
        raise RuntimeError(str(data["error"]))
    return data


def _last_read(con, source: str):
    return con.execute("SELECT * FROM learning_reads WHERE source = ? ORDER BY id DESC LIMIT 1", (source,)).fetchone()


def _seen_chats(con) -> list[str]:
    rows = con.execute("SELECT data FROM learning_reads WHERE source = 'chatgpt' ORDER BY id DESC LIMIT 10").fetchall()
    return list(dict.fromkeys(i.get("title", "") for r in rows for i in json.loads(r["data"]).get("items", []) if i.get("title")))[:20]


def read_source(source: str, since: datetime | None = None) -> dict:
    """Read ChatGPT or Udemy now and save what is new. Returns {"source", "text", "count"}."""
    if source not in ("chatgpt", "udemy"):
        raise ValueError("only chatgpt and udemy are read in the browser")
    if READ_STATE["running"]:
        raise RuntimeError(f"already reading {READ_STATE['running']}")
    READ_STATE["running"] = source
    try:
        with db.connect() as con:
            _ensure(con)
            prev, seen = _last_read(con, source), _seen_chats(con)
        if source == "chatgpt":
            since = since or (datetime.fromisoformat(prev["at"]) if prev else datetime.now() - timedelta(hours=24))
            prompt = ((PROMPTS / "chatgpt_learning.md").read_text().replace("{{PROJECT}}", me()["chatgpt_project"] or "Learning")
                      .replace("{{SINCE}}", f"since {since:%d %b %H:%M}").replace("{{SEEN}}", "; ".join(seen) or "none yet"))
            data = _browser_read(prompt)
            items = [i for i in data.get("items", []) if isinstance(i, dict)]
            text = "\n".join(f"{i.get('title', '')}:\n{i.get('summary', '')}" for i in items)
            data, count = {"items": items}, len(items)
        else:
            data = _browser_read((PROMPTS / "udemy_learning.md").read_text())
            courses = [c for c in data.get("courses", []) if isinstance(c, dict)]
            before = {c.get("course"): c.get("progress", 0) for c in (json.loads(prev["data"]).get("courses", []) if prev else [])}
            lines = []
            for c in courses:
                was, now = before.get(c.get("course")), c.get("progress", 0) or 0
                if prev is None or was is None:
                    if now:
                        lines.append(f"{c.get('course')}: {now}% done" + (f", at {c['where']}" if c.get("where") else ""))
                elif now > (was or 0):
                    lines.append(f"{c.get('course')}: {was}% -> {now}%" + (f", now at {c['where']}" if c.get("where") else ""))
            text, data, count = "\n".join(lines), {"courses": courses}, len(lines)
        with db.connect() as con:
            _ensure(con)
            con.execute("INSERT INTO learning_reads (source, at, data, text) VALUES (?, ?, ?, ?)",
                        (source, db.now(), json.dumps(data), text))
        READ_STATE["last"] = f"{source}: {count} new" if count else f"{source}: nothing new"
        return {"source": source, "text": text, "count": count}
    except Exception as e:
        READ_STATE["last"] = f"{source}: {e}"
        raise
    finally:
        READ_STATE["running"] = ""


CHAT_LINK_RE = re.compile(r"^https://(chatgpt\.com|chat\.openai\.com|claude\.ai)/(c|chat|share|g/[\w-]+/c)/[\w-]+", re.I)
# A whole project: chatgpt.com/g/g-p-<id>-<name>/project (or without /project), claude.ai/project/<id>
PROJECT_LINK_RE = re.compile(r"^https://(chatgpt\.com/g/g-p-[\w-]+(/project)?/?|claude\.ai/project/[\w-]+/?)(\?.*)?$", re.I)
LINK_HELP = ("Paste a ChatGPT or Claude link: a chat (chatgpt.com/c/..., claude.ai/chat/..., a /share/ link) "
             "or a whole project (chatgpt.com/g/g-p-.../project, claude.ai/project/...)")
PROJECT_MAX_CHATS = 6


def link_ok(url: str) -> bool:
    url = url.strip()
    return bool(CHAT_LINK_RE.match(url) or PROJECT_LINK_RE.match(url))


def read_link(url: str) -> dict:
    """Read one ChatGPT or Claude conversation by its link (Claude in your Brave, read-only) and save a summary."""
    url = url.strip()
    if not link_ok(url):
        raise ValueError(LINK_HELP)
    if READ_STATE["running"]:
        raise RuntimeError(f"already reading {READ_STATE['running']}")
    READ_STATE["running"] = "link"
    site = "Claude" if "claude.ai" in url else "ChatGPT"
    try:
        if PROJECT_LINK_RE.match(url):
            item = _read_project(url, site)
            if item is None:
                READ_STATE["last"] = f"{site} project: no new chats since the last read"
                return {}
            text = item.pop("text")
        else:
            data = _browser_read((PROMPTS / "chat_link.md").read_text().replace("{{URL}}", url.split("?")[0]))
            item = {"title": str(data.get("title") or "chat"), "summary": str(data.get("summary") or ""), "site": site, "url": url}
            text = f"{site} chat \"{item['title']}\":\n{item['summary']}"
        with db.connect() as con:
            _ensure(con)
            cur = con.execute("INSERT INTO learning_reads (source, at, data, text) VALUES ('link', ?, ?, ?)",
                              (db.now(), json.dumps(item), text))
            item["id"] = cur.lastrowid
        READ_STATE["last"] = f"read the {site} chat \"{item['title']}\""
        return item
    except Exception as e:
        READ_STATE["last"] = f"chat link: {e}"
        raise
    finally:
        READ_STATE["running"] = ""


def _read_project(url: str, site: str) -> dict | None:
    """Read the newest chats of one project, skipping chats summarized from it before. None if nothing new."""
    base = url.split("?")[0].rstrip("/")
    seen: list[str] = []
    with db.connect() as con:
        _ensure(con)
        for r in con.execute("SELECT data FROM learning_reads WHERE source = 'link'").fetchall():
            d = json.loads(r["data"])
            if d.get("project_url") == base:
                seen += d.get("chats", [])
    prompt = ((PROMPTS / "chat_project_link.md").read_text().replace("{{URL}}", base)
              .replace("{{MAX}}", str(PROJECT_MAX_CHATS))
              .replace("{{SEEN}}", ", ".join(f'"{t}"' for t in seen) if seen else "none yet"))
    data = _browser_read(prompt)
    items = [i for i in (data.get("items") or []) if str(i.get("summary") or "").strip()]
    if not items:
        return None
    name = str(data.get("project") or "project")
    titles = [str(i.get("title") or "chat") for i in items]
    summary = "\n".join(f"## {t}\n{str(i['summary']).strip()}" for t, i in zip(titles, items))
    text = f"{site} project \"{name}\":\n" + "\n".join(
        f"chat \"{t}\":\n{str(i['summary']).strip()}" for t, i in zip(titles, items))
    return {"title": f"{name} ({len(items)} chat{'s' if len(items) != 1 else ''})", "summary": summary, "site": site,
            "url": url, "project_url": base, "chats": titles, "text": text}


def link_reads(limit: int = 6) -> list[dict]:
    with db.connect() as con:
        _ensure(con)
        rows = con.execute("SELECT id, at, data FROM learning_reads WHERE source = 'link' ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [{**json.loads(r["data"]), "id": r["id"], "at": r["at"]} for r in rows]


def reads_since(start: datetime) -> dict[str, str]:
    """What the browser reads found since start, per source (only reads that found something)."""
    with db.connect() as con:
        _ensure(con)
        rows = con.execute("SELECT source, text FROM learning_reads WHERE at >= ? AND text != '' ORDER BY id",
                           (start.isoformat(timespec="seconds"),)).fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["source"], []).append(r["text"])
    return {k: "\n".join(v) for k, v in out.items()}


def sources_status() -> dict:
    now = datetime.now()
    start, _ = window("today", now)
    with db.connect() as con:
        _ensure(con)
        last = {s: _last_read(con, s) for s in ("chatgpt", "udemy")}
    m = me()
    return {"claude_today": len(claude_messages(start, now)), "running": READ_STATE["running"], "last": READ_STATE["last"],
            "reads": {s: ({"at": r["at"], "found": r["text"].count("\n") + 1 if r["text"] else 0} if r else None) for s, r in last.items()},
            "schedule": {"day": settings.learn_day_at, "night": settings.learn_night_at}, "github_user": m["github_user"],
            "links": link_reads()}


def batches(limit: int = 30) -> list[dict]:
    with db.connect() as con:
        _ensure(con)
        rows = con.execute("SELECT * FROM learning_batches ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        ids = {r["id"]: [x["id"] for x in con.execute("SELECT id FROM learning WHERE batch_id = ? ORDER BY id", (r["id"],))] for r in rows}
    return [{**dict(r), "summaries": json.loads(r["summaries"]), "entry_ids": ids[r["id"]]} for r in rows]


def entries() -> list[dict]:
    with db.connect() as con:
        _ensure(con)
        rows = con.execute("SELECT * FROM learning ORDER BY day DESC, id DESC").fetchall()
    out = []
    for r in rows:
        e = dict(r)
        e["learned"], e["built"], e["material"] = json.loads(e["learned"]), json.loads(e["built"]), json.loads(e.get("material") or "{}")
        out.append(e)
    return out


def draft(day: str | None, notes: str, use_claude: bool = True, slot: str = "manual", only_notes: bool = False) -> dict:
    """Write an entry from every source that is on. slot day / night: the scheduled batches (their own time window);
    manual: a click on the page, covering `day` (today by default)."""
    on = me()["sources"]
    if slot in ("day", "night"):
        start, end = window(slot)
        day = end.date().isoformat()
    else:
        day = day or date.today().isoformat()
        start = datetime.fromisoformat(day)
        end = min(datetime.now(), start + timedelta(days=1))
    parts, sources, by_source = [], [], {}
    if only_notes:                                   # "Make an entry from this chat": nothing but what was passed in
        on = {k: False for k in on}
        use_claude = False
    if use_claude and on["claude"]:
        msgs = claude_messages(start, end)
        if msgs:
            parts.append("My messages in Claude Code sessions:\n" + "\n".join(f"- {m}" for m in msgs))
            sources.append(f"{len(msgs)} Claude Code messages")
            by_source["claude"] = msgs
    if on["github"]:
        try:
            gh = github_activity(me()["github_user"], start, end)
        except httpx.HTTPError:
            gh = []
        if gh:
            parts.append("My GitHub activity:\n" + "\n".join(f"- {g}" for g in gh))
            sources.append(f"{len(gh)} GitHub events")
            by_source["github"] = gh
    for src, text in ({} if only_notes else reads_since(start)).items():
        if on.get(src) or src == "link":             # a chat you asked for by link always counts
            parts.append({"chatgpt": "My ChatGPT learning chats (summaries):", "udemy": "My Udemy course progress:",
                          "link": "Chats I picked (summaries):"}[src] + "\n" + text)
            sources.append({"chatgpt": "ChatGPT", "udemy": "Udemy", "link": "chat links"}[src])
            by_source[src] = [x for x in text.splitlines() if x.strip()]
    if notes.strip():
        parts.append("My notes, ChatGPT chats or Colab work (pasted):\n" + notes.strip())
        sources.append("your pasted notes")
        by_source["notes"] = [x for x in notes.strip().splitlines() if x.strip()]
    if not parts:
        raise ValueError("Nothing to write from in that time: no Claude Code messages, GitHub activity or reads, and no notes. Paste your notes, or read ChatGPT / Udemy first.")
    # Step 1: a summary per source. Long raw material (your Claude Code messages, pasted notes) gets one cheap
    # summarizing call so nothing is cut off at random; short or already-summarized sources are used as they are.
    summaries = {}
    for key, lines in by_source.items():
        text = "\n".join(lines)
        if key in ("claude", "notes") or len(text) > 3000:
            text = llm.summarize_source(SRC_LABEL[key], text)
        if text.strip():
            summaries[SRC_LABEL[key]] = text.strip()
    if not summaries:
        raise ValueError("Nothing worth a post in that time: the sources had no learning in them (work chores and job hunting are left out).")
    # Step 2: merge what belongs together into topics, one LinkedIn + X post each (separate topics, separate posts)
    topics = llm.plan_posts(day, summaries)
    if not topics:
        raise ValueError("Claude found nothing worth posting in that material. Add notes, or read a chat first.")
    with db.connect() as con:
        _ensure(con)
        bid = con.execute("INSERT INTO learning_batches (day, slot, summaries, created_at) VALUES (?, ?, ?, ?)",
                          (day, slot, json.dumps(summaries), db.now())).lastrowid
        ids = []
        for d in topics:
            used = {k: v for k, v in summaries.items() if k in d.sources} or summaries
            ids.append(con.execute("""INSERT INTO learning (day, title, learned, built, sources, linkedin, x, created_at, slot, material, batch_id)
                                      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                   (day, d.title, json.dumps(d.learned), json.dumps(d.built), " + ".join(d.sources) or ", ".join(sources),
                                    d.linkedin_post, d.x_post, db.now(), slot,
                                    json.dumps({k: [x for x in v.splitlines() if x.strip()] for k, v in used.items()}), bid)).lastrowid)
    got = {e["id"]: e for e in entries()}
    return {"batch": bid, "entries": [got[i] for i in ids]}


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


def batch(slot: str) -> dict:
    """The scheduled run: read ChatGPT and Udemy if they are on, then write the entry. Never raises for "nothing new"."""
    start, _ = window(slot)
    log = {"slot": slot, "reads": {}}
    for src in ("chatgpt", "udemy"):
        if me()["sources"][src]:
            try:
                log["reads"][src] = read_source(src, since=start if src == "chatgpt" else None)["count"]
            except Exception as e:  # a failed read must not stop the entry
                log["reads"][src] = f"failed: {e}"
    try:
        e = draft(None, "", True, slot)
        log["entry"] = "; ".join(x["title"] for x in e["entries"])
    except ValueError as e:
        log["entry"] = None
        log["note"] = str(e)
    return log
