"""The flows behind the UI buttons and the night job.

Plain functions, so the web API (app.py), the command line (cli.py) and the tests all run the same code:
  1. add_leads        posts in -> LLM reads them -> duplicates / no-email / scams dropped -> stored
  2. draft_all_new    LLM writes the first email for each good lead (auto-approved only if you turned that on)
  3. you review       edit, approve, skip, switch resume (UI)
  4. send_approved    Gmail SMTP, daily limit, a pause between emails, never the same HR twice
  5. draft_followups  after N days without a reply: a short follow-up in the same thread
"""

import contextlib
import csv
import io
import json
import random
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.utils import formataddr
from pathlib import Path

from . import db, llm, mailer
from .config import settings

WORKERS = 4  # LLM calls in parallel (like Promise.all with a concurrency limit)
TEXT_FIELDS = ("company", "role", "hr_name", "hr_email", "location", "experience", "post_url", "post_text", "posted",
               "apply_url")


def _clean(value):
    return (value.strip() or None) if isinstance(value, str) else value


# Query parameters that say WHICH post it is (Hacker News ?id=, job ids); every other one is tracking
URL_ID_PARAMS = {"id", "currentjobid", "jobid", "gh_jid"}


def clean_url(url: str | None) -> str | None:
    """Same post = same URL: drop ?tracking=..., #... and the trailing slash, keep ?id= and job ids."""
    if not url:
        return None
    base, _, query = url.strip().split("#")[0].partition("?")
    keep = "&".join(kv for kv in query.split("&") if kv.split("=")[0].lower() in URL_ID_PARAMS and "=" in kv)
    return (base.rstrip("/") + ("?" + keep if keep else "")) or None


def _brief(lead) -> dict:
    return {"company": lead["company"], "role": lead["role"], "hr_email": lead["hr_email"]}


# ---------- 1. leads in ----------

def add_leads(items: list[dict], source: str = "manual") -> dict:
    report = {"added": [], "duplicates": [], "rejected": [], "blocked": []}
    with db.connect() as con:
        resumes = db.list_resumes(con)
    resume_ids = {r["label"]: r["id"] for r in resumes}

    todo = []
    for raw in items:
        item = {f: _clean(raw.get(f)) for f in TEXT_FIELDS}
        item["post_url"] = clean_url(item["post_url"])
        with db.connect() as con:  # cheap check first, so known duplicates cost no LLM call
            blk = db.is_blocked(con, item["company"], item["hr_email"])
            dup = None if blk else db.find_duplicate(con, item["post_url"], item["hr_email"], item["company"], item["role"])
        if blk:
            report["blocked"].append({**_brief(item), "why": f"you blocked {blk['label']} ({blk['reason']})"})
        elif dup:
            report["duplicates"].append({**_brief(item), "same_as": f"#{dup['id']} {dup['company']} - {dup['role']}"})
        else:
            todo.append(item)

    def analyze(item):
        if not item["post_text"]:
            return item, None, None
        try:
            return item, llm.analyze_post(item["post_text"], resumes, item["posted"]), None
        except Exception as e:  # noqa: BLE001  one bad post must not stop the batch
            return item, None, str(e)

    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(analyze, todo))

    for item, analysis, error in results:
        lead = dict(item, source=source)
        if error:
            report["rejected"].append({**_brief(lead), "reason": f"LLM error: {error[:200]}"})
            continue
        if analysis:
            for f in ("company", "role", "hr_name", "location", "experience"):
                lead[f] = lead[f] or getattr(analysis, f)  # what the collector wrote wins, the LLM fills gaps
            lead["hr_email"] = llm.pick_email(lead["hr_email"] or analysis.hr_email, lead["post_text"])
            lead["fit_score"], lead["fit_reason"] = analysis.fit_score, analysis.fit_reason
            lead["red_flags"] = "; ".join(analysis.red_flags)
            lead["resume_id"] = resume_ids.get(analysis.resume)
            if analysis.looks_like_scam:
                lead["status"], lead["note"] = "skipped", "looks like a scam: " + (lead["red_flags"] or analysis.fit_reason)
        elif lead["hr_email"] and not llm.EMAIL_RE.fullmatch(lead["hr_email"]):
            lead["hr_email"] = None
        if lead["hr_name"] and not llm.name_fits_email(lead["hr_name"], lead["hr_email"]):
            lead["hr_name"] = None  # the email goes to someone else: greet with "Hi,"
        if not lead["hr_email"] and not lead.get("apply_url"):
            report["rejected"].append({**_brief(lead), "reason": "no HR email in the post text"})
            continue
        if not lead["hr_email"]:  # a job board post: you apply on the site
            lead["hr_email"] = ""
            if lead.get("status") != "skipped":
                lead["status"] = "apply"
        fit = lead.get("fit_score")
        if lead.get("status") != "skipped" and fit is not None and fit < settings.min_fit_score:
            lead["status"] = "skipped"  # not a match: Skipped with the reason (Restore brings it back)
            lead["note"] = f"fit {fit} is under {settings.min_fit_score}: {lead.get('fit_reason') or ''}".strip(": ")
        with db.connect() as con:  # check again: the LLM may have found the email, or the batch repeats a post
            dup = db.find_duplicate(con, lead["post_url"], lead["hr_email"], lead["company"], lead["role"])
            if dup:
                report["duplicates"].append({**_brief(lead), "same_as": f"#{dup['id']} {dup['company']} - {dup['role']}"})
                continue
            lead_id = db.insert_lead(con, lead)
        report["added"].append({**_brief(lead), "id": lead_id, "fit_score": lead.get("fit_score"),
                                "status": lead.get("status", "active")})
    return report


# ---------- 2. drafts ----------

def _auto_ok(lead) -> bool:
    n = settings.auto_approve_min_fit
    return bool(n) and (lead["fit_score"] or 0) >= n and not lead["red_flags"]


def draft_for_lead(lead_id: int) -> dict:
    """Write (or rewrite) a lead's first email. Not allowed once anything was sent to them."""
    with db.connect() as con:
        lead = db.get_lead(con, lead_id)
        if not lead:
            raise LookupError(f"no lead #{lead_id}")
        if any(e["status"] == "sent" for e in db.emails_for(con, lead_id)):
            raise ValueError("this HR was already emailed: nothing to redraft")
        resume = db.resume_for(con, lead["resume_id"])
    # A job board post with no email gets a "why I fit" note to paste on the site: never sent, never auto-approved.
    # The slow LLM call happens with no DB connection open.
    write = llm.draft_apply_note if lead["status"] == "apply" else llm.draft_first_email
    draft = write(dict(lead), resume)
    kind, status = ("note", "draft") if lead["status"] == "apply" else ("first", "approved" if _auto_ok(lead) else "draft")
    with db.connect() as con:
        con.execute("DELETE FROM emails WHERE lead_id = ? AND status != 'sent'", (lead_id,))
        email_id = db.add_email(con, lead_id, kind, draft.subject, draft.body, status)
    return {"lead_id": lead_id, "email_id": email_id, "status": status}


def draft_all_new() -> dict:
    with db.connect() as con:
        rows = con.execute("""SELECT id, fit_score FROM leads WHERE status IN ('active', 'apply')
                              AND NOT EXISTS (SELECT 1 FROM emails WHERE lead_id = leads.id)""").fetchall()
    todo = [r["id"] for r in rows if r["fit_score"] is None or r["fit_score"] >= settings.min_fit_score]

    def one(lead_id):
        try:
            return draft_for_lead(lead_id)
        except Exception as e:  # noqa: BLE001
            return {"lead_id": lead_id, "error": str(e)[:200]}

    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(one, todo))
    return {"drafted": sum("error" not in r for r in results),
            "auto_approved": sum(r.get("status") == "approved" for r in results),
            "below_min_fit": len(rows) - len(todo),
            "failed": [r for r in results if "error" in r]}


# ---------- 3. review actions ----------

def edit_email(email_id: int, subject: str, body: str) -> None:
    with db.connect() as con:
        e = db.get_email(con, email_id)
        if not e:
            raise LookupError(f"no email #{email_id}")
        if e["status"] == "sent":
            raise ValueError("already sent")
        status = "draft" if e["status"] == "failed" else e["status"]
        con.execute("UPDATE emails SET subject = ?, body = ?, status = ?, error = NULL WHERE id = ?",
                    (subject.strip(), body.strip(), status, email_id))


def set_email_status(email_id: int, approve: bool) -> None:
    with db.connect() as con:
        e = db.get_email(con, email_id)
        if not e:
            raise LookupError(f"no email #{email_id}")
        if e["status"] == "sent":
            raise ValueError("already sent")
        con.execute("UPDATE emails SET status = ?, error = NULL WHERE id = ?",
                    ("approved" if approve else "draft", email_id))


def approve_all_drafts() -> int:
    with db.connect() as con:
        return con.execute("""UPDATE emails SET status = 'approved', error = NULL WHERE status IN ('draft', 'failed')
                              AND lead_id IN (SELECT id FROM leads WHERE status = 'active')""").rowcount


def mark_applied(lead_id: int) -> None:
    """You applied on the job board's site: the note counts as sent, so History and the repeat-job rule see it."""
    with db.connect() as con:
        lead = db.get_lead(con, lead_id)
        if not lead or lead["status"] != "apply":
            raise ValueError("only an Apply on site job can be marked applied")
        note = con.execute("SELECT id FROM emails WHERE lead_id = ? AND kind = 'note' ORDER BY id DESC LIMIT 1",
                           (lead_id,)).fetchone()
        if note:
            con.execute("UPDATE emails SET status = 'sent', sent_at = ? WHERE id = ?", (db.now(), note["id"]))
        else:
            db.add_email(con, lead_id, "note", "Applied on the site", "(applied without a note)", "sent")
            con.execute("UPDATE emails SET sent_at = ? WHERE lead_id = ? AND kind = 'note'", (db.now(), lead_id))


def skip_lead(lead_id: int, note: str | None) -> None:
    with db.connect() as con:
        db.set_lead_status(con, lead_id, "skipped", note or "skipped by you")
        con.execute("UPDATE emails SET status = 'draft' WHERE lead_id = ? AND status = 'approved'", (lead_id,))


def restore_lead(lead_id: int) -> None:
    with db.connect() as con:
        # a job board lead with no email goes back to Apply on site, not to the email queue
        con.execute("""UPDATE leads SET status = CASE WHEN hr_email = '' THEN 'apply' ELSE 'active' END, note = NULL
                       WHERE id = ?""", (lead_id,))


def set_lead_resume(lead_id: int, resume_id: int | None) -> None:
    with db.connect() as con:
        con.execute("UPDATE leads SET resume_id = ? WHERE id = ?", (resume_id, lead_id))


# ---------- 4. send ----------

SEND_STATE = {"running": False, "done": 0, "total": 0, "last": ""}
_send_lock = threading.Lock()

APPROVED_SQL = """
    SELECT e.*, l.hr_email, l.resume_id, l.company, l.role FROM emails e JOIN leads l ON l.id = e.lead_id
    WHERE e.status = 'approved' AND l.status = 'active'
    ORDER BY e.kind DESC, l.fit_score DESC, l.id, e.id"""  # follow-ups first, then the best matches, older lead first


# Gmail refusing because its own daily sending limit is used up (SMTP 550 5.4.5)
GMAIL_QUOTA = re.compile(r"5\.4\.5|daily (user )?sending (quota|limit)|sending limit exceeded", re.I)


class AlreadyApplied(ValueError):
    """The same company + role was emailed recently (another recruiter, or the post came back)."""


def send_plan() -> dict:
    """How many would go out right now, and if none, why."""
    with db.connect() as con:
        approved = len(con.execute(APPROVED_SQL).fetchall())
        # DAILY_LIMIT=0: no cap of the app's own; Gmail's (about 500 a day) still applies
        room = max(0, settings.daily_limit - db.sent_today(con)) if settings.daily_limit else approved
        has_resume = bool(db.resume_for(con, None))
    count = approved if settings.dry_run else min(approved, room)
    why = ("a send is already running" if SEND_STATE["running"] else
           "add a resume first" if not has_resume else
           "nothing is approved" if not approved else
           f"daily limit of {settings.daily_limit} reached" if not count else
           "set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in .env" if not settings.dry_run and not settings.gmail_ready
           else "")
    return {"count": 0 if why else count, "approved": approved, "room_today": room, "message": why}


def send_approved() -> dict:
    if not _send_lock.acquire(blocking=False):
        return {"message": "a send is already running"}
    try:
        return _send_approved()
    finally:
        SEND_STATE["running"] = False
        _send_lock.release()


def _send_approved() -> dict:
    try:
        mark_my_sends()  # an approved job you have since emailed yourself must not get a second email
    except Exception:  # noqa: BLE001
        pass
    plan = send_plan()
    if plan["message"]:
        return {"message": plan["message"], "sent": [], "failed": [], "files": []}
    with db.connect() as con:
        batch = [dict(r) for r in con.execute(APPROVED_SQL).fetchall()][: plan["count"]]
    SEND_STATE.update(running=True, done=0, total=len(batch), last="")
    out = {"sent": [], "failed": [], "files": [], "dry_run": settings.dry_run}
    try:
        smtp_ctx = contextlib.nullcontext() if settings.dry_run else mailer.Smtp()
        with smtp_ctx as smtp:
            for i, e in enumerate(batch):
                who = f"{e['company']} <{e['hr_email']}>"
                try:
                    with db.connect() as con:
                        in_reply_to = None
                        if e["kind"] == "first":
                            prev = db.last_sent_to(con, e["hr_email"], e["lead_id"])
                            if prev:
                                raise ValueError(f"already emailed this address on {prev['sent_at'][:10]} ({prev['company']})")
                            job = db.recent_same_job(con, e["company"], e["role"], e["lead_id"], sent_only=True)
                            if job:
                                raise AlreadyApplied(f"already applied: {job['company']} - {job['role']} "
                                                     f"on {job['sent_at'][:10]} (lead #{job['id']})")
                        else:
                            first = con.execute("""SELECT message_id FROM emails WHERE lead_id = ? AND kind = 'first'
                                                   AND status = 'sent' ORDER BY id LIMIT 1""", (e["lead_id"],)).fetchone()
                            in_reply_to = first["message_id"] if first else None
                        resume = db.resume_for(con, e["resume_id"])
                    msg = mailer.build_message(e["hr_email"], e["subject"], e["body"], resume["path"], in_reply_to)
                    if settings.dry_run:  # write the exact email to a file; status stays "approved"
                        slug = re.sub(r"[^a-z0-9]+", "-", (e["company"] or "lead").lower()).strip("-")[:30]
                        out["files"].append(str(mailer.write_eml(msg, f"{e['id']}-{slug}")))
                    else:
                        # Claim it first: if another process (the 09:00 send job, or the page) took it, skip it.
                        # The daily limit is checked in the same statement, so two sends at once can't pass it together.
                        with db.connect() as con:
                            claimed = con.execute("""UPDATE emails SET status = 'sending', sent_at = ?
                                WHERE id = ? AND status = 'approved'
                                AND (SELECT COUNT(*) FROM emails WHERE status IN ('sent', 'sending') AND kind != 'note' AND sent_at LIKE ?) < ?""",
                                (db.now(), e["id"], datetime.now().date().isoformat() + "%", settings.daily_limit or 10**9)).rowcount
                            full = bool(settings.daily_limit) and not claimed and db.sent_today(con) >= settings.daily_limit
                        if full:
                            out["message"] = f"daily limit of {settings.daily_limit} reached: the rest go out tomorrow"
                            break
                        if not claimed:
                            continue
                        smtp.send(msg)
                        with db.connect() as con:
                            con.execute("""UPDATE emails SET status = 'sent', sent_at = ?, message_id = ?, attached = ?,
                                           error = NULL WHERE id = ?""", (db.now(), msg["Message-ID"], resume["label"], e["id"]))
                        out["sent"].append(who)
                    SEND_STATE["last"] = f"{'wrote' if settings.dry_run else 'sent'}: {who}"
                except AlreadyApplied as ex:  # not an error: move it to Skipped with the reason
                    skip_lead(e["lead_id"], str(ex))
                    out.setdefault("skipped", []).append({"to": who, "why": str(ex)})
                except Exception as ex:  # noqa: BLE001  mark it failed, keep going with the rest
                    if GMAIL_QUOTA.search(str(ex)):  # Gmail's own limit: stop, keep this one and the rest approved
                        with db.connect() as con:
                            con.execute("UPDATE emails SET status = 'approved', sent_at = NULL WHERE id = ?", (e["id"],))
                        out["message"] = "Gmail's own daily sending limit reached: the rest stay approved for the next send"
                        break
                    with db.connect() as con:
                        con.execute("UPDATE emails SET status = 'failed', error = ? WHERE id = ?", (str(ex)[:300], e["id"]))
                    out["failed"].append({"to": who, "error": str(ex)[:300]})
                SEND_STATE["done"] = i + 1
                if not settings.dry_run and i < len(batch) - 1:  # a human-ish pause between emails
                    time.sleep(settings.send_gap_seconds * random.uniform(1, 1.5))
    except Exception as ex:  # noqa: BLE001  e.g. the Gmail login failed: nothing was sent
        out["message"] = f"could not send: {ex}"
    return out


# ---------- 5. replies and follow-ups ----------

def mark_my_sends() -> list[str]:
    """Jobs you applied to yourself, by emailing the HR from Gmail: mark them sent with your email, so the app never
    sends its own draft (an approved one included) and their replies are tracked like the others."""
    if not settings.gmail_ready:
        return []
    with db.connect() as con:
        rows = con.execute("""
            SELECT l.id, l.company, l.hr_email, l.created_at FROM leads l
            WHERE l.status = 'active' AND l.hr_email IS NOT NULL AND l.hr_email != ''
              AND NOT EXISTS (SELECT 1 FROM emails e WHERE e.lead_id = l.id AND e.status IN ('sent', 'sending'))""").fetchall()
        known = {r[0] for r in con.execute("SELECT message_id FROM emails WHERE message_id IS NOT NULL")}
    if not rows:
        return []
    since = {}
    for r in rows:  # you may have written to them a few days before the app picked up the post
        start = (datetime.fromisoformat(r["created_at"]) - timedelta(days=7)).isoformat(timespec="seconds")
        since[r["hr_email"]] = min(since.get(r["hr_email"], start), start)
    found = mailer.find_my_sends(list(since.items()), known)
    marked = []
    with db.connect() as con:
        for r in rows:
            m = found.get(r["hr_email"])
            if not m:
                continue
            first = con.execute("SELECT id FROM emails WHERE lead_id = ? AND kind = 'first' ORDER BY id DESC LIMIT 1",
                                (r["id"],)).fetchone()
            if first:
                con.execute("""UPDATE emails SET status = 'sent', subject = ?, body = ?, message_id = ?, sent_at = ?,
                               attached = 'sent by you from Gmail', error = NULL WHERE id = ?""",
                            (m["subject"], m["body"], m["message_id"], m["sent_at"], first["id"]))
            else:
                con.execute("""INSERT INTO emails (lead_id, kind, subject, body, status, message_id, attached, created_at, sent_at)
                               VALUES (?, 'first', ?, ?, 'sent', ?, 'sent by you from Gmail', ?, ?)""",
                            (r["id"], m["subject"], m["body"], m["message_id"], db.now(), m["sent_at"]))
            con.execute("UPDATE leads SET note = ? WHERE id = ?", (f"you emailed them yourself from Gmail on {m['sent_at'][:10]}", r["id"]))
            marked.append(f"{r['company']} <{r['hr_email']}>")
    return marked


def check_replies() -> dict:
    """Looks in Gmail for answers from the HRs you emailed, saves each message for the Replies page, and drafts an
    answer to the ones a person wrote. An automatic acknowledgement is saved but is not a reply: the follow-up still goes."""
    if not settings.gmail_ready:
        return {"message": "Gmail is not set up: reply check skipped", "replied": [], "bounced": [], "auto": []}
    try:
        by_you = mark_my_sends()  # first, so replies to the jobs you emailed yourself are picked up in this same check
    except Exception:  # noqa: BLE001 (a Gmail hiccup here must not stop the reply check)
        by_you = []
    with db.connect() as con:
        rows = con.execute("""
            SELECT l.id, l.company, l.hr_email, l.status, MIN(e.sent_at) AS first_sent,
                   (SELECT message_id FROM emails WHERE lead_id = l.id AND kind = 'first' AND status = 'sent') AS mid
            FROM leads l JOIN emails e ON e.lead_id = l.id AND e.status = 'sent'
            WHERE l.status IN ('active', 'replied') GROUP BY l.id""").fetchall()
        known = {r[0] for r in con.execute("SELECT message_id FROM replies WHERE message_id IS NOT NULL")}
    out = {"replied": [], "bounced": [], "auto": [], "applied_by_you": by_you}
    to_draft = []
    if rows:
        found = mailer.fetch_replies([(r["hr_email"], r["first_sent"], r["mid"]) for r in rows], known)
        by_email = {r["hr_email"].lower(): r for r in rows}
        with db.connect() as con:
            for m in found:
                lead = by_email.get(m["hr_email"].lower())
                if not lead:
                    continue
                who = f"{lead['company']} <{lead['hr_email']}>"
                if m["kind"] == "bounce":
                    if lead["status"] == "active":
                        db.set_lead_status(con, lead["id"], "bounced", f"bounced: seen {db.now()[:10]}")
                        out["bounced"].append(who)
                    continue
                rid = db.add_reply(con, lead["id"], m)
                if not rid:
                    continue
                if m["auto"]:
                    out["auto"].append(who)
                    continue
                if lead["status"] == "active":
                    db.set_lead_status(con, lead["id"], "replied", f"replied: seen {db.now()[:10]}")
                out["replied"].append(who)
                to_draft.append(rid)
            # Marked replied before automatic acknowledgements were told apart: if that was all they sent, the
            # job is open again, so its one follow-up still goes.
            con.execute("""UPDATE leads SET status = 'active', note = 'only an automatic acknowledgement so far'
                           WHERE status = 'replied' AND EXISTS (SELECT 1 FROM replies r WHERE r.lead_id = leads.id)
                           AND NOT EXISTS (SELECT 1 FROM replies r WHERE r.lead_id = leads.id AND r.auto = 0)""")
    for rid in to_draft:  # after the database work: each is one Claude call
        draft_reply(rid)
    with db.connect() as con:  # replies found by an earlier check (or the night job): not new, but worth naming
        new = set(out["replied"])
        out["earlier"] = [w for w in (f"{r['company']} <{r['hr_email']}>" for r in con.execute(
            "SELECT company, hr_email FROM leads WHERE status = 'replied' ORDER BY id")) if w not in new]
    return out


def _reply_row(con, rid: int):
    r = con.execute("""SELECT r.*, l.company, l.role, l.hr_name, l.hr_email, l.post_text, l.post_url, l.location, l.fit_score
                       FROM replies r JOIN leads l ON l.id = r.lead_id WHERE r.id = ?""", (rid,)).fetchone()
    if not r:
        raise KeyError(f"no reply #{rid}")
    return r


def expected_ctc(post_text: str, research: dict | None) -> dict:
    """The expected CTC to state, and why: always a tight range (CTC_RANGE_WIDTH, 4 LPA), never "25-50", and its
    bottom never below CTC_FLOOR_LPA. A wide range reads as a guess, and HRs anchor on its bottom number.
    1. The post states its pay: from the middle of it up (20-40 LPA -> 30-34), within its top.
    2. Else what the company pays for the role (AmbitionBox / Glassdoor / Levels.fyi): from its middle up.
    3. Else your default range (CTC_DEFAULT_RANGE, e.g. 24-28)."""
    floor, width = settings.ctc_floor_lpa, settings.ctc_range_width
    post = salary_lpa(post_text or "")
    lo = hi = None
    if post and post["hi"] and post["hi"] >= max(floor, 1):
        p_lo = post["lo"] or post["hi"] * 0.6          # "up to 30 LPA": treat as roughly 18-30
        lo = max(floor, (p_lo + post["hi"]) / 2)
        hi = max(min(post["hi"], lo + width), lo + 2)
        why = f"from the middle of the job post's own range ({post['text']}) up"
    elif research and research.get("found") and research.get("high_lpa"):
        r_lo = research.get("low_lpa") or research["high_lpa"]
        mid = (r_lo + research["high_lpa"]) / 2
        lo = max(floor, mid)
        hi = lo + width
        why = (f"from the middle of what the company pays for this role ({r_lo:g}-{research['high_lpa']:g} LPA) up"
               + (f", raised to your {floor:g} LPA floor" if mid < floor else ""))
        if research["high_lpa"] < floor * 0.75:
            why += ". Their figures are far below your floor, so they may say it is above budget"
    else:
        m = re.match(r"\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)", settings.ctc_default_range or "")
        if m:
            lo, hi = max(floor, float(m.group(1))), max(float(m.group(2)), max(floor, float(m.group(1))) + 2)
            why = "no pay figures for this job: your default range (CTC_DEFAULT_RANGE)"
        elif floor:
            lo, hi = floor, floor + width
            why = "no pay figures for this job: your floor and up"
        else:
            return {"range": "open to discussion based on the role", "why": "no pay figures and no floor set", "floor": floor}
    return {"range": f"{round(lo)}-{round(hi)} LPA", "why": why, "floor": floor}


def draft_reply(rid: int, fresh_pay: bool = False) -> dict:
    """Claude writes the answer; on failure the reason is saved and the page offers Write a draft again.
    When they ask for your expected CTC, the company's pay for the role is looked up first (once, then kept)."""
    with db.connect() as con:
        r = dict(_reply_row(con, rid))
    ctc, pay = "", json.loads(r["pay"]) if r.get("pay") and not fresh_pay else None
    if llm.ASKS_CTC_RE.search(r.get("body") or ""):
        if pay is None:
            try:
                research = llm.research_pay(r["company"] or "", r["role"] or "", r.get("location") or "").model_dump()
            except Exception as ex:  # noqa: BLE001
                research = {"found": False, "note": f"the search failed: {str(ex)[:120]}"}
            pay = {"research": research, **expected_ctc(r.get("post_text") or "", research), "at": db.now()}
            with db.connect() as con:
                con.execute("UPDATE replies SET pay = ? WHERE id = ?", (json.dumps(pay), rid))
        ctc = pay["range"]
    else:
        ctc = expected_ctc(r.get("post_text") or "", None)["range"]
    try:
        body, error = llm.draft_reply(r, r, ctc=ctc), None
    except Exception as ex:  # noqa: BLE001
        body, error = r["draft"], f"could not write a draft: {str(ex)[:200]}"
    with db.connect() as con:
        con.execute("UPDATE replies SET draft = ?, error = ? WHERE id = ?", (body, error, rid))
    return {"draft": body, "error": error, "pay": pay}


def list_replies() -> list[dict]:
    with db.connect() as con:
        rows = con.execute("""SELECT r.*, l.company, l.role, l.hr_email, l.post_url, l.status AS lead_status FROM replies r
                              JOIN leads l ON l.id = r.lead_id
                              ORDER BY r.status = 'new' DESC, r.received_at DESC""").fetchall()
    return [{**dict(r), "pay": json.loads(r["pay"]) if r["pay"] else None} for r in rows]


REJECT_REASONS = {"spam": "spam or scam", "company": "company not good", "not_interested": "not interested", "other": "other"}


def update_reply(rid: int, draft: str | None = None, status: str | None = None,
                 reason: str | None = None, block: bool = False) -> dict:
    """status: new | done (no answer needed) | rejected (you won't answer: nothing is ever sent to them).
    block: also never email this company / sender again. Back to new removes the blocks this reply made."""
    out: dict = {"blocked": []}
    with db.connect() as con:
        r = _reply_row(con, rid)
        if draft is not None:
            con.execute("UPDATE replies SET draft = ? WHERE id = ? AND status != 'sent'", (draft, rid))
        if status in ("new", "done"):
            con.execute("UPDATE replies SET status = ?, reject_reason = NULL WHERE id = ? AND status != 'sent'", (status, rid))
            if status == "new":
                con.execute("DELETE FROM blocked WHERE reply_id = ?", (rid,))
        elif status == "rejected":
            why = REJECT_REASONS.get(reason or "", "other")
            con.execute("UPDATE replies SET status = 'rejected', reject_reason = ? WHERE id = ? AND status != 'sent'", (why, rid))
            con.execute("UPDATE leads SET note = ? WHERE id = ?", (f"not replying: {why}", r["lead_id"]))
            if block:
                out["blocked"] = db.block(con, r["company"], r["from_addr"] or r["hr_email"], why, rid)
    return out


def blocked_list() -> list[dict]:
    with db.connect() as con:
        return [dict(x) for x in con.execute("SELECT * FROM blocked ORDER BY id DESC")]


def unblock(bid: int) -> None:
    with db.connect() as con:
        con.execute("DELETE FROM blocked WHERE id = ?", (bid,))


def send_reply(rid: int, body: str) -> dict:
    """Sends your answer from Gmail in the same thread as their message. No resume: they have it."""
    body = (body or "").strip()
    if not body:
        raise ValueError("the answer is empty")
    if not settings.dry_run and not settings.gmail_ready:
        raise ValueError("Gmail is not connected: put the App Password in .env, then run job-outreach restart")
    with db.connect() as con:
        r = _reply_row(con, rid)
        if r["status"] == "sent":
            raise ValueError(f"already answered on {r['sent_at'][:10]}")
        con.execute("UPDATE replies SET draft = ? WHERE id = ?", (body, rid))
    subject = r["subject"] or f"Re: {r['role'] or 'my application'}"
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    to = formataddr((r["from_name"] or "", r["from_addr"]))
    refs = " ".join(x for x in (r["refs"], r["message_id"]) if x) or None
    msg = mailer.build_message(to, subject, body, None, r["message_id"], refs)
    if settings.dry_run:
        slug = re.sub(r"[^a-z0-9]+", "-", (r["company"] or "reply").lower()).strip("-")[:30]
        return {"dry_run": True, "file": str(mailer.write_eml(msg, f"reply-{rid}-{slug}"))}
    with db.connect() as con:  # claim it, so two clicks never send twice
        if not con.execute("UPDATE replies SET status = 'sending' WHERE id = ? AND status IN ('new', 'done')", (rid,)).rowcount:
            raise ValueError("this answer is already being sent")
    try:
        with mailer.Smtp() as smtp:
            smtp.send(msg)
    except Exception as ex:
        with db.connect() as con:
            con.execute("UPDATE replies SET status = 'new', error = ? WHERE id = ?", (f"not sent: {str(ex)[:250]}", rid))
        raise
    with db.connect() as con:
        con.execute("UPDATE replies SET status = 'sent', sent_at = ?, error = NULL WHERE id = ?", (db.now(), rid))
    return {"sent": to}


def draft_followups() -> dict:
    replies = check_replies()  # never follow up with someone who already answered
    with db.connect() as con:
        rows = con.execute("""
            SELECT l.*, e.sent_at AS first_sent, e.subject AS first_subject
            FROM leads l JOIN emails e ON e.lead_id = l.id AND e.kind = 'first' AND e.status = 'sent'
            WHERE l.status = 'active' AND e.sent_at <= ?
              AND NOT EXISTS (SELECT 1 FROM emails f WHERE f.lead_id = l.id AND f.kind = 'followup')""",
                           (db.days_ago(settings.followup_days),)).fetchall()
        for r in rows:
            subject = r["first_subject"] if r["first_subject"].lower().startswith("re:") else f"Re: {r['first_subject']}"
            db.add_email(con, r["id"], "followup", subject, llm.followup_body(dict(r), r["first_sent"]),
                         "approved" if _auto_ok(r) else "draft")
    return {"drafted": len(rows), "replies": replies}


# ---------- CSV: a report out, a list in ----------

CSV_COLUMNS = ["added", "company", "designation", "hr_name", "hr_email", "location", "experience", "posted",
               "fit_score", "red_flags", "resume", "status", "email_status", "first_sent_at", "note", "post_url"]

# Column names a CSV from anywhere might use -> our field (lowercase, compared after trimming)
CSV_ALIASES = {
    "company": ["company", "company name", "organisation", "organization", "employer"],
    "role": ["designation", "role", "title", "job title", "position", "job"],
    "hr_email": ["hr_email", "email", "hr email", "e-mail", "mail", "email id", "contact email"],
    "hr_name": ["hr_name", "hr name", "name", "recruiter", "contact", "contact name"],
    "location": ["location", "city"],
    "experience": ["experience", "exp", "years"],
    "post_url": ["post_url", "link", "url", "job link", "post link"],
    "post_text": ["post_text", "description", "job description", "jd", "post"],
    "posted": ["posted"],
}


def csv_text() -> str:
    """Every lead as CSV: what was collected, what happened to it."""
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(CSV_COLUMNS)
    for l in sorted(list_leads("all"), key=lambda l: l["id"]):
        out.writerow([l["created_at"][:16].replace("T", " "), l["company"], l["role"], l["hr_name"], l["hr_email"],
                      l["location"], l["experience"], l["posted"], l["fit_score"], "; ".join(l["red_flags"]),
                      l["resume_label"] or "default", l["view"], l["email_status"] or "",
                      (l["first_sent_at"] or "")[:16].replace("T", " "), l["note"], l["post_url"]])
    return buf.getvalue()


def export_csv(path=None):
    path = path or settings.db_path.parent / "leads.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(csv_text(), encoding="utf-8-sig")  # the BOM lets Excel show ₹ and Hindi text correctly
    return path


def leads_from_csv(path) -> list[dict]:
    """Rows of any CSV with at least an email column -> leads for add_leads()."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    leads = []
    for row in rows:
        norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        leads.append({field: next((norm[a] for a in names if norm.get(a)), None) for field, names in CSV_ALIASES.items()})
    return leads


# ---------- history: every email that went out ----------

def history() -> list[dict]:
    """One row per sent email (first emails and follow-ups), newest first, with what happened after."""
    from datetime import datetime, timedelta
    with db.connect() as con:
        rows = [dict(r) for r in con.execute("""
            SELECT e.id, e.kind, e.subject, e.body, e.sent_at, e.attached,
                   l.id AS lead_id, l.company, l.role, l.hr_name, l.hr_email, l.status AS lead_status, l.note,
                   l.post_url, l.location, l.source, l.apply_url,
                   (SELECT MAX(sent_at) FROM emails f WHERE f.lead_id = l.id AND f.kind = 'followup'
                    AND f.status = 'sent') AS followup_sent_at
            FROM emails e JOIN leads l ON l.id = e.lead_id
            WHERE e.status = 'sent'
            ORDER BY e.sent_at DESC, e.id DESC""")]
    for r in rows:
        if r["lead_status"] in ("replied", "bounced"):
            r["outcome"] = r["lead_status"]
        elif r["kind"] == "note":
            r["outcome"] = "applied_on_site"
        elif r["kind"] == "followup":
            r["outcome"] = "followed_up"
        elif r["followup_sent_at"]:
            r["outcome"] = "followed_up"
        else:
            r["outcome"] = "waiting"
            due = datetime.fromisoformat(r["sent_at"]) + timedelta(days=settings.followup_days)
            r["followup_due"] = due.date().isoformat()
    return rows


# ---------- what the page shows ----------

def view_of(lead: dict) -> str:
    if lead["status"] == "replied":
        return "replied"
    if lead["status"] == "apply":
        return "sent" if lead["email_status"] == "sent" else "apply"
    if lead["status"] in ("skipped", "bounced"):
        return "skipped"
    return {"approved": "approved", "sending": "approved", "sent": "sent"}.get(lead["email_status"], "review")


USD_INR = 85  # rough, only to place dollar salaries in the LPA bands
_SAL_LINE = re.compile(r"(?:Salary|Compensation):\s*([^\n]*)", re.I)
_RUPEE = re.compile(r"₹\s*(\d+(?:\.\d+)?)\s*(cr|l|k)?", re.I)
_DOLLAR = re.compile(r"\$\s*(\d+(?:\.\d+)?)\s*(k)?", re.I)
_LPA = re.compile(r"(\d+(?:\.\d+)?)\s*(?:-|–|to)\s*(\d+(?:\.\d+)?)\s*(?:lpa|lakhs?|l\b)|(?:up\s*to|upto|max|ctc)\s*:?\s*(\d+(?:\.\d+)?)\s*(?:lpa|lakhs?)", re.I)


def salary_lpa(text: str) -> dict | None:
    """The pay range a post states, in lakhs a year: {"lo", "hi", "text"}, or None when it gives none.
    Job boards: their "Salary:" / "Compensation:" line (₹5L – ₹8L, $150K - $180K). Posts: "12-18 LPA", "up to 25 LPA"."""
    text = text or ""
    m = _SAL_LINE.search(text)
    line = m.group(1) if m else ""
    vals = []
    for num, unit in _RUPEE.findall(line):
        v = float(num)
        vals.append(v * 100 if unit.lower() == "cr" else v / 100 if unit.lower() == "k" else v)
    if not vals:
        for num, k in _DOLLAR.findall(line):
            vals.append(float(num) * (1000 if k else 1) * USD_INR / 1e5)
    if vals:
        shown = re.split(r"[•|]", line)[0].replace("/ yr", "").strip()
        return {"lo": round(min(vals), 1), "hi": round(max(vals), 1), "text": shown}
    # A hiring post ("12-18 LPA", "up to 25 LPA"), or a "Salary: 20-40 LPA" line with no ₹ or $ figures
    p = _LPA.search(line) or _LPA.search(text)
    if p:
        lo, hi = (float(p.group(1)), float(p.group(2))) if p.group(1) else (0.0, float(p.group(3)))
        return {"lo": lo, "hi": hi, "text": p.group(0).strip()}
    return None


def list_leads(view: str = "review") -> list[dict]:
    with db.connect() as con:
        leads = db.leads_with_latest_email(con)
    leads = [dict(l, view=view_of(l), red_flags=[f for f in (l["red_flags"] or "").split("; ") if f])
             for l in leads if view == "all" or view_of(l) == view]
    if view == "review":
        leads.sort(key=lambda l: (-(l["fit_score"] or 0), -l["id"]))
    elif view == "sent":
        leads.sort(key=lambda l: l["email_sent_at"] or "", reverse=True)
    if leads:  # which of the skills a post asks for are in profile.md: worked out here, no Claude
        from .llm import profile_text
        mine = profile_text().lower()
        rxs = [(label, re.compile(pattern)) for label, pattern in TREND_SKILLS]
        for l in leads:
            text = f"{l['role'] or ''} {l['post_text'] or ''}".lower()
            asked = [(label, bool(rx.search(mine))) for label, rx in rxs if rx.search(text)]
            l["skills"] = {"have": [a for a, ok in asked if ok], "missing": [a for a, ok in asked if not ok]}
            l["salary"] = salary_lpa(l["post_text"])
    return leads


BOARDS_STATE = {"running": False}

# Every site the app collects from, for the page's Sources box: (key, name, link, how you apply, what it gives)
SOURCES_INFO = [
    ("linkedin", "LinkedIn hiring posts", "https://www.linkedin.com/search/results/content/?keywords=hiring%20node.js",
     "email", "Recruiters' posts with an HR email in the text: emailed from your Gmail. Read in your Brave at night."),
    ("x", "X (Twitter) hiring posts", "https://x.com/search?q=hiring%20node.js%20resume%20india&f=live",
     "email", "Recruiters' posts with an HR email: read in your Brave at night with your X login, read-only."),
    ("hn", "Hacker News: Who is hiring?", "https://news.ycombinator.com/submitted?id=whoishiring",
     "email", "A monthly thread of startup jobs; many posts give an email. Remote and India only."),
    ("wellfound", "Wellfound", "https://wellfound.com/role/l/backend-engineer/india",
     "apply", "Startup jobs in India and remote. No email: open the job, paste the note."),
    ("yc", "YC Work at a Startup", "https://www.ycombinator.com/jobs/role/software-engineer/india",
     "apply", "Y Combinator startups hiring in India or remote. No email: apply with your YC login."),
    ("cutshort", "Cutshort", "https://cutshort.io/jobs/backend-developer-jobs",
     "apply", "Indian tech jobs with skills, salary and the full description. No email: apply with your Cutshort login."),
]
# Looked at, not added: shown on the page so you know why
SOURCES_LATER = [
    ("Reddit", "The Claude browser extension is not allowed to open reddit.com (tried 24 Dec), and Reddit's own "
               "API needs an app you register; few hiring posts there give an email anyway."),
    ("Instahyre, Indeed", "They refuse automated readers (403), and the app does not get around that. "
                          "Open them from the Hiring sites tab."),
    ("Hirist", "Loads its job list from a private address inside its scripts; reading it would mean reverse-engineering "
               "the site. Open it from the Hiring sites tab."),
    ("Remotive, We Work Remotely, RemoteOK", "Remote jobs, but nearly all limited to the US or Europe."),
    ("Naukri", "Its robots.txt shuts out AI agents, and automating it breaks its terms and risks your account."),
]


def source_links() -> dict:
    """Per source, the exact pages the app reads, so a click shows what the app sees (LinkedIn and X: past 24 hours)."""
    from urllib.parse import unquote
    from . import boards, collector
    def query_of(url, key):
        return unquote(url.split(f"{key}=")[1].split("&")[0]).replace(" since:", " · since ")
    links = {"linkedin": [(query_of(u, "keywords"), u) for u in collector.search_urls("24h", "linkedin")],
             "x": [(query_of(u, "q").split(" · since")[0], u) for u in collector.search_urls("24h", "x")],
             "hn": [("This month's \"Who is hiring?\" thread (newest first)", "https://news.ycombinator.com/submitted?id=whoishiring")],
             "wellfound": [(f"{slug.replace('-', ' ').title()} · India", f"https://wellfound.com/role/l/{slug}/india")
                           for slug in boards.WELLFOUND_ROLES]
                          + [(f"{slug.replace('-', ' ').title()} · Remote", f"https://wellfound.com/role/r/{slug}")
                             for slug in boards.WELLFOUND_ROLES],
             "yc": [("Software engineer · India", "https://www.ycombinator.com/jobs/role/software-engineer/india"),
                    ("Software engineer · Remote", "https://www.ycombinator.com/jobs/role/software-engineer/remote")],
             "cutshort": [(slug.replace("-jobs", "").replace("-in-", " · ").replace("-", " ").replace("ncr gurgaon noida", "NCR, Gurgaon, Noida").capitalize(),
                           f"https://cutshort.io/jobs/{slug}") for slug in boards.CUTSHORT_ROLES]}
    return {k: [{"label": label, "url": url} for label, url in v] for k, v in links.items()}


def sources_overview() -> dict:
    """Per source: how many jobs it gave, how many were emailed, applied to on the site, or still to apply."""
    from . import collector  # collector imports this module: import it late
    with db.connect() as con:
        rows = {r["source"]: dict(r) for r in con.execute("""
            SELECT l.source,
                   COUNT(*) AS jobs,
                   SUM(EXISTS (SELECT 1 FROM emails e WHERE e.lead_id = l.id AND e.kind = 'first' AND e.status = 'sent')) AS emailed,
                   SUM(EXISTS (SELECT 1 FROM emails e WHERE e.lead_id = l.id AND e.kind = 'note' AND e.status = 'sent')) AS applied,
                   SUM(l.status = 'apply' AND NOT EXISTS (SELECT 1 FROM emails e WHERE e.lead_id = l.id
                       AND e.kind = 'note' AND e.status = 'sent')) AS to_apply
            FROM leads l GROUP BY l.source""")}
    boards_on = {b.strip() for b in settings.boards.split(",")}
    night_on = bool(schedule().get("night"))
    links = source_links()
    used = [{"key": k, "name": n, "url": (links.get(k) or [{"url": u}])[0]["url"], "links": links.get(k, []), "how": how, "about": about,
             "on": night_on and (k in collector.browser_sites() or k in boards_on),
             **{c: (rows.get(k) or {}).get(c) or 0 for c in ("jobs", "emailed", "applied", "to_apply")}}
            for k, n, u, how, about in SOURCES_INFO]
    return {"used": used, "later": [{"name": n, "why": w} for n, w in SOURCES_LATER]}


# The hiring platforms worth your time for backend / GenAI roles in India (Dec 2026), best first.
# "app": what this app does with it; the rest you apply to yourself, from the "Open jobs" link.
HIRING_SITES = [
    ("linkedin", "LinkedIn", "https://www.linkedin.com/jobs/search/?keywords=Backend%20Engineer&location=India&f_TPR=r86400",
     "Most recruiter posts with an HR email, and recruiters search profiles here.",
     "Claude reads hiring posts every night and emails the HRs"),
    ("naukri", "Naukri", "https://www.naukri.com/mnjuser/recommendedjobs",
     "India's largest portal: recruiters search it daily, and a recently updated profile ranks higher.", ""),
    ("instahyre", "Instahyre", "https://www.instahyre.com/candidate/opportunities/",
     "Matches you to tech jobs; click Interested on the ones you like. Strong for 2+ years in tech.", ""),
    ("wellfound", "Wellfound", "https://wellfound.com/jobs",
     "Startup jobs; founders often read applications themselves.",
     "Read every night: matching jobs land in Apply on site with a note"),
    ("yc", "YC Work at a Startup", "https://www.workatastartup.com/companies",
     "Y Combinator startups, many open to India or remote.",
     "Read every night: matching jobs land in Apply on site with a note"),
    ("cutshort", "Cutshort", "https://cutshort.io/jobs",
     "Tech and startup jobs matched to your skills.",
     "Read every night: matching jobs land in Apply on site with a note"),
    ("hirist", "Hirist", "https://www.hirist.com/",
     "IT-only job portal; good for backend roles at product companies.", ""),
    ("indeed", "Indeed", "https://in.indeed.com/jobs?q=backend+engineer&l=India&fromage=1",
     "Broad listings, including large companies; less tech-focused.", ""),
]


def _logins_file():
    return settings.db_path.parent / "site_logins.json"


def _logins() -> dict:
    try:
        return json.loads(_logins_file().read_text())
    except (OSError, ValueError):
        return {}


def hiring_sites() -> list[dict]:
    """The Hiring sites tab: each platform with whether you are logged in there (as last checked or set by you)."""
    logins = _logins()
    return [{"key": k, "name": n, "url": u, "why": why, "app": app, "rank": i + 1,
             "logged_in": (logins.get(k) or {}).get("logged_in"), "checked": (logins.get(k) or {}).get("checked"),
             "note": (logins.get(k) or {}).get("note", "")}
            for i, (k, n, u, why, app) in enumerate(HIRING_SITES)]


def set_site_login(key: str, logged_in: bool) -> None:
    if key not in {k for k, *_ in HIRING_SITES}:
        raise ValueError(f"unknown site {key}")
    logins = _logins()
    logins[key] = {"logged_in": logged_in, "checked": db.now()[:10], "note": "set by you"}
    _logins_file().parent.mkdir(parents=True, exist_ok=True)
    _logins_file().write_text(json.dumps(logins, indent=1))


def _boards_summary():
    from . import boards  # boards imports this module: import it late
    return boards.last_summary()


def collect_boards(force: bool = False) -> dict:
    """The page's "Job boards" button and the night job: read YC, Wellfound, Cutshort and Hacker News once."""
    from . import boards
    if BOARDS_STATE["running"]:
        return {"message": "already reading the job boards"}
    BOARDS_STATE.update(running=True, step="Starting...")
    try:
        return boards.collect(force=force)
    finally:
        BOARDS_STATE.update(running=False, step="")


def schedule() -> dict:
    """The times the night and send jobs are really installed at (scripts/schedule.sh), or None if not installed."""
    import plistlib
    out = {}
    for job in ("night", "send"):
        path = Path.home() / "Library" / "LaunchAgents" / f"local.job-outreach.{job}.plist"
        try:
            at = plistlib.loads(path.read_bytes())["StartCalendarInterval"]
            out[job] = f"{at['Hour']:02d}:{at['Minute']:02d}"
        except (OSError, KeyError, TypeError, ValueError, plistlib.InvalidFileException):
            out[job] = None
    out["limit_retry"] = settings.night_limit_retry_at
    return out


# Skills employers ask for, matched in the text of the job posts you collected (lowercased).
TREND_SKILLS = [
    ("Node.js", r"\bnode(?:\.?js)?\b"), ("TypeScript", r"\btypescript\b"), ("JavaScript", r"\bjavascript\b|\bes6\b"),
    ("Python", r"\bpython\b"), ("Java", r"\bjava\b"), ("Spring Boot", r"\bspring ?boot\b"), ("Go", r"\bgolang\b"),
    ("React", r"\breact(?:\.?js)?\b"), ("Next.js", r"\bnext\.?js\b"), ("NestJS", r"\bnest\.?js\b"), ("FastAPI", r"\bfastapi\b"),
    ("Django", r"\bdjango\b"), ("MongoDB", r"\bmongo(?:db)?\b"), ("PostgreSQL", r"\bpostgres(?:ql)?\b"), ("MySQL", r"\bmysql\b"),
    ("Redis", r"\bredis\b"), ("Kafka", r"\bkafka\b"), ("RabbitMQ", r"\brabbitmq\b"), ("AWS", r"\baws\b|amazon web services"),
    ("GCP", r"\bgcp\b|google cloud"), ("Azure", r"\bazure\b"), ("Docker", r"\bdocker\b"), ("Kubernetes", r"\bkubernetes\b|\bk8s\b"),
    ("Microservices", r"micro-?services?"), ("GraphQL", r"\bgraphql\b"), ("gRPC", r"\bgrpc\b"), ("CI/CD", r"\bci ?/ ?cd\b"),
    ("System design", r"system design"), ("LLMs", r"\bllms?\b|large language models?"), ("RAG", r"\brag\b|retrieval[- ]augmented"),
    ("LangChain", r"\blangchain\b"), ("LangGraph", r"\blanggraph\b"), ("AI agents", r"\bagentic\b|\b(?:ai|llm|autonomous) agents?\b"),
    ("GenAI", r"\bgen ?ai\b|generative ai"), ("Vector DBs", r"vector (?:db|database|store|search)|\bpinecone\b|\bqdrant\b|\bweaviate\b|\bpgvector\b"),
    ("MCP", r"\bmcp\b|model context protocol"), ("OpenAI", r"\bopenai\b"),
]


def trends(top: int = 14) -> dict:
    """The skills most asked for across the job posts you collected, and whether profile.md mentions each."""
    with db.connect() as con:
        texts = [r[0].lower() for r in con.execute("SELECT coalesce(role, '') || ' ' || coalesce(post_text, '') FROM leads") if r[0].strip()]
    from .llm import profile_text
    mine = profile_text().lower()
    skills = []
    for label, pattern in TREND_SKILLS:
        rx = re.compile(pattern)
        n = sum(1 for t in texts if rx.search(t))
        if n:
            skills.append({"skill": label, "share": round(100 * n / len(texts)), "have": bool(rx.search(mine))})
    skills.sort(key=lambda x: -x["share"])
    return {"posts": len(texts), "skills": skills[:top]}


# Tech firms worth knowing (places from general knowledge; each careers page was checked to open, except Meta's,
# which refuses scripts: metacareers.com is its well-known address).
FIRMS = [
    ("Google", "Big tech", "India: Bengaluru, Hyderabad, Gurugram, Pune, Mumbai", "https://www.google.com/about/careers/applications/"),
    ("Microsoft", "Big tech", "India: Hyderabad, Bengaluru, Noida", "https://careers.microsoft.com/"),
    ("Amazon", "Big tech", "India: Bengaluru, Hyderabad, Chennai, Pune", "https://www.amazon.jobs/"),
    ("Adobe", "Big tech", "India: Noida, Bengaluru", "https://careers.adobe.com/"),
    ("Salesforce", "Big tech", "India: Hyderabad, Bengaluru", "https://www.salesforce.com/company/careers/"),
    ("Atlassian", "Big tech", "India: Bengaluru", "https://www.atlassian.com/company/careers"),
    ("Nvidia", "Big tech", "India: Bengaluru, Pune, Hyderabad", "https://www.nvidia.com/en-us/about-nvidia/careers/"),
    ("Meta", "Big tech", "India: Bengaluru, Hyderabad, Gurugram, Mumbai", "https://www.metacareers.com/"),
    ("Apple", "Big tech", "India: Hyderabad, Bengaluru", "https://www.apple.com/careers/in/"),
    ("OpenAI", "AI labs", "San Francisco · India office in New Delhi", "https://openai.com/careers/"),
    ("Anthropic", "AI labs", "San Francisco, London · Bengaluru office announced", "https://www.anthropic.com/careers"),
    ("Google DeepMind", "AI labs", "London · a team in Bengaluru", "https://deepmind.google/careers/"),
    ("Mistral AI", "AI labs", "Paris, London", "https://mistral.ai/careers/"),
    ("Cohere", "AI labs", "Toronto, San Francisco, London", "https://cohere.com/careers"),
    ("Hugging Face", "AI labs", "Remote-first", "https://apply.workable.com/huggingface/"),
    ("Perplexity", "AI labs", "San Francisco", "https://www.perplexity.ai/hub/careers"),
    ("Scale AI", "AI labs", "San Francisco", "https://scale.com/careers"),
    ("Flipkart", "Indian product", "India: Bengaluru", "https://www.flipkartcareers.com/"),
    ("Razorpay", "Indian product", "India: Bengaluru", "https://razorpay.com/careers/"),
    ("Zomato", "Indian product", "India: Gurugram", "https://www.eternal.com/careers/"),
    ("Swiggy", "Indian product", "India: Bengaluru", "https://careers.swiggy.in/"),
    ("PhonePe", "Indian product", "India: Bengaluru", "https://www.phonepe.com/careers/"),
    ("Paytm", "Indian product", "India: Noida", "https://paytm.com/careers"),
    ("CRED", "Indian product", "India: Bengaluru", "https://careers.cred.club/"),
    ("Groww", "Indian product", "India: Bengaluru", "https://groww.in/careers"),
    ("Zoho", "Indian product", "India: Chennai", "https://www.zoho.com/careers/"),
    ("Freshworks", "Indian product", "India: Chennai, Bengaluru", "https://www.freshworks.com/company/careers/"),
    ("Postman", "Indian product", "India: Bengaluru", "https://www.postman.com/company/careers/"),
    ("Sarvam AI", "Indian AI", "India: Bengaluru", "https://www.sarvam.ai/careers"),
    ("Fractal", "Indian AI", "India: Mumbai, Bengaluru, Gurugram", "https://fractal.ai/careers"),
    ("Yellow.ai", "Indian AI", "India: Bengaluru", "https://yellow.ai/career/"),
    ("Uniphore", "Indian AI", "India: Chennai, Bengaluru", "https://www.uniphore.com/careers/"),
]


# My labels, from general knowledge: what kind of company each one is.
PT, TD, PR, B2B, B2C, INN = "Pure tech", "Tech-driven", "Product", "B2B", "B2C", "Innovators"
FIRM_TAGS = {
    "Google": [PT, PR, B2B, B2C, INN], "Microsoft": [PT, PR, B2B, B2C, INN], "Amazon": [TD, B2B, B2C, INN], "Adobe": [PT, PR, B2B],
    "Salesforce": [PT, PR, B2B], "Atlassian": [PT, PR, B2B], "Nvidia": [PT, PR, B2B, INN], "Meta": [PT, PR, B2C, INN],
    "Apple": [PT, PR, B2C, INN], "OpenAI": [PT, PR, B2B, B2C, INN], "Anthropic": [PT, PR, B2B, INN], "Google DeepMind": [PT, INN],
    "Mistral AI": [PT, PR, B2B, INN], "Cohere": [PT, PR, B2B], "Hugging Face": [PT, PR, B2B, INN], "Perplexity": [PT, PR, B2C],
    "Scale AI": [PT, B2B], "Flipkart": [TD, B2C], "Razorpay": [PT, PR, B2B], "Zomato": [TD, B2C], "Swiggy": [TD, B2C],
    "PhonePe": [TD, PR, B2C], "Paytm": [TD, B2C], "CRED": [TD, PR, B2C], "Groww": [TD, PR, B2C], "Zoho": [PT, PR, B2B],
    "Freshworks": [PT, PR, B2B], "Postman": [PT, PR, B2B], "Sarvam AI": [PT, PR, B2B, INN], "Fractal": [PT, B2B],
    "Yellow.ai": [PT, PR, B2B], "Uniphore": [PT, PR, B2B],
}

SECTORS = {
    "Internet & cloud": ["Google", "Microsoft", "Amazon"], "Enterprise SaaS": ["Adobe", "Salesforce", "Zoho", "Freshworks"],
    "Developer tools": ["Atlassian", "Postman"], "Semiconductors": ["Nvidia"], "Social & consumer apps": ["Meta"],
    "Consumer hardware": ["Apple"], "AI models": ["OpenAI", "Anthropic", "Google DeepMind", "Mistral AI", "Cohere", "Sarvam AI"],
    "AI tools & platforms": ["Hugging Face", "Scale AI", "Perplexity"], "Conversational AI": ["Yellow.ai", "Uniphore"],
    "AI services": ["Fractal"], "E-commerce": ["Flipkart"], "Food & delivery": ["Zomato", "Swiggy"],
    "Fintech": ["Razorpay", "PhonePe", "Paytm", "CRED", "Groww"],
}
SECTOR_OF = {name: sector for sector, names in SECTORS.items() for name in names}


def explore() -> dict:
    """The firms above with how many of their jobs are in your feed, who posts most, and every trending skill."""
    with db.connect() as con:
        names = [(r[0] or "").strip() for r in con.execute("SELECT company FROM leads")]
    lower = [n.lower() for n in names]
    firms = [{"name": n, "kind": k, "cities": c, "url": u, "tags": FIRM_TAGS.get(n, []), "sector": SECTOR_OF.get(n, "Other"), "in_feed": sum(1 for x in lower if x.startswith(n.lower()))}
             for n, k, c, u in FIRMS]
    top = Counter(n for n in names if n and n.lower() not in ("unknown", "confidential"))
    return {"firms": firms, "top_companies": [{"name": n, "jobs": c} for n, c in top.most_common(8)], "trends": trends(top=40)}


def state() -> dict:
    with db.connect() as con:
        leads = db.leads_with_latest_email(con)
        sent_today = db.sent_today(con)
        resumes = db.list_resumes(con)
        replies_waiting = con.execute("SELECT COUNT(*) FROM replies WHERE status = 'new'").fetchone()[0]
    model = f"claude {settings.claude_model}" if settings.llm_backend == "claude" else f"inception {settings.model}"
    from .collector import COLLECT_STATE, last_collect_summary
    return {"dry_run": settings.dry_run, "gmail_ready": settings.gmail_ready, "model": model, "score_model": settings.score_model,
            "collect_min_gap_hours": settings.collect_min_gap_hours, "collect": COLLECT_STATE,
            "daily_limit": settings.daily_limit, "sent_today": sent_today, "min_fit_score": settings.min_fit_score,
            "auto_approve_min_fit": settings.auto_approve_min_fit, "followup_days": settings.followup_days,
            "counts": {**Counter(view_of(l) for l in leads), "history": sum(1 for l in leads if l["first_sent_at"]),
                       "replies": replies_waiting},
            "send": SEND_STATE, "plan": send_plan(), "last_collect": last_collect_summary(), "schedule": schedule(),
            "last_boards": _boards_summary(), "boards_running": BOARDS_STATE["running"], "boards_step": BOARDS_STATE.get("step", ""), "sources": sources_overview(),
            "same_hr_cooldown_days": settings.same_hr_cooldown_days,
            "same_job_cooldown_days": settings.same_job_cooldown_days,
            "resumes": [dict(r, missing=not Path(r["path"]).is_file()) for r in resumes]}
