"""Collect hiring posts from LinkedIn, X and Reddit: runs Claude (the `claude` CLI, your subscription) with your
browser extension, then imports what it found into the app and writes the emails.

What the collecting Claude may use: the Claude in Chrome tools, plus ToolSearch to load them.
Nothing else: it cannot run commands, write files, or send email. --permission-mode dontAsk means
anything outside that list is refused instead of waiting for a "yes" nobody is awake to give.
"""

import json
import math
import re
import subprocess
import tempfile
import time
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from urllib.parse import quote

from . import db, mongo_sync, pipeline
from .config import ROOT, settings

RANGES = {"24h": "past-24h", "week": "past-week", "month": "past-month"}
SEARCHES_FILE = ROOT / "searches.txt"
PROMPT_FILE = ROOT / "prompts" / "linkedin_collect.md"
LOG_DIR = ROOT / "data" / "logs"
COLLECT_STATE = {"running": False, "started": None, "last": "", "site": ""}
DAYS = {"24h": 1, "week": 7, "month": 30}


def _queries(path) -> list[str]:
    return [q.strip() for q in path.read_text().splitlines() if q.strip() and not q.startswith("#")]


def _linkedin_urls(range_key: str) -> list[str]:
    return [f"https://www.linkedin.com/search/results/content/?keywords={quote(q)}"
            f"&datePosted=%22{RANGES[range_key]}%22&sortBy=%22date_posted%22" for q in _queries(SEARCHES_FILE)]


def _x_urls(range_key: str) -> list[str]:
    since = (date.today() - timedelta(days=DAYS[range_key])).isoformat()
    return [f"https://x.com/search?q={quote(f'{q} since:{since}')}&src=typed_query&f=live"
            for q in _queries(ROOT / "searches_x.txt")]


def _reddit_urls(range_key: str) -> list[str]:
    t = "month" if range_key == "month" else "week"  # a day of Reddit has almost no hiring posts
    urls = []
    for q in _queries(ROOT / "searches_reddit.txt"):
        sub, _, words = q.partition(" ")
        if sub.startswith("r/") and words:
            urls.append(f"https://www.reddit.com/{sub}/search/?q={quote(words)}&restrict_sr=1&sort=new&t={t}")
        else:
            urls.append(f"https://www.reddit.com/search/?q={quote(q)}&type=posts&sort=new&t={t}")
    return urls


# The sites Claude reads in your Brave, with your logins (BROWSER_SITES in .env picks which, in this order)
SITES = {
    "linkedin": {"label": "LinkedIn", "prompt": PROMPT_FILE, "urls": _linkedin_urls},
    "x": {"label": "X", "prompt": ROOT / "prompts" / "x_collect.md", "urls": _x_urls},
    "reddit": {"label": "Reddit", "prompt": ROOT / "prompts" / "reddit_collect.md", "urls": _reddit_urls},
}


def browser_sites() -> list[str]:
    return [x.strip() for x in settings.browser_sites.split(",") if x.strip() in SITES]


def _last_file():
    return settings.db_path.parent / "last_collect.txt"


def _summary_file():
    return settings.db_path.parent / "last_collect.json"


def _reads_file():
    return settings.db_path.parent / "last_read.json"


def last_reads() -> dict[str, datetime]:
    """When each site was last read with Claude successfully."""
    try:
        return {k: datetime.fromisoformat(v) for k, v in json.loads(_reads_file().read_text()).items()}
    except (OSError, ValueError):
        last = last_collect()  # before this file existed, a good collect always included LinkedIn
        return {"linkedin": last} if last else {}


def _mark_read(site: str) -> None:
    reads = {k: v.isoformat(timespec="seconds") for k, v in last_reads().items()}
    reads[site] = db.now()
    _reads_file().parent.mkdir(parents=True, exist_ok=True)
    _reads_file().write_text(json.dumps(reads))


def fresh_sites(sites: list[str], now: datetime | None = None, gap_hours: float | None = None) -> dict[str, datetime]:
    """The sites read within the gap (COLLECT_MIN_GAP_HOURS for the night run, COLLECT_MANUAL_GAP_HOURS when you
    click Collect): reading them again sooner would only spend tokens on posts already seen."""
    gap_hours = settings.collect_min_gap_hours if gap_hours is None else gap_hours
    if not gap_hours:
        return {}
    now = now or datetime.now()
    gap = timedelta(hours=gap_hours)
    return {s: t for s, t in last_reads().items() if s in sites and now - t < gap}


def skip_text(site: str, read_at: datetime, now: datetime | None = None, label: str | None = None,
              gap_hours: float | None = None) -> str:
    now = now or datetime.now()
    hours = (now - read_at).total_seconds() / 3600
    nxt = read_at + timedelta(hours=settings.collect_min_gap_hours if gap_hours is None else gap_hours)
    day = "" if nxt.date() == now.date() else " tomorrow"
    return (f"{label or SITES[site]['label']}: read {hours:.1f} hours ago (at {read_at:%H:%M}), skipped to save Claude tokens; "
            f"next read after {nxt:%H:%M}{day}")


def save_summary(ok: bool, text: str, sites: dict | None = None) -> None:
    """What the last collect did, for the page: survives refreshes, restarts and the night job's own process."""
    _summary_file().parent.mkdir(parents=True, exist_ok=True)
    _summary_file().write_text(json.dumps({"at": db.now(), "ok": ok, "text": text, **({"sites": sites} if sites else {})}))


def last_collect_summary() -> dict | None:
    try:
        return json.loads(_summary_file().read_text())
    except (OSError, ValueError):
        done = last_collect()  # a collect from before this summary file existed: at least say when
        return {"at": done.isoformat(timespec="seconds"), "ok": True, "text": "finished (details in data/logs)"} if done else None


def last_collect() -> datetime | None:
    try:
        return datetime.fromisoformat(_last_file().read_text().strip())
    except (OSError, ValueError):
        return None


def window_start(now: datetime | None = None) -> datetime | None:
    """When the night window we are in began (e.g. today 00:00), or None outside it.
    Works for windows across midnight too, like 23:00-05:00."""
    now = now or datetime.now()
    a, b = (clock_time.fromisoformat(x.strip()) for x in settings.night_window.split("-"))
    t = now.time()
    if a <= b:
        return datetime.combine(now.date(), a) if a <= t < b else None
    if t >= a:
        return datetime.combine(now.date(), a)
    return datetime.combine(now.date() - timedelta(days=1), a) if t < b else None


LIMIT_RE = re.compile(r"usage limit|rate.?limit|limit reached|hit your (usage )?limit|out of usage|\b429\b|"
                      r"resets? (at )?\d{1,2}(:\d{2})?\s?(am|pm)", re.I)


def is_claude_limit(message: str | None) -> bool:
    """True when Claude refused because your plan's usage limit is used up (not a LinkedIn or Brave problem)."""
    return bool(message and LIMIT_RE.search(message))


def seconds_until(hhmm: str, started: datetime, now: datetime | None = None) -> int | None:
    """Seconds from now to HH:MM tonight (counted from when the night window began), or None if it has passed."""
    now = now or datetime.now()
    hour, minute = map(int, hhmm.split(":"))
    target = started.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target < started:
        target += timedelta(days=1)  # a window that crosses midnight: 03:00 is the next morning
    if target <= now or window_start(target) != started:
        return None
    return int((target - now).total_seconds())


def _wait_for_limit(started: datetime | None, what: str) -> bool:
    """Your Claude limit is used up: sleep until NIGHT_LIMIT_RETRY_AT (03:00) if that is still ahead tonight."""
    wait = seconds_until(settings.night_limit_retry_at, started) if started else None
    if wait is None:
        return False
    save_summary(False, f"Claude limit reached while {what}; trying again at {settings.night_limit_retry_at}")
    time.sleep(wait)  # the job runs under caffeinate -i, so the Mac stays awake through the wait
    return True


def _window_ended(started: datetime | None, force: bool) -> bool:
    """Checked after every wait. A sleeping Mac pauses the wait (sleep time does not count), so a 20-minute
    retry can wake up at 8 AM: then stop, rather than read LinkedIn and use your Claude plan during your day."""
    if force or window_start() == started:
        return False
    save_summary(False, f"The night window {settings.night_window} ended before the next try "
                        "(the Mac was asleep: keep it plugged in with the lid open)")
    return True


def night(range_key: str = "auto", force: bool = False) -> dict:
    """The scheduled job: collect (retrying inside the window), draft follow-ups, refresh the CSV.
    Outside the window it does nothing, so a 1 AM job that macOS runs late at 9 AM (the Mac was asleep)
    does not spend your Claude plan during your day. --force skips these checks for a manual run."""
    started = window_start()
    if not force:
        if not started:
            return {"skipped": f"outside the night window {settings.night_window} (use --force to run anyway)"}
        last = last_collect()
        if last and last >= started:
            return {"skipped": f"already collected tonight at {last:%H:%M}"}
    attempts, waited_for_limit, todo = [], False, browser_sites()
    for attempt in range(1, settings.night_attempts + 1):
        if attempt > 1 and _window_ended(started, force):
            break
        result = collect(range_key, sites=todo, force=force)
        attempts.append(result)
        error = result.get("message") or ""
        if "already collecting" in error:
            break
        # a site that showed a check is never retried: trying again would only look more like a bot
        todo = result.get("retry", [] if not error or "stopped the run" in error else todo)
        if not todo:
            break
        if result.get("limit") or is_claude_limit(error):  # retrying every 20 minutes cannot help: wait for 03:00, once
            if waited_for_limit or force or not _wait_for_limit(started, "reading " + ", ".join(SITES[x]["label"] for x in todo if x in SITES)):
                break
            waited_for_limit = True
            continue
        retry_at = datetime.now() + timedelta(minutes=settings.night_retry_minutes)
        if attempt == settings.night_attempts or (not force and window_start(retry_at) != started):
            break  # no tries left, or the next one would fall outside tonight's window
        time.sleep(settings.night_retry_minutes * 60)
    drafts = (attempts[-1].get("drafts") or {}) if attempts else {}
    if any(is_claude_limit(f.get("error")) for f in drafts.get("failed", [])):  # posts saved, emails not written
        if (not waited_for_limit and not force and _wait_for_limit(started, "writing the emails")
                and not _window_ended(started, force)):
            attempts.append({"drafts_retry": pipeline.draft_all_new()})
    try:  # YC, Wellfound, Cutshort and Hacker News (boards.py): no browser needed, Claude only scores and writes
        boards_out = pipeline.collect_boards(force=force)
    except Exception as e:  # noqa: BLE001  a board problem must not fail the night job
        boards_out = {"error": str(e)[:300]}
    out = {"attempts": attempts, "boards": boards_out, "followups": pipeline.draft_followups(),
           "csv": str(pipeline.export_csv())}
    try:
        out["mongo"] = mongo_sync.sync()
    except Exception as e:  # noqa: BLE001  Atlas down or a wrong password must not fail the night job
        out["mongo"] = {"error": str(e)[:300]}
    return out


def auto_range() -> str:
    """24h if the last good collect was within ~30 hours, else a week (first run, or the Mac missed nights)."""
    last = last_collect()  # 26h, not more: a night skipped by the gap must not leave hours unread
    return "24h" if last and datetime.now() - last < timedelta(hours=26) else "week"


def search_urls(range_key: str, site: str = "linkedin") -> list[str]:
    return SITES[site]["urls"](range_key)


def since_text(site: str, now: datetime | None = None) -> str:
    """When the site was read a few hours ago, tell Claude to stop at the posts it already saw then: on a re-read
    during the day only the new posts get read, which saves most of the browsing tokens. An hour of margin."""
    read_at = last_reads().get(site)
    if not read_at:
        return ""
    hours = math.ceil(((now or datetime.now()) - read_at).total_seconds() / 3600) + 1
    if hours >= 24:
        return ""  # the 24h search covers about that anyway
    return (f" This site was last read {hours - 1} hour(s) ago, so older posts were already collected: in each search, "
            f"stop scrolling as soon as you reach a post older than {hours}h (LinkedIn shows ages like 45m, 3h, 1d), "
            f"and skip posts older than that.")


def build_prompt(range_key: str, max_posts: int, site: str = "linkedin") -> str:
    return (SITES[site]["prompt"].read_text()
            .replace("{{SINCE}}", since_text(site))
            .replace("{{TARGET_ROLES}}", settings.target_roles)
            .replace("{{MAX_POSTS}}", str(max_posts))
            .replace("{{SEARCHES}}", "\n".join(f"- {u}" for u in search_urls(range_key, site))))


def leads_from_text(text: str, label: str = "LinkedIn") -> list[dict]:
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
            raise RuntimeError(f"{label} stopped the run: {data['error']}")
        data = data.get("leads", [])
    return [d for d in data if isinstance(d, dict)]


def _read_site(site: str, range_key: str, max_posts: int) -> tuple[list[dict], str]:
    """One Claude run in your Brave for one site. Returns the posts it kept and the log file."""
    log = LOG_DIR / f"collect-{site}-{datetime.now():%Y%m%d-%H%M%S}.json"
    cmd = [settings.claude_bin, "-p", "--chrome", "--model", settings.claude_model,
           *(["--effort", settings.claude_effort] if settings.claude_effort else []),
           "--tools", "ToolSearch",
           "--allowedTools", "ToolSearch", "mcp__claude-in-chrome",
           "--permission-mode", "dontAsk",
           "--no-session-persistence", "--output-format", "json"]
    done = subprocess.run(cmd, input=build_prompt(range_key, max_posts, site), capture_output=True, text=True,
                          timeout=45 * 60, cwd=tempfile.gettempdir())
    log.write_text(done.stdout or done.stderr or "")
    try:
        out = json.loads(done.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude CLI failed (exit {done.returncode}): {(done.stderr or done.stdout)[:300]}")
    if out.get("is_error"):
        raise RuntimeError(f"Claude stopped: {str(out.get('result'))[:300]}")
    return leads_from_text(out.get("result") or "", SITES[site]["label"]), str(log)


def collect(range_key: str = "auto", max_posts: int | None = None, draft: bool = True,
            sites: list[str] | None = None, force: bool = False, gap_hours: float | None = None) -> dict:
    """Read each site in turn (LinkedIn, X, Reddit by default), add what they found, then write the emails.
    A site that fails does not stop the others; "retry" lists the ones worth trying again."""
    if range_key == "auto":
        range_key = auto_range()
    if range_key not in RANGES:
        raise ValueError(f"range must be one of {list(RANGES)}")
    if COLLECT_STATE["running"]:
        return {"message": "already collecting"}
    sites = [x for x in (sites or browser_sites()) if x in SITES]
    fresh = {} if force else fresh_sites(sites, gap_hours=gap_hours)
    say = lambda s, t: skip_text(s, t, gap_hours=gap_hours)  # noqa: E731
    if sites and len(fresh) == len(sites):  # everything was read recently: no Claude run at all
        return {"skipped": True, "message": "; ".join(say(s, t) for s, t in fresh.items()) + ".",
                "sites": {s: {"ok": True, "skipped": True, "text": say(s, t)} for s, t in fresh.items()},
                "retry": [], "found": 0, "added": 0}
    max_posts = max_posts or settings.collect_max_posts
    COLLECT_STATE.update(running=True, started=db.now(), site="", last=f"Claude is reading {', '.join(SITES[x]['label'] for x in sites)} ({range_key})...")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    result = {"range": range_key, "found": 0, "added": 0, "duplicates": 0, "rejected": [], "sites": {}, "retry": []}
    try:
        for site, read_at in fresh.items():
            result["sites"][site] = {"ok": True, "skipped": True, "text": say(site, read_at)}
        sites = [s for s in sites if s not in fresh]
        for i, site in enumerate(sites):
            label = SITES[site]["label"]
            COLLECT_STATE["site"] = label
            try:
                leads, log = _read_site(site, range_key, max_posts)
                _mark_read(site)
                report = pipeline.add_leads(leads, site)
                r = {"ok": True, "found": len(leads), "added": len(report["added"]), "duplicates": len(report["duplicates"]), "log": log}
                r["text"] = (f"{label}: {r['found']} posts with an email, {r['added']} new, {r['duplicates']} already known"
                             if leads else f"{label}: no posts with an HR email this time")
                result["found"] += r["found"]; result["added"] += r["added"]; result["duplicates"] += r["duplicates"]
                result["rejected"] += report["rejected"]
            except Exception as e:  # noqa: BLE001  one site down must not stop the others
                r = {"ok": False, "error": str(e)[:400], "text": f"{label}: failed: {str(e)[:200]}"}
                if "stopped the run" not in str(e):
                    result["retry"].append(site)
                if is_claude_limit(str(e)):  # the other sites would hit the same limit
                    result["limit"] = True
                    result["sites"][site] = r
                    for later in sites[i + 1:]:
                        result["sites"][later] = {"ok": False, "error": "not read: Claude limit",
                                                  "text": f"{SITES[later]['label']}: not read (Claude limit reached)"}
                        result["retry"].append(later)
                    break
            result["sites"][site] = r
        good = [x for x in result["sites"].values() if x["ok"] and not x.get("skipped")]
        if good:
            _last_file().write_text(db.now())
        else:
            result["message"] = "; ".join(x["error"] for x in result["sites"].values()) or "no site to read (BROWSER_SITES in .env)"
        if draft and result["added"]:
            result["drafts"] = pipeline.draft_all_new()
        d = result.get("drafts") or {}
        COLLECT_STATE["last"] = ("; ".join(x["text"] for x in result["sites"].values()) +
                                 (f". {d['drafted']} emails written" if d.get("drafted") else "") +
                                 (f", {d['auto_approved']} auto-approved" if d.get("auto_approved") else ""))
        save_summary(bool(good), COLLECT_STATE["last"] if good else f"Collect failed: {COLLECT_STATE['last']}",
                     {k: {"ok": v["ok"], "text": v["text"]} for k, v in result["sites"].items()})
        return result
    except Exception as e:  # noqa: BLE001  the page shows it; the night log keeps it
        COLLECT_STATE["last"] = f"Collect failed: {e}"
        save_summary(False, COLLECT_STATE["last"])
        return {"message": str(e)}
    finally:
        COLLECT_STATE.update(running=False, site="")
