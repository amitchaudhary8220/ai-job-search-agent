"""Job boards beyond LinkedIn: YC's public job pages, Wellfound role pages, and Hacker News's monthly
"Ask HN: Who is hiring?" thread. Only India or remote-from-India jobs that look like your roles.

Read-only and polite: a handful of public pages a night, an honest User-Agent, a pause between requests.
Nothing here signs in, clicks Apply or messages anyone.

Each board gives raw posts for pipeline.add_leads(), which scores them against profile.md like a LinkedIn post:
  - a post with an email (common on Hacker News) goes the usual way: email written, sent at 09:00;
  - a post without one (YC, Wellfound, Cutshort) becomes an "Apply on site" lead: its link plus a ready note to paste.
"""

import html
import json
import re
import time
import urllib.request
from datetime import datetime, timezone

from . import db, pipeline
from .config import settings

UA = "job-outreach/0.1 (personal job search tool)"
SUMMARY_FILE = "last_boards.json"

# What counts as one of your roles (checked on the title before anything costs a Claude call)
ROLE_RE = re.compile(r"back[\s-]?end|full[\s-]?stack|software (engineer|developer)|\bsde\b|founding engineer|"
                     r"product engineer|platform engineer|\bapi\b|forward deployed|ai engineer|applied ai|\bllm|genai|"
                     r"generative ai|node|typescript|python (developer|engineer)|member of technical staff|\bmts\b|"
                     r"java (developer|engineer)|spring ?boot|golang|\bgo (developer|engineer)|\.net (developer|engineer)|"
                     r"machine learning engineer|\bml engineer|ai/ml", re.I)
NOT_YOURS_RE = re.compile(r"\b(intern|internship|staff|principal|director|head of|vp|manager|sales|marketing|designer|"
                          r"hardware|embedded|mechanical|electrical|firmware|ios|android|qa|support|recruiter|"
                          r"data analyst|content)\b", re.I)
INDIA_RE = re.compile(r"india|bengaluru|bangalore|noida|gurugram|gurgaon|delhi|\bncr\b|hyderabad|pune|mumbai|chennai|"
                      r"kolkata|ahmedabad|jaipur|chandigarh|kochi|indore", re.I)
IN_CODE_RE = re.compile(r"(?<![A-Za-z])IN(?![A-Za-z])")  # "Bengaluru, KA, IN" (case-sensitive: not the word "in")
OPEN_REMOTE_RE = re.compile(r"^remote(\s*\((worldwide|global|anywhere|apac|asia|india|in)\))?$", re.I)


def role_ok(title: str, strict: bool = True) -> bool:
    """strict: a single job title. Off for a Hacker News post, which often lists several roles at once."""
    return bool(ROLE_RE.search(title or "")) and not (strict and NOT_YOURS_RE.search(title or ""))


def location_ok(location: str) -> bool:
    """In India, or remote without a limit to another country ("Remote (US)" is out, plain "Remote" is in)."""
    location = location or ""
    if INDIA_RE.search(location) or IN_CODE_RE.search(location):
        return True
    parts = [p.strip() for p in re.split(r"[/;|,]", location) if p.strip()]
    return any(OPEN_REMOTE_RE.match(p) for p in parts)


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def _pause():
    time.sleep(settings.boards_pause_seconds)


def _days(text: str | None) -> float:
    """YC's "3 hours", "9 days", "about 1 month" -> days."""
    m = re.search(r"(\d+)\s*(minute|hour|day|week|month|year)", text or "")
    if not m:
        return 30.0 if "month" in (text or "") else 0.0
    n, unit = int(m.group(1)), m.group(2)
    return n * {"minute": 1 / 1440, "hour": 1 / 24, "day": 1, "week": 7, "month": 30, "year": 365}[unit]


def _plain(markup: str) -> str:
    text = re.sub(r"<p>|<br\s*/?>", "\n", markup or "", flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ---------- YC: www.ycombinator.com/jobs (public pages; applying needs your YC login, done by you) ----------

def _inertia(page: str) -> dict:
    return json.loads(html.unescape(re.search(r'data-page="([^"]+)"', page).group(1)))["props"]


def yc() -> list[dict]:
    posts, seen = [], set()
    for where in ("india", "remote"):
        for j in _inertia(_get(f"https://www.ycombinator.com/jobs/role/software-engineer/{where}"))["jobPostings"]:
            if j["id"] in seen or j.get("role") != "eng" or not role_ok(j["title"]) or not location_ok(j["location"]):
                continue
            if _days(j.get("createdAt")) > settings.boards_max_age_days:
                continue
            seen.add(j["id"])
            url = "https://www.ycombinator.com" + j["url"]
            visa = "" if INDIA_RE.search(j["location"]) or IN_CODE_RE.search(j["location"]) else f" | Visa: {j.get('visa')}"
            manager = (j.get("hiringManager") or {}).get("name") if isinstance(j.get("hiringManager"), dict) else None
            posts.append({
                "company": j["companyName"], "role": j["title"].strip(), "location": j["location"],
                "experience": j.get("minExperience"), "posted": j.get("createdAt"), "hr_name": manager,
                "post_url": url, "apply_url": url, "_detail": url,
                "post_text": (f"YC startup job (Work at a Startup): {j['title'].strip()}\n"
                              f"Company: {j['companyName']} (YC {j.get('companyBatchName')}) - {j.get('companyOneLiner') or ''}\n"
                              f"Location: {j['location']}\nExperience: {j.get('minExperience')} | {j.get('type')} | "
                              f"Salary: {j.get('salaryRange') or 'not given'}{visa}\n"
                              f"Skills: {', '.join(j.get('skills') or []) or 'not listed'}\nPosted: {j.get('createdAt')} ago\n"),
            })
        _pause()
    return posts


def yc_detail(post: dict) -> None:
    """The job's own page has the full description: fetched only for new posts that passed the filters."""
    job = _inertia(_get(post["_detail"])).get("job") or {}
    if job.get("description"):
        post["post_text"] += "\n" + _plain(job["description"])[:4000]


# ---------- Wellfound: public role pages (no description there; applying needs your login, done by you) ----------

WELLFOUND_ROLES = ("backend-engineer", "full-stack-engineer", "software-engineer", "python-developer", "node-js-developer")


def _wellfound_urls(slug: str):
    """India list, page 1 to BOARDS_PAGES (page 1 alone held only a third of the matching jobs on 24 Dec), then the
    remote list's first page (mostly US-only, which the location filter drops)."""
    for page in range(1, settings.boards_pages + 1):
        yield f"https://wellfound.com/role/l/{slug}/india" + (f"?page={page}" if page > 1 else "")
    yield f"https://wellfound.com/role/r/{slug}"


def wellfound() -> list[dict]:
    posts, seen = [], set()
    for slug in WELLFOUND_ROLES:
        last_page = None
        for url in _wellfound_urls(slug):
            if last_page == "empty" and "/role/l/" in url:
                continue  # the list ran out: skip its later pages
            page = _get(url)
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
            if not m:
                last_page = "empty"
                _pause()
                continue
            state = json.loads(m.group(1))["props"]["pageProps"].get("apolloState", {}).get("data", {})
            last_page = "empty" if not any(v.get("__typename") == "StartupResult" for v in state.values()) else "ok"
            for company in (v for v in state.values() if v.get("__typename") == "StartupResult"):
                for ref in company.get("highlightedJobListings") or []:
                    j = state.get(ref.get("__ref"), {})
                    if not j or j.get("id") in seen or not role_ok(j.get("title", "")):
                        continue
                    places = ", ".join(j.get("locationNames") or [])
                    accepted = ", ".join(j.get("acceptedRemoteLocationNames") or [])
                    remote = f"Remote ({accepted})" if j.get("remote") and accepted else "Remote" if j.get("remote") else ""
                    location = " / ".join(x for x in (places, remote) if x)
                    if not location_ok(location.replace(", ", " / ")):
                        continue
                    started = j.get("liveStartAt")
                    age = (time.time() - started) / 86400 if started else 0
                    if age > settings.boards_max_age_days:
                        continue
                    seen.add(j["id"])
                    job_url = f"https://wellfound.com/jobs/{j['id']}-{j.get('slug') or 'job'}"
                    years = "-".join(str(x) for x in (j.get("yearsExperienceMin"), j.get("yearsExperienceMax")) if x is not None)
                    posted = datetime.fromtimestamp(started, timezone.utc).strftime("%d %b") if started else None
                    posts.append({
                        "company": company.get("name"), "role": j.get("title"), "location": location,
                        "experience": f"{years} years" if years else None, "posted": posted,
                        "post_url": job_url, "apply_url": job_url,
                        "post_text": (f"Wellfound startup job: {j.get('title')} ({j.get('jobType') or 'full-time'})\n"
                                      f"Company: {company.get('name')} - {company.get('highConcept') or ''} "
                                      f"({(company.get('companySize') or '').replace('SIZE_', '').replace('_', '-')} people)\n"
                                      f"Location: {location}\nCompensation: {j.get('compensation') or 'not given'}\n"
                                      f"Experience: {years or 'not given'} years\nPosted: {posted or 'recently'}\n"
                                      "(Wellfound's search page has no description: judge from the title and company.)\n"),
                    })
            _pause()
    return posts


# ---------- Cutshort: Indian tech jobs; each role page carries 50 jobs with skills and the description ----------

# Real list pages only: guessed ones ("generative-ai-jobs") quietly show the home page instead
CUTSHORT_ROLES = ("backend-developer-jobs", "backend-developer-jobs-in-delhi-ncr-gurgaon-noida",
                  "fullstack-developer-jobs", "python-jobs", "nodejs-jobs")


def _cutshort_jobs(page: str) -> list[dict]:
    """The jobs inside the page's Next.js data, wherever that page keeps them (role pages differ)."""
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        return []
    stack = [json.loads(m.group(1))]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            jobs = o.get("jobs")
            if isinstance(jobs, list) and jobs and isinstance(jobs[0], dict) and "headline" in jobs[0]:
                return jobs
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)
    return []


def cutshort() -> list[dict]:
    posts, seen = [], set()
    for slug in CUTSHORT_ROLES:
        for j in _cutshort_jobs(_get(f"https://cutshort.io/jobs/{slug}")):
            url, title = j.get("publicUrl"), j.get("headline") or ""
            if not url or url in seen or not role_ok(title):
                continue
            remote = j.get("remoteType") == "remote_only"
            location = "Remote (India)" if remote else (j.get("locationsText") or "")
            if not location_ok(location):
                continue
            exp = j.get("expRange") or {}
            low, high = exp.get("minVanity", exp.get("min")), exp.get("maxVanity", exp.get("max"))
            if low is not None and low > 5:  # you have 3+ years: a 6+ year job only spends tokens
                continue
            seen.add(url)
            company = (j.get("companyDetails") or {}).get("name") or "Unknown"
            years = "-".join(f"{x:g}" for x in (low, high) if x is not None)
            skills = ", ".join(j.get("allSkills") or [])
            posts.append({
                "company": company, "role": title, "location": location,
                "experience": f"{years} years" if years else None, "posted": None,
                "post_url": url, "apply_url": url,
                "post_text": (f"Cutshort job: {title}\nCompany: {company}\nLocation: {location}\n"
                              f"Experience: {years or 'not given'} years\nSalary: {j.get('salaryRangeText') or 'not given'}\n"
                              f"Skills: {skills or 'not given'}\n\n{_plain(j.get('sanitizedComment') or '')[:3000]}"),
            })
        _pause()
    return posts


# ---------- Hacker News: the monthly "Ask HN: Who is hiring?" thread (official Algolia API) ----------

EMAIL_OBFUSCATED_RE = re.compile(r"([\w.+-]+)\s*(?:@|\[at\]|\(at\)|\{at\}|\s at\s)\s*([\w-]+(?:\.[\w-]+)*)"
                                 r"\s*(?:\.|\[dot\]|\(dot\)|\{dot\}|\s dot\s)\s*([a-z]{2,})\b", re.I)
URL_RE = re.compile(r"https?://[^\s<>\"')]+")


def _unhide_emails(text: str) -> str:
    """"jobs [at] acme [dot] com" -> "jobs@acme.com" (only when both the at and the dot are there)."""
    return EMAIL_OBFUSCATED_RE.sub(lambda m: f"{m.group(1)}@{m.group(2)}.{m.group(3)}", text)


def hn() -> list[dict]:
    hits = json.loads(_get("https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=10"))["hits"]
    story = next((h for h in hits if h.get("title", "").lower().startswith("ask hn: who is hiring")), None)
    if not story:
        return []
    _pause()
    thread = json.loads(_get(f"https://hn.algolia.com/api/v1/items/{story['objectID']}"))
    posts, cutoff = [], time.time() - settings.boards_max_age_days * 86400
    for c in thread.get("children") or []:
        if not c.get("text") or (c.get("created_at_i") or 0) < cutoff:
            continue
        text = _unhide_emails(_plain(c["text"]))
        header = text.splitlines()[0] if text else ""
        if not role_ok(text[:800], strict=False) or not location_ok(header.replace(" | ", " / ").replace(",", " /")):
            continue
        # the link's href, not its text: HN shortens long link text to "https://site/pa..."
        hrefs = [html.unescape(h) for h in re.findall(r'href="([^"]+)"', c["text"]) if not h.startswith("mailto:")]
        link = next(iter(hrefs or URL_RE.findall(text)), None)
        posts.append({
            "company": header.split("|")[0].strip()[:80] or None, "post_url": f"https://news.ycombinator.com/item?id={c['id']}",
            "apply_url": link, "posted": datetime.fromtimestamp(c["created_at_i"], timezone.utc).strftime("%d %b"),
            "post_text": f"Hacker News, {story['title']}:\n\n{text[:5000]}",
        })
    return posts


# ---------- one run over every board ----------

SOURCES = {"yc": yc, "wellfound": wellfound, "cutshort": cutshort, "hn": hn}
DETAILS = {"yc": yc_detail}


LABELS = {"yc": "YC", "wellfound": "Wellfound", "cutshort": "Cutshort", "hn": "Hacker News"}


def _step(text: str) -> None:
    pipeline.BOARDS_STATE["step"] = text  # shown on the page while the run goes


def _names() -> list[str]:
    return [b.strip() for b in settings.boards.split(",") if b.strip() in SOURCES]


def _fresh(force: bool = False) -> dict:
    """The boards read within COLLECT_MIN_GAP_HOURS, with the text saying so (same rule as the LinkedIn read)."""
    from . import collector  # here, not at the top: collector imports pipeline, which imports this module lazily
    if force:
        return {}
    return {n: collector.skip_text(n, t, label=LABELS.get(n, n)) for n, t in collector.fresh_sites(_names()).items()}


def skip_message(force: bool = False) -> str | None:
    """Every board was read recently: the message to show instead of reading them again, else None."""
    names, fresh = _names(), _fresh(force)
    return "; ".join(fresh[n] for n in names) if names and len(fresh) == len(names) else None


def collect(force: bool = False) -> dict:
    """Read each board in BOARDS (.env), keep new matching posts (at most BOARDS_MAX_NEW per board), score them,
    and write the emails / notes. Returns, per board, what it gave and what became of each new job.
    A board read within COLLECT_MIN_GAP_HOURS is skipped unless force: its backlog would only spend tokens sooner."""
    from . import collector
    message = skip_message(force)
    if message:
        return {"skipped": True, "message": message}
    out, added_ids, fresh = {}, {}, _fresh(force)
    for name in _names():
        if name in fresh:
            out[name] = {"read_recently": fresh[name]}
            continue
        _step(f"Reading {LABELS[name]}...")
        try:
            found = SOURCES[name]()
            with db.connect() as con:
                unseen = [p for p in found if not con.execute("SELECT 1 FROM leads WHERE post_url = ?", (p["post_url"],)).fetchone()]
            new = unseen[: settings.boards_max_new]
            for p in new:
                if p.pop("_detail", None) and name in DETAILS:
                    try:
                        DETAILS[name](p)
                    except Exception:  # noqa: BLE001  the listing alone is still worth scoring
                        pass
                    _pause()
            if new:
                _step(f"Claude is scoring {len(new)} new {LABELS[name]} job(s)...")
            report = pipeline.add_leads(new, source=name)
            added_ids[name] = [a["id"] for a in report["added"]]
            out[name] = {"found": len(found), "seen": len(found) - len(unseen), "new": len(new),
                         "later": len(unseen) - len(new), "added": len(report["added"]),
                         "duplicates": len(report["duplicates"]), "rejected": len(report["rejected"])}
            collector._mark_read(name)  # only a read that worked starts the gap
        except Exception as e:  # noqa: BLE001  one board down must not stop the others
            out[name] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    if any(added_ids.values()):
        _step("Claude is writing the emails and notes...")
    out["drafts"] = pipeline.draft_all_new()
    _outcomes(out, added_ids)
    save_summary(out)
    return out


def _outcomes(out: dict, added_ids: dict) -> None:
    """What became of each new job: an email (to review or approved for 09:00), a note to apply on the site, or Skipped."""
    with db.connect() as con:
        for name, ids in added_ids.items():
            r = out[name]
            r.update(to_apply=0, to_review=0, approved=0, skipped=0)
            for lead_id in ids:
                row = con.execute("""SELECT l.status, (SELECT e.status FROM emails e WHERE e.lead_id = l.id
                                         ORDER BY e.id DESC LIMIT 1) AS email FROM leads l WHERE l.id = ?""", (lead_id,)).fetchone()
                if not row:
                    continue
                key = {"apply": "to_apply", "skipped": "skipped"}.get(row["status"]) or \
                    ("approved" if row["email"] == "approved" else "to_review")
                r[key] += 1


def _site_text(name: str, r: dict) -> str:
    label = LABELS.get(name, name)
    if "read_recently" in r:
        return r["read_recently"]
    if "error" in r:
        return f"{label}: could not read the site ({r['error']})"
    if not r["found"]:
        return f"{label}: no jobs for your roles in India or remote right now"
    if not r["added"]:
        if r["seen"] == r["found"]:
            return f"{label}: nothing new ({r['found']} matching, all seen before)"
        why = [f"{n} {w}" for n, w in ((r["seen"], "seen before"), (r["duplicates"], "the same job as one you have"),
                                       (r["rejected"], "with no email or apply link")) if n]
        return f"{label}: nothing new ({r['found']} matching: {', '.join(why)})"
    parts = [f"{r[k]} {w}" for k, w in (("approved", "emails approved for 09:00"), ("to_review", "emails to review"),
                                         ("to_apply", "to apply on the site"), ("skipped", "weak matches skipped")) if r.get(k)]
    more = f"; {r['later']} more next run" if r.get("later") else ""
    return f"{label}: {r['added']} new of {r['found']} matching ({', '.join(parts) or 'added'}){more}"


def save_summary(out: dict) -> None:
    sites = {name: {**r, "text": _site_text(name, r)} for name, r in out.items() if name != "drafts"}
    path = settings.db_path.parent / SUMMARY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"at": db.now(), "sites": sites,
                                "text": "; ".join(x["text"] for x in sites.values()) or "no boards set (BOARDS in .env)"}))


def last_summary() -> dict | None:
    try:
        return json.loads((settings.db_path.parent / SUMMARY_FILE).read_text())
    except (OSError, ValueError):
        return None
