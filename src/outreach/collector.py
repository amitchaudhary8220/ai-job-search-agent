"""Collect hiring posts from LinkedIn: runs Claude (the `claude` CLI, your subscription) with your
browser extension, then imports what it found into the app and writes the emails.

What the collecting Claude may use: the Claude in Chrome tools, plus ToolSearch to load them.
Nothing else: it cannot run commands, write files, or send email. --permission-mode dontAsk means
anything outside that list is refused instead of waiting for a "yes" nobody is awake to give.
"""

import json
import re
import subprocess
import tempfile
from datetime import datetime, timedelta
from urllib.parse import quote

from . import db, pipeline
from .config import ROOT, settings

RANGES = {"24h": "past-24h", "week": "past-week", "month": "past-month"}
SEARCHES_FILE = ROOT / "searches.txt"
PROMPT_FILE = ROOT / "prompts" / "linkedin_collect.md"
LOG_DIR = ROOT / "data" / "logs"
COLLECT_STATE = {"running": False, "started": None, "last": ""}


def _last_file():
    return settings.db_path.parent / "last_collect.txt"


def auto_range() -> str:
    """24h if the last good collect was within ~30 hours, else a week (first run, or the Mac missed nights)."""
    try:
        last = datetime.fromisoformat(_last_file().read_text().strip())
    except (OSError, ValueError):
        return "week"
    return "24h" if datetime.now() - last < timedelta(hours=30) else "week"


def search_urls(range_key: str) -> list[str]:
    queries = [q.strip() for q in SEARCHES_FILE.read_text().splitlines() if q.strip() and not q.startswith("#")]
    return [f"https://www.linkedin.com/search/results/content/?keywords={quote(q)}"
            f"&datePosted=%22{RANGES[range_key]}%22&sortBy=%22date_posted%22" for q in queries]


def build_prompt(range_key: str, max_posts: int) -> str:
    return (PROMPT_FILE.read_text()
            .replace("{{TARGET_ROLES}}", settings.target_roles)
            .replace("{{MAX_POSTS}}", str(max_posts))
            .replace("{{SEARCHES}}", "\n".join(f"- {u}" for u in search_urls(range_key))))


def leads_from_text(text: str) -> list[dict]:
    """The JSON list in Claude's answer (tolerates a ```json fence or a sentence around it)."""
    text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\[.*\]", text, re.S)
        if not match:
            match = re.search(r"\{.*\}", text, re.S)
        if not match:
            raise ValueError(f"no JSON in Claude's answer: {text[:200]}")
        data = json.loads(match.group(0))
    if isinstance(data, dict):
        if data.get("error"):
            raise RuntimeError(f"LinkedIn stopped the run: {data['error']}")
        data = data.get("leads", [])
    return [d for d in data if isinstance(d, dict)]


def collect(range_key: str = "auto", max_posts: int | None = None, draft: bool = True) -> dict:
    if range_key == "auto":
        range_key = auto_range()
    if range_key not in RANGES:
        raise ValueError(f"range must be one of {list(RANGES)}")
    if COLLECT_STATE["running"]:
        return {"message": "already collecting"}
    max_posts = max_posts or settings.collect_max_posts
    COLLECT_STATE.update(running=True, started=db.now(), last=f"Claude is reading LinkedIn ({range_key})...")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = LOG_DIR / f"collect-{datetime.now():%Y%m%d-%H%M%S}.json"
    try:
        cmd = [settings.claude_bin, "-p", "--chrome", "--model", settings.claude_model,
               "--tools", "ToolSearch",
               "--allowedTools", "ToolSearch", "mcp__claude-in-chrome",
               "--permission-mode", "dontAsk",
               "--no-session-persistence", "--output-format", "json"]
        done = subprocess.run(cmd, input=build_prompt(range_key, max_posts), capture_output=True, text=True,
                              timeout=45 * 60, cwd=tempfile.gettempdir())
        log.write_text(done.stdout or done.stderr or "")
        try:
            out = json.loads(done.stdout)
        except json.JSONDecodeError:
            raise RuntimeError(f"claude CLI failed (exit {done.returncode}): {(done.stderr or done.stdout)[:300]}")
        if out.get("is_error"):
            raise RuntimeError(f"Claude stopped: {str(out.get('result'))[:300]}")
        leads = leads_from_text(out.get("result") or "")
        report = pipeline.add_leads(leads, "linkedin")
        _last_file().write_text(db.now())
        result = {"range": range_key, "found": len(leads), "added": len(report["added"]), "duplicates": len(report["duplicates"]),
                  "rejected": report["rejected"], "log": str(log)}
        if draft and report["added"]:
            result["drafts"] = pipeline.draft_all_new()
        COLLECT_STATE["last"] = (f"LinkedIn ({range_key}): {len(leads)} posts with an email, {result['added']} new, "
                                 f"{result['duplicates']} already known" +
                                 (f", {result['drafts']['drafted']} emails written" if result.get("drafts") else ""))
        return result
    except Exception as e:  # noqa: BLE001  the page shows it; the night log keeps it
        COLLECT_STATE["last"] = f"Collect failed: {e}"
        return {"message": str(e), "log": str(log)}
    finally:
        COLLECT_STATE["running"] = False
