"""Pipeline tests with a fake LLM and a local fake SMTP server: nothing leaves this Mac.

Run:  uv run pytest -q
"""

import json
import smtplib
import socket
from email import message_from_bytes, policy

import pytest
from aiosmtpd.controller import Controller
from fastapi.testclient import TestClient

from outreach import collector, db, llm, mailer, pipeline
from outreach.config import settings

POST = """Author: Priya Sharma - Talent Acquisition at Acme Labs

We're hiring a Backend Engineer (Node.js, GenAI) in Noida, 3-5 years.
Send your resume to priya.hr@acmelabs.example with subject "Backend Engineer"."""

POST_2 = """Author: Rahul Verma - Engineering Manager at Beta Corp

Hiring: Python Backend Developer, Bengaluru, 2-6 yrs. Mail CVs to jobs@betacorp.example"""


def fake_analyze(text, resumes, posted=None):
    acme = "Acme" in text
    return llm.PostAnalysis(company="Acme Labs" if acme else "Beta Corp",
                            role="Backend Engineer" if acme else "Python Backend Developer",
                            hr_name="Priya Sharma" if acme else "Rahul Verma",
                            hr_email="made.up@nowhere.example",  # a hallucination: code must replace it
                            fit_score=9 if acme else 7, fit_reason="good match",
                            red_flags=[] if acme else ["personal email domain"],
                            resume="GenAI" if acme else None)


def fake_draft(lead, resume):
    return llm.EmailDraft(subject=f"{lead['role']} | Test Person",
                          body=f"Hi {(lead['hr_name'] or 'there').split()[0]},\n\nShort email.\n\nBest regards,\nTest")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    resume = tmp_path / "main.pdf"
    resume.write_bytes(b"%PDF-1.4 main resume")
    values = dict(db_path=tmp_path / "t.db", outbox_dir=tmp_path / "outbox", resume_path=resume,
                  resume_label="Main", resume_use_for="any role", dry_run=True, daily_limit=15,
                  send_gap_seconds=0, followup_days=5, same_hr_cooldown_days=30, min_fit_score=6,
                  auto_approve_min_fit=0, gmail_address="me@example.com", gmail_app_password="x",
                  sender_name="Test Person", sender_phone="+91 00000 00000", sender_linkedin="",
                  mongodb_uri="",  # never reach the real Atlas from a test
                  boards="",       # ...or the real job boards (YC, Wellfound, Hacker News)
                  collect_min_gap_hours=0)  # tests collect back to back: the token-saving gap is tested on its own
    for key, value in values.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(llm, "analyze_post", fake_analyze)
    monkeypatch.setattr(llm, "draft_first_email", lambda lead, resume: _with_sig(fake_draft(lead, resume)))
    monkeypatch.setattr(llm, "draft_apply_note", lambda lead, resume: llm.EmailDraft(
        subject=f"Why I fit: {lead['role']}", body="I'm an SDE 2...\n\n- Scale: 50M+ submissions a year.\n\nBased in Noida."))
    monkeypatch.setattr(mailer, "fetch_replies", lambda checks, known=frozenset(): [])
    monkeypatch.setattr(mailer, "find_my_sends", lambda checks, known=frozenset(): {})  # never the real Gmail
    monkeypatch.setattr(llm, "draft_reply", lambda lead, reply, ctc="": f"Hi {reply['from_name'].split()[0]},\n\nThank you.\n\n{llm.signature()}")
    db.init()


def _with_sig(draft):
    draft.body = f"{llm.strip_signoff(draft.body)}\n\n{llm.signature()}"
    return draft


class Inbox:
    def __init__(self):
        self.messages = []

    async def handle_DATA(self, server, session, envelope):
        self.messages.append(message_from_bytes(envelope.content, policy=policy.default))
        return "250 OK"


@pytest.fixture
def smtp(monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    inbox = Inbox()
    ctl = Controller(inbox, hostname="127.0.0.1", port=port)
    ctl.start()
    monkeypatch.setattr(settings, "smtp_host", "127.0.0.1")
    monkeypatch.setattr(settings, "smtp_port", port)
    monkeypatch.setattr(settings, "smtp_ssl", False)
    monkeypatch.setattr(settings, "dry_run", False)
    yield inbox
    ctl.stop()


def approve_all_and_send():
    pipeline.draft_all_new()
    pipeline.approve_all_drafts()
    return pipeline.send_approved()


# ---------- reading posts ----------

def test_email_must_come_from_the_post():
    assert llm.pick_email("PRIYA.HR@acmelabs.example", POST) == "priya.hr@acmelabs.example"
    assert llm.pick_email("made.up@nowhere.example", POST) == "priya.hr@acmelabs.example"  # only one in the post
    assert llm.pick_email("x@y.example", "two: a@b.example and c@d.example") is None        # ambiguous: no guess
    assert llm.pick_email(None, "no email here, DM me") is None


def test_greeting_name_only_when_the_email_reaches_them():
    assert llm.name_fits_email("Priya Sharma", "priya.hr@acmelabs.example")
    assert llm.name_fits_email("Rahul Verma", "jobs@betacorp.example")          # shared inbox: the author posted it
    assert llm.name_fits_email("Neha Kapoor", "careers.neha@orbitly.example")
    assert not llm.name_fits_email("Pranav Jambare", "upasana@nimbuspost.com")  # someone else's inbox
    pipeline.add_leads([{"post_text": POST.replace("priya.hr@", "upasana@"), "hr_name": "Priya Sharma"}])
    assert pipeline.list_leads("all")[0]["hr_name"] is None


def test_add_leads_dedupes_and_rejects():
    first = pipeline.add_leads([{"post_text": POST, "post_url": "https://www.linkedin.com/feed/update/urn:li:activity:1/?x=1"}])
    assert len(first["added"]) == 1 and first["added"][0]["hr_email"] == "priya.hr@acmelabs.example"
    again = pipeline.add_leads([{"post_text": POST, "post_url": "https://www.linkedin.com/feed/update/urn:li:activity:1"}])
    assert len(again["duplicates"]) == 1  # same post (tracking params and slash ignored)
    same_hr = pipeline.add_leads([{"post_text": POST + "\nAlso hiring SDE 2.", "post_url": "https://x/2"}])
    assert len(same_hr["duplicates"]) == 1  # same HR inside the cooldown
    no_email = pipeline.add_leads([{"post_text": "We are hiring! DM me or comment interested."}])
    assert no_email["rejected"][0]["reason"] == "no HR email in the post text"


def test_a_skipped_job_never_comes_back():
    first = pipeline.add_leads([{"post_text": POST}])["added"][0]   # no post link, like most LinkedIn reads
    pipeline.skip_lead(first["id"], None)
    again = pipeline.add_leads([{"post_text": POST}])
    assert not again["added"] and len(again["duplicates"]) == 1     # the same job, even though it was skipped
    other_job = POST.replace("Backend Engineer (Node.js, GenAI)", "Data Engineer")
    monkey = pipeline.add_leads([{"post_text": other_job, "role": "Data Engineer"}])
    assert len(monkey["added"]) == 1                                # a different job from that HR is still fine


def test_resume_picked_per_post_and_attached(tmp_path):
    genai = tmp_path / "genai.pdf"
    genai.write_bytes(b"%PDF-1.4 genai resume")
    with db.connect() as con:
        db.add_resume(con, "GenAI", "AI / LLM roles", str(genai))
    pipeline.add_leads([{"post_text": POST}, {"post_text": POST_2}])
    leads = {l["company"]: l for l in pipeline.list_leads("all")}
    assert leads["Acme Labs"]["resume_label"] == "GenAI"
    assert leads["Beta Corp"]["resume_id"] is None  # LLM picked nothing: the default (Main) is used
    result = approve_all_and_send()  # dry run
    files = {p: open(p, "rb").read() for p in result["files"]}
    acme = next(b for p, b in files.items() if "acme" in p)
    beta = next(b for p, b in files.items() if "beta" in p)
    attachment = lambda raw: next(message_from_bytes(raw, policy=policy.default).iter_attachments())
    assert attachment(acme).get_content() == b"%PDF-1.4 genai resume"
    assert attachment(beta).get_content() == b"%PDF-1.4 main resume"
    assert attachment(acme).get_filename() == "Test_Person_Resume.pdf"


# ---------- drafts ----------

def test_signature_added_once():
    pipeline.add_leads([{"post_text": POST}])
    pipeline.draft_all_new()
    body = pipeline.list_leads("review")[0]["body"]
    assert body.count("Best regards,") == 1 and body.endswith("Best regards,\nTest Person\n\n+91 00000 00000")


def test_subject_and_template_match_your_own_emails():
    assert llm.subject_for({"role": "SDE II  - Backend", "company": "Skeps"}) == \
        "Application: SDE II - Backend | Test Person, 3+ yrs Backend & GenAI"
    assert llm.subject_for({"role": "Full Stack Developer (React.js, Redux, Node.js, MongoDB)"}).startswith(
        "Application: Full Stack Developer | ")
    template = llm.email_template()
    assert template.startswith("Hi <first name>,") and "<!--" not in template
    assert "<ADD-ONS>" in template and "OAuth" not in template
    addons = llm.email_addons()
    assert "<!--" not in addons and "GenAI" in addons and "OAuth" not in addons


def test_auto_approve_only_strong_clean_matches(monkeypatch):
    monkeypatch.setattr(settings, "auto_approve_min_fit", 7)
    pipeline.add_leads([{"post_text": POST}, {"post_text": POST_2}])
    result = pipeline.draft_all_new()
    assert result["drafted"] == 2 and result["auto_approved"] == 1  # Beta has a red flag: you decide
    assert [l["company"] for l in pipeline.list_leads("approved")] == ["Acme Labs"]


# ---------- sending ----------

def test_dry_run_sends_nothing():
    pipeline.add_leads([{"post_text": POST}])
    result = approve_all_and_send()
    assert len(result["files"]) == 1 and not result["sent"]
    assert pipeline.list_leads("approved")[0]["email_status"] == "approved"  # still waiting for a real send
    assert pipeline.history() == []  # a test .eml file is not a sent email


def test_live_send_then_followup_in_same_thread(smtp):
    pipeline.add_leads([{"post_text": POST}])
    result = approve_all_and_send()
    assert result["sent"] == ["Acme Labs <priya.hr@acmelabs.example>"]
    first = smtp.messages[0]
    assert first["To"] == "priya.hr@acmelabs.example"
    assert next(first.iter_attachments()).get_filename() == "Test_Person_Resume.pdf"

    assert pipeline.draft_followups()["drafted"] == 0  # too early
    with db.connect() as con:
        con.execute("UPDATE emails SET sent_at = ? WHERE kind = 'first'", (db.days_ago(6),))
    assert pipeline.draft_followups()["drafted"] == 1
    pipeline.approve_all_drafts()
    pipeline.send_approved()
    followup = smtp.messages[1]
    assert "hands-on GenAI work" in followup.get_body(('plain',)).get_content()  # every message carries the AI side
    assert followup["Subject"].startswith("Re: ")
    assert followup["In-Reply-To"] == first["Message-ID"]
    assert pipeline.draft_followups()["drafted"] == 0  # only one follow-up, ever


def test_daily_limit_and_claimed_emails(smtp, monkeypatch):
    monkeypatch.setattr(settings, "daily_limit", 1)
    pipeline.add_leads([{"post_text": POST}, {"post_text": POST_2}])
    assert len(approve_all_and_send()["sent"]) == 1
    assert pipeline.send_approved()["message"] == "daily limit of 1 reached"
    assert len(smtp.messages) == 1

    monkeypatch.setattr(settings, "daily_limit", 5)
    with db.connect() as con:  # pretend another process (the 09:00 send job) already claimed it
        con.execute("UPDATE emails SET status = 'sending', sent_at = ? WHERE status = 'approved'", (db.now(),))
    pipeline.send_approved()
    assert len(smtp.messages) == 1  # nobody gets the same email twice


def test_replied_lead_gets_no_followup(smtp, monkeypatch):
    pipeline.add_leads([{"post_text": POST}])
    approve_all_and_send()
    with db.connect() as con:
        con.execute("UPDATE emails SET sent_at = ? WHERE kind = 'first'", (db.days_ago(6),))
    monkeypatch.setattr(mailer, "fetch_replies", lambda checks, known=frozenset(): [
        m for m in [reply_msg("<r1@acmelabs.example>", "Thanks, have sent to TA")] if m["message_id"] not in known])
    assert pipeline.draft_followups()["drafted"] == 0
    assert [l["company"] for l in pipeline.list_leads("replied")] == ["Acme Labs"]
    again = pipeline.check_replies()  # a second check finds nothing new, but still names the earlier reply
    assert again["replied"] == [] and again["earlier"] == ["Acme Labs <priya.hr@acmelabs.example>"]


def reply_msg(mid, body, auto=False, frm="priya.hr@acmelabs.example", name="Priya Sharma"):
    return {"kind": "reply", "hr_email": "priya.hr@acmelabs.example", "from_name": name, "from_addr": frm,
            "subject": "Re: Backend Engineer | Test Person", "body": body, "message_id": mid,
            "references": "<ours@example.com>", "received_at": db.now(), "auto": auto}


def test_reply_is_drafted_and_answered_in_the_same_thread(smtp, monkeypatch):
    pipeline.add_leads([{"post_text": POST}])
    approve_all_and_send()
    monkeypatch.setattr(mailer, "fetch_replies", lambda checks, known=frozenset(): [
        m for m in [reply_msg("<r1@acmelabs.example>", "Thanks, have sent to TA")] if m["message_id"] not in known])
    assert pipeline.check_replies()["replied"] == ["Acme Labs <priya.hr@acmelabs.example>"]
    assert pipeline.check_replies()["replied"] == []          # saved once: a second check finds nothing new
    [r] = pipeline.list_replies()
    assert (r["status"], r["auto"], r["company"]) == ("new", 0, "Acme Labs")
    assert r["draft"].startswith("Hi Priya,") and "Best regards" in r["draft"]
    assert pipeline.state()["counts"]["replies"] == 1

    with pytest.raises(ValueError):
        pipeline.send_reply(r["id"], "   ")                   # an empty answer never goes out
    before = len(smtp.messages)
    assert pipeline.send_reply(r["id"], "Hi Priya,\n\nThank you for passing it on.\n\nBest regards,\nTest Person")["sent"]
    msg = smtp.messages[before]
    assert msg["To"] == "Priya Sharma <priya.hr@acmelabs.example>"
    assert msg["Subject"] == "Re: Backend Engineer | Test Person"           # not "Re: Re:"
    assert msg["In-Reply-To"] == "<r1@acmelabs.example>"
    assert msg["References"] == "<ours@example.com> <r1@acmelabs.example>"  # Gmail keeps it in the same thread
    assert not list(msg.iter_attachments())                                # no resume again
    [r] = pipeline.list_replies()
    assert r["status"] == "sent" and r["draft"].startswith("Hi Priya,\n\nThank you for passing it on.")
    with pytest.raises(ValueError):
        pipeline.send_reply(r["id"], "again")                 # never twice
    assert pipeline.state()["counts"]["replies"] == 0


def test_automatic_acknowledgement_is_not_a_reply(smtp, monkeypatch):
    from email.message import EmailMessage
    ack = EmailMessage()
    ack.set_content("Dear Amit,\n\nThank you for sharing your resume. We've received it and added you to\nour talent pool.")
    assert mailer.is_automatic(ack, "jobs@aptelor.com", mailer.text_of(ack))
    person = EmailMessage()
    person.set_content("Thanks.. have sent to TA\n\nOn Thu, 24 Dec 2026 at 10:00, Test <me@example.com>\nwrote:\n> Hi")
    assert mailer.text_of(person) == "Thanks.. have sent to TA"
    assert not mailer.is_automatic(person, "vaibhav@happiestminds.example", mailer.text_of(person))

    pipeline.add_leads([{"post_text": POST}])
    approve_all_and_send()
    with db.connect() as con:  # marked replied by an older check that could not tell an auto-reply apart
        con.execute("UPDATE leads SET status = 'replied' WHERE company = 'Acme Labs'")
    monkeypatch.setattr(mailer, "fetch_replies", lambda checks, known=frozenset(): [
        m for m in [reply_msg("<a1@acmelabs.example>", "We've received your resume.", auto=True)] if m["message_id"] not in known])
    out = pipeline.check_replies()
    assert out["replied"] == [] and out["auto"] == ["Acme Labs <priya.hr@acmelabs.example>"]
    [r] = pipeline.list_replies()
    assert (r["status"], r["auto"], r["draft"]) == ("done", 1, "")  # no answer needed, no Claude call
    assert [l["company"] for l in pipeline.list_leads("sent")] == ["Acme Labs"]  # open again: its follow-up still goes
    pipeline.update_reply(r["id"], status="new")             # Answer anyway
    assert pipeline.list_replies()[0]["status"] == "new"


def test_history_lists_every_sent_email(smtp):
    pipeline.add_leads([{"post_text": POST}, {"post_text": POST_2}])
    approve_all_and_send()
    rows = pipeline.history()
    assert {(r["company"], r["role"], r["hr_email"]) for r in rows} == {
        ("Acme Labs", "Backend Engineer", "priya.hr@acmelabs.example"),
        ("Beta Corp", "Python Backend Developer", "jobs@betacorp.example")}
    assert all(r["outcome"] == "waiting" and r["followup_due"] and r["attached"] == "Main" for r in rows)

    with db.connect() as con:  # Acme: no answer for 6 days, so it gets a follow-up; Beta replied
        con.execute("""UPDATE emails SET sent_at = ? WHERE kind = 'first' AND lead_id =
                       (SELECT id FROM leads WHERE company = 'Acme Labs')""", (db.days_ago(6),))
        con.execute("UPDATE leads SET status = 'replied' WHERE company = 'Beta Corp'")
    pipeline.draft_followups()
    pipeline.approve_all_drafts()
    pipeline.send_approved()
    rows = pipeline.history()
    assert [(r["company"], r["kind"], r["outcome"]) for r in rows] == [  # newest first
        ("Acme Labs", "followup", "followed_up"), ("Beta Corp", "first", "replied"), ("Acme Labs", "first", "followed_up")]


# ---------- collector + API ----------

def test_searches_keep_cities_and_or_groups():
    urls = collector.search_urls("24h")
    assert 3 <= len(urls) <= 6  # each line is one more page read on the real account
    assert all("datePosted=%22past-24h%22" in u and "sortBy=%22date_posted%22" in u for u in urls)
    assert "keywords=hiring%20node.js%20%28resume%20OR%20cv%29%20india" in urls[0]
    from urllib.parse import unquote
    for u in urls:  # tested by hand: no place word = US agencies; three OR groups = no results
        q = unquote(u.split("keywords=")[1].split("&")[0])
        assert "india" in q and q.count("(") <= 2
    prompt = collector.build_prompt("24h", 25)
    assert "25 posts" in prompt and "{{" not in prompt and "visa status" in prompt


def test_x_and_reddit_searches():
    x = collector.search_urls("24h", "x")
    assert 2 <= len(x) <= 5 and all(u.startswith("https://x.com/search?q=") and u.endswith("&f=live") for u in x)
    assert "since%3A" in x[0] and "-filter%3Areplies" in x[0]
    reddit = collector.search_urls("24h", "reddit")
    assert reddit[0].startswith("https://www.reddit.com/r/developersIndia/search/?q=hiring%20backend&restrict_sr=1&sort=new&t=week")
    assert reddit[-1].startswith("https://www.reddit.com/search/?q=")
    for site, word in (("x", "Never click Like, Reply, Repost"), ("reddit", "Never upvote, downvote, comment")):
        prompt = collector.build_prompt("24h", 25, site)
        assert word in prompt and "{{" not in prompt and "visa status" in prompt and "hr_email" in prompt


def test_collect_reads_each_site_and_one_failure_does_not_stop_the_others(monkeypatch):
    monkeypatch.setattr(settings, "browser_sites", "linkedin,x,reddit")
    answers = {"linkedin": [{"post_text": POST, "post_url": "https://www.linkedin.com/feed/update/urn:li:activity:1/"}],
               "x": RuntimeError("X stopped the run: login page"), "reddit": []}

    def fake_read(site, range_key, max_posts):
        if isinstance(answers[site], Exception):
            raise answers[site]
        return answers[site], "log"
    monkeypatch.setattr(collector, "_read_site", fake_read)
    out = collector.collect("24h")
    assert out["added"] == 1 and "message" not in out and out["retry"] == []      # X showed a check: not retried
    assert out["sites"]["x"]["text"] == "X: failed: X stopped the run: login page"
    assert out["sites"]["reddit"]["text"] == "Reddit: no posts with an HR email this time"
    summary = collector.last_collect_summary()
    assert summary["ok"] and summary["sites"]["linkedin"]["ok"] and not summary["sites"]["x"]["ok"]
    with db.connect() as con:
        assert con.execute("SELECT source FROM leads").fetchone()["source"] == "linkedin"

    answers["linkedin"] = RuntimeError("Claude stopped: You've hit your limit \u00b7 resets 3am")
    out = collector.collect("24h")
    assert out["limit"] and out["retry"] == ["linkedin", "x", "reddit"] and "hit your limit" in out["message"]
    assert out["sites"]["reddit"]["text"] == "Reddit: not read (Claude limit reached)"   # not tried: same limit


def test_collector_reads_claudes_answer():
    assert collector.leads_from_text('Here you go:\n```json\n[{"hr_email": "a@b.example"}]\n```') == [{"hr_email": "a@b.example"}]
    assert collector.leads_from_text("[]") == []
    with pytest.raises(RuntimeError, match="captcha"):
        collector.leads_from_text('{"error": "captcha page"}')


def test_api_paste_and_list():
    from outreach.app import app
    with TestClient(app, base_url="http://job-outreach.localhost", client=("127.0.0.1", 50000)) as http:
        assert http.post("/api/leads/paste", json={"text": POST}).json()["added"][0]["company"] == "Acme Labs"
        lead = http.get("/api/leads?view=review").json()[0]
        assert "Node.js" in lead["skills"]["have"] + lead["skills"]["missing"]  # the post asks for Node.js
        assert http.post(f"/api/leads/{lead['id']}/draft").status_code == 200
        state = http.get("/api/state").json()
        assert state["counts"]["review"] == 1 and state["dry_run"] is True
        for path in ("/", "/review", "/replies", "/history", "/find", "/sites", "/settings"):  # each page has its own address
            assert http.get(path).status_code == 200 and "<title>" in http.get(path).text
        assert http.get("/nope").status_code == 404
        ex = http.get("/api/explore").json()
        assert http.get("/explore").status_code == 200 and len(ex["firms"]) > 10 and all(f["tags"] and f["sector"] != "Other" for f in ex["firms"]) and ex["top_companies"][0] == {"name": "Acme Labs", "jobs": 1}
        trend = http.get("/api/trends").json()  # Acme's post asks for Node.js
        assert trend["posts"] == 1 and {"skill": "Node.js", "share": 100} == {k: trend["skills"][0][k] for k in ("skill", "share")}
        assert http.post("/api/drafts/approve-all").json() == {"approved": 1}
        assert http.get("/api/state").json()["counts"]["approved"] == 1
        upload = http.post("/api/resumes", data={"label": "Full-stack", "use_for": "React + Node"},
                           files={"file": ("fs.pdf", b"%PDF-1.4 fs", "application/pdf")})
        assert upload.status_code == 200
        assert http.post("/api/resumes", data={"label": "Bad"}, files={"file": ("x.pdf", b"hello", "application/pdf")}).status_code == 400
        assert http.get("/api/history").json() == [] and state["last_collect"] is None
        collector.save_summary(True, "LinkedIn (24h): 1 posts with an email, 1 new")  # survives a restart: it is a file
        assert http.get("/api/state").json()["last_collect"]["text"].endswith("1 new")


# ---------- night window + CSV ----------

def test_night_window(monkeypatch):
    from datetime import datetime as dt
    monkeypatch.setattr(settings, "night_window", "00:00-05:00")
    assert collector.window_start(dt(2026, 12, 22, 1, 30)) == dt(2026, 12, 22, 0, 0)
    assert collector.window_start(dt(2026, 12, 22, 9, 0)) is None         # Mac woke at 9: don't run
    monkeypatch.setattr(settings, "night_window", "23:00-05:00")         # across midnight
    assert collector.window_start(dt(2026, 12, 22, 2, 0)) == dt(2026, 12, 21, 23, 0)
    assert collector.window_start(dt(2026, 12, 22, 23, 30)) == dt(2026, 12, 22, 23, 0)


def test_night_skips_outside_window_and_retries_inside(monkeypatch):
    monkeypatch.setattr(settings, "night_window", "00:00-00:01")
    from datetime import datetime as dt
    if collector.window_start(dt.now()) is None:
        assert "outside the night window" in collector.night()["skipped"]
    monkeypatch.setattr(settings, "night_window", "00:00-23:59")
    calls, naps = [], []
    results = iter([{"message": "claude CLI failed (exit 1): Brave is not open"}, {"found": 0, "added": 0}])
    monkeypatch.setattr(collector, "collect", lambda r, sites=None, force=False: calls.append(r) or next(results))
    monkeypatch.setattr(collector, "time", __import__("types").SimpleNamespace(sleep=naps.append))
    monkeypatch.setattr(settings, "night_retry_minutes", 0)
    out = collector.night()
    assert len(calls) == 2 and len(naps) == 1                        # failed once, retried, succeeded
    assert out["csv"].endswith("leads.csv")
    monkeypatch.setattr(collector, "collect", lambda r, sites=None, force=False: calls.append(r) or {"message": "LinkedIn stopped the run: captcha"})
    collector.night(force=True)
    assert len(calls) == 3                                           # a LinkedIn check is never retried


def test_claude_limit_waits_for_three_am_once(monkeypatch):
    from datetime import datetime as dt
    for text in ["Claude AI usage limit reached|1734567890", "5-hour limit reached \u2219 resets 3am",
                 "You've hit your limit \u00b7 resets 3am (Asia/Calcutta)", 'API Error: 429 {"type":"rate_limit_error"}']:
        assert collector.is_claude_limit(text), text
    assert not collector.is_claude_limit("claude CLI failed (exit 1): Brave is not open")
    assert not collector.is_claude_limit("LinkedIn stopped the run: captcha")

    monkeypatch.setattr(settings, "night_window", "00:00-05:00")
    started = dt(2026, 12, 22, 0, 0)
    assert collector.seconds_until("03:00", started, dt(2026, 12, 22, 1, 0)) == 2 * 3600
    assert collector.seconds_until("03:00", started, dt(2026, 12, 22, 3, 30)) is None   # already past
    monkeypatch.setattr(settings, "night_window", "23:00-05:00")                     # across midnight
    assert collector.seconds_until("03:00", dt(2026, 12, 21, 23, 0), dt(2026, 12, 21, 23, 30)) == int(3.5 * 3600)

    monkeypatch.setattr(settings, "night_window", "00:00-23:59")
    naps, calls = [], []
    monkeypatch.setattr(collector, "time", __import__("types").SimpleNamespace(sleep=naps.append))
    monkeypatch.setattr(collector, "seconds_until", lambda hhmm, started, now=None: 7200)
    limit = {"message": "Claude stopped: You've hit your limit \u00b7 resets 3am"}
    results = iter([limit, {"found": 0, "added": 0}])
    monkeypatch.setattr(collector, "collect", lambda r, sites=None, force=False: calls.append(r) or next(results))
    collector.night()
    assert len(calls) == 2 and naps == [7200]          # waited once for 03:00, then the retry worked
    monkeypatch.setattr(collector, "collect", lambda r, sites=None, force=False: calls.append(r) or limit)
    naps.clear()
    collector.night(force=True)
    assert len(calls) == 3 and naps == []              # a manual run never sits waiting for hours


def test_night_stops_when_the_mac_slept_past_the_window(monkeypatch):
    """Last night: 01:00 had no network, the Mac slept, and the 20-minute retry woke at 07:56."""
    from datetime import datetime as dt
    monkeypatch.setattr(settings, "night_window", "00:00-05:00")
    clock = iter([dt(2026, 12, 23, 1, 0), dt(2026, 12, 23, 7, 56)])        # before and after the nap
    real = collector.window_start
    tonight = dt(2026, 12, 23, 0, 0)  # the planned retry time (now + 20 min) looks inside the window
    monkeypatch.setattr(collector, "window_start", lambda now=None: tonight if now else real(next(clock)))
    monkeypatch.setattr(collector, "last_collect", lambda: None)
    monkeypatch.setattr(collector, "time", __import__("types").SimpleNamespace(sleep=lambda s: None))
    calls = []
    monkeypatch.setattr(collector, "collect", lambda r, sites=None, force=False: calls.append(r) or {"message": "Claude stopped: ENOTFOUND"})
    collector.night()
    assert len(calls) == 1                             # no LinkedIn run at 07:56
    assert "night window" in collector.last_collect_summary()["text"]


def test_csv_export_and_import(tmp_path):
    pipeline.add_leads([{"post_text": POST}])
    path = pipeline.export_csv(tmp_path / "out.csv")
    text = path.read_text(encoding="utf-8-sig")
    assert text.splitlines()[0].startswith("added,company,designation,hr_name,hr_email")
    assert "Acme Labs,Backend Engineer,Priya Sharma,priya.hr@acmelabs.example" in text

    mine = tmp_path / "list.csv"
    mine.write_text("Company Name,Designation,Email,City\nGamma AI,GenAI Engineer,talent@gamma.example,Pune\n"
                    "Acme Labs,Backend Engineer,priya.hr@acmelabs.example,Noida\n,,not-an-email,\n")
    report = pipeline.add_leads(pipeline.leads_from_csv(mine), "csv")
    assert [a["company"] for a in report["added"]] == ["Gamma AI"]
    assert len(report["duplicates"]) == 1 and len(report["rejected"]) == 1


def test_mongo_sync_copies_rows_without_files(monkeypatch):
    from outreach import mongo_sync
    assert "skipped" in mongo_sync.sync()  # no MONGODB_URI: nothing happens

    written = {}

    class FakeCollection:
        def __init__(self, name): self.name = name
        def bulk_write(self, ops, ordered): written[self.name] = ops
        def delete_many(self, query): written[self.name + "_deleted"] = query

    class FakeClient:
        def __init__(self, *a, **k): pass
        def __getitem__(self, db_name): return type("DB", (), {"__getitem__": lambda s, n: FakeCollection(n)})()
        def close(self): pass

    import pymongo
    monkeypatch.setattr(pymongo, "MongoClient", FakeClient)
    monkeypatch.setattr(settings, "mongodb_uri", "mongodb+srv://test")
    pipeline.add_leads([{"post_text": POST}])
    out = mongo_sync.sync()
    assert out["synced"] == {"leads": 1, "emails": 0, "replies": 0, "resumes": 1, "site_logins": 0}
    resume_doc = written["resumes"][0]._doc["$set"]
    assert "path" not in resume_doc and resume_doc["label"] == "Main"   # the PDF location never goes up
    assert written["leads"][0]._filter == {"_id": 1}


def test_page_answers_only_this_mac():
    """Port 80 listens on every network: other devices and foreign Host names must get 403."""
    from outreach.app import app
    cases = [("127.0.0.1", "http://job-outreach.localhost", 200), ("127.0.0.1", "http://127.0.0.1:8765", 200),
             ("::1", "http://localhost:8765", 200),
             ("192.168.1.23", "http://job-outreach.localhost", 403),      # a phone on the same Wi-Fi
             ("127.0.0.1", "http://evil.example", 403)]                     # DNS rebinding from a website
    for client, base, status in cases:
        with TestClient(app, base_url=base, client=(client, 50000)) as http:
            assert http.get("/api/state").status_code == status, (client, base)
    with TestClient(app, base_url="http://job-outreach.localhost", client=("192.168.1.23", 50000)) as http:
        assert http.post("/api/send", headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403


def test_same_company_and_role_is_applied_to_once_a_week(smtp):
    """A job comes back from another recruiter, or with a new post link: no second application within 7 days."""
    same = db.job_key
    assert same("Glow Apps Private Limited (Bharat Jagriti)", "Backend Developers") == same("Glow Apps", "Backend Developer")
    assert same("Big Oh Tech", "Full-Stack Developer (React.js, Node.js)") == same("BigOh Tech Pvt. Ltd.", "Fullstack Developer")
    assert same("Acme Labs", "Sr. Backend Engineer") == same("Acme Labs", "Senior Backend Engineer")
    assert same("Acme Labs", "Backend Engineer") != same("Acme Labs", "Frontend Engineer")
    assert same("Acme Labs", "") is None

    pipeline.add_leads([{"post_text": POST}])                                   # Acme Labs - Backend Engineer
    repost = POST.replace("priya.hr@acmelabs.example", "talent@hirefast.example").replace("Priya", "Neha")
    report = pipeline.add_leads([{"post_text": repost, "post_url": "https://www.linkedin.com/posts/another-link"}])
    assert report["added"] == [] and "Acme Labs" in report["duplicates"][0]["same_as"]   # caught when collected

    # The safety net at send time, for a repeat that got in another way (an older lead, a CSV import...)
    with db.connect() as con:
        db.insert_lead(con, {"company": "Acme Labs Pvt Ltd", "role": "Backend Engineers", "hr_name": "Neha",
                             "hr_email": "talent@hirefast.example", "fit_score": 9})
    result = approve_all_and_send()
    assert result["sent"] == ["Acme Labs <priya.hr@acmelabs.example>"]
    assert "already applied: Acme Labs - Backend Engineer" in result["skipped"][0]["why"]
    assert len(smtp.messages) == 1
    with db.connect() as con:
        skipped = con.execute("SELECT status, note FROM leads WHERE hr_email = 'talent@hirefast.example'").fetchone()
    assert skipped["status"] == "skipped" and "already applied" in skipped["note"]


def test_two_sends_at_once_keep_the_daily_limit(smtp, monkeypatch):
    """24 Dec: the page's Send button and the send command ran together and sent 16 with a limit of 15."""
    monkeypatch.setattr(settings, "daily_limit", 1)
    pipeline.add_leads([{"post_text": POST}, {"post_text": POST_2}])
    pipeline.draft_all_new()
    pipeline.approve_all_drafts()
    plan_room = pipeline.send_plan()["room_today"]
    assert plan_room == 1
    real_plan = pipeline.send_plan
    monkeypatch.setattr(pipeline, "send_plan", lambda: {**real_plan(), "count": 2})  # a send that planned before the other one sent
    result = pipeline.send_approved()  # the public entry point: it also clears the 'send running' flag
    assert len(smtp.messages) == 1 and len(result["sent"]) == 1
    assert "daily limit of 1 reached" in result["message"]


def test_no_daily_cap_and_gmail_quota_stops_cleanly(smtp, monkeypatch):
    """DAILY_LIMIT=0: send every approved email. If Gmail says its own limit is used up, stop and keep the rest approved."""
    monkeypatch.setattr(settings, "daily_limit", 0)
    pipeline.add_leads([{"post_text": POST}, {"post_text": POST_2}])
    pipeline.draft_all_new()
    pipeline.approve_all_drafts()
    assert pipeline.send_plan()["count"] == 2
    real_build = pipeline.mailer.build_message
    calls = []

    def quota_on_second(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded.")
        return real_build(*a, **k)
    monkeypatch.setattr(pipeline.mailer, "build_message", quota_on_second)
    result = pipeline.send_approved()
    assert len(result["sent"]) == 1 and result["failed"] == [] and "Gmail's own daily" in result["message"]
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM emails WHERE status = 'approved'").fetchone()[0] == 1
    monkeypatch.setattr(pipeline.mailer, "build_message", real_build)
    assert len(pipeline.send_approved()["sent"]) == 1                  # the next send picks it up


# ---------- job boards (canned pages: a test never reaches YC, Wellfound or Hacker News) ----------

def test_board_filters_keep_india_and_open_remote_only():
    from outreach import boards
    ok = boards.location_ok
    assert ok("Bengaluru, KA, IN") and ok("India / Remote (US)") and ok("Remote") and ok("Remote (Worldwide)")
    assert ok("Noida") and not ok("Remote (US)") and not ok("San Francisco, CA, US") and not ok("London, England, GB")
    assert not ok("New York, NY, US / Remote (US)") and not ok("in person, US")       # the word "in" is not India
    assert boards.role_ok("Sr Backend Engineer - AI") and boards.role_ok("Founding Full Stack Engineer")
    assert not boards.role_ok("Staff Backend Engineer") and not boards.role_ok("Content Marketer")
    assert boards.role_ok("Acme | Backend Engineer, Designer, Sales | REMOTE", strict=False)
    assert boards._unhide_emails("mail jobs [at] acme [dot] io now") == "mail jobs@acme.io now"
    assert boards._unhide_emails("we work at a startup") == "we work at a startup"


def test_boards_read_yc_wellfound_and_hn(monkeypatch):
    import html as htmlmod, json as jsonmod
    from outreach import boards
    monkeypatch.setattr(settings, "boards_pause_seconds", 0)
    job = lambda i, title, loc, age="3 days": {"id": i, "title": title, "url": f"/companies/x/jobs/{i}", "location": loc,
        "role": "eng", "createdAt": age, "companyName": f"Co{i}", "companyBatchName": "W25", "companyOneLiner": "AI for X",
        "minExperience": "3+ years", "type": "Full-time", "salaryRange": "₹30L - ₹50L", "visa": "US citizen/visa only",
        "skills": ["Node.js"], "hiringManager": None}
    yc_page = lambda jobs: f'<div data-page="{htmlmod.escape(jsonmod.dumps({"props": {"jobPostings": jobs}}))}"></div>'
    wf_state = {"StartupResult:1": {"__typename": "StartupResult", "name": "Wf Co", "highConcept": "Payments",
                                    "companySize": "SIZE_11_50", "highlightedJobListings": [{"__ref": "J:1"}, {"__ref": "J:2"}]},
                "J:1": {"id": "11", "slug": "backend-engineer", "title": "Backend Engineer", "locationNames": ["Bengaluru"],
                        "remote": False, "acceptedRemoteLocationNames": [], "liveStartAt": 0, "jobType": "full-time"},
                "J:2": {"id": "12", "slug": "backend", "title": "Backend Engineer", "locationNames": [], "remote": True,
                        "acceptedRemoteLocationNames": ["United States"], "liveStartAt": 0}}
    wf_page = '<script id="__NEXT_DATA__">' + jsonmod.dumps({"props": {"pageProps": {"apolloState": {"data": wf_state}}}}) + "</script>"
    hn_story = {"hits": [{"title": "Ask HN: Who is hiring? (December 2026)", "objectID": "900"}]}
    hn_thread = {"children": [
        {"id": 901, "created_at_i": 4102444800, "text": "Acme | Backend Engineer (Node.js) | REMOTE<p>Email jobs [at] acme [dot] io"
         '<p><a href="https:&#x2F;&#x2F;acme.io&#x2F;careers&#x2F;backend-engineer-node" rel="nofollow">https:&#x2F;&#x2F;acme.io&#x2F;careers&#x2F;backe...</a>'},
        {"id": 902, "created_at_i": 4102444800, "text": "Beta | Backend Engineer | REMOTE (US)<p>jobs@beta.io"}]}
    pages = {
        "software-engineer/india": yc_page([job(1, "Founding Backend Engineer", "Bengaluru, KA, IN"),
                                            job(2, "Senior SDR", "India"), job(3, "Backend Engineer", "Remote (US)"),
                                            job(4, "Backend Engineer", "Noida", age="about 2 months")]),
        "software-engineer/remote": yc_page([job(5, "Full Stack Engineer", "Remote")]),
        "search_by_date": jsonmod.dumps(hn_story), "items/900": jsonmod.dumps(hn_thread),
    }
    monkeypatch.setattr(boards, "_get", lambda url: next((v for k, v in pages.items() if k in url), wf_page))
    monkeypatch.setattr(boards.time, "time", lambda: 0)       # Wellfound's liveStartAt 0 = posted "now"
    yc = boards.yc()
    assert [p["company"] for p in yc] == ["Co1", "Co5"]                   # SDR, US-only remote and 2-month-old are out
    assert "Visa" not in yc[0]["post_text"] and yc[0]["apply_url"].endswith("/jobs/1")
    wf = boards.wellfound()
    assert [p["post_url"] for p in wf] == ["https://wellfound.com/jobs/11-backend-engineer"]   # US-only remote is out
    monkeypatch.setattr(boards.time, "time", __import__("time").time)
    hn = boards.hn()
    assert len(hn) == 1 and "jobs@acme.io" in hn[0]["post_text"]
    assert hn[0]["apply_url"] == "https://acme.io/careers/backend-engineer-node"   # the href, not the shortened text
    # each HN post keeps its own link: ?id= is what tells them apart
    assert pipeline.clean_url("https://news.ycombinator.com/item?id=901") == "https://news.ycombinator.com/item?id=901"
    assert pipeline.clean_url("https://www.linkedin.com/posts/x-123/?utm_source=share&rcm=abc") == "https://www.linkedin.com/posts/x-123"


def test_apply_on_site_lead_gets_a_note_never_an_email(smtp):
    report = pipeline.add_leads([{"company": "Gamma AI", "role": "Backend Engineer", "post_text": "YC job: Backend Engineer at Gamma AI",
                                  "post_url": "https://www.ycombinator.com/companies/gamma/jobs/1",
                                  "apply_url": "https://www.ycombinator.com/companies/gamma/jobs/1"}], source="yc")
    lead_id = report["added"][0]["id"]
    assert report["added"][0]["status"] == "apply"
    pipeline.draft_all_new()
    assert pipeline.approve_all_drafts() == 0                             # a note is never approved for sending
    assert pipeline.send_approved()["sent"] == [] and smtp.messages == []
    [lead] = pipeline.list_leads("apply")
    assert lead["kind"] == "note" and lead["email_status"] == "draft" and lead["apply_url"].endswith("/jobs/1")
    assert lead["body"].startswith("I'm an SDE 2") and "Best regards" not in lead["body"]  # a fit note, not an email

    pipeline.mark_applied(lead_id)
    assert pipeline.list_leads("apply") == []
    [row] = pipeline.history()
    assert row["outcome"] == "applied_on_site" and row["company"] == "Gamma AI"
    assert pipeline.send_plan()["room_today"] == settings.daily_limit       # a note is not a Gmail email
    again = pipeline.add_leads([{"company": "Gamma AI Pvt Ltd", "role": "Backend Engineers", "post_text": "same job, new link",
                                 "post_url": "https://wellfound.com/jobs/77", "apply_url": "https://wellfound.com/jobs/77"}], "wellfound")
    assert again["added"] == [] and again["duplicates"]                    # applied this week: not again

    pipeline.skip_lead(lead_id, None)
    pipeline.restore_lead(lead_id)
    with db.connect() as con:
        assert db.get_lead(con, lead_id)["status"] == "apply"              # back to Apply on site, not the email queue


def test_a_weak_match_goes_to_skipped_with_the_reason(monkeypatch):
    weak = lambda text, resumes, posted=None: llm.PostAnalysis(
        company="Kaida", role="Sales Manager" if "Sales" in text else "Marketing Lead", hr_name=None, hr_email=None, fit_score=2,
        fit_reason="a sales role, not engineering", red_flags=[], resume=None)
    monkeypatch.setattr(llm, "analyze_post", weak)
    report = pipeline.add_leads([{"post_text": "Kaida | Sales Manager | Remote. Email max@kaida.dev",
                                  "post_url": "https://news.ycombinator.com/item?id=5"},
                                 {"post_text": "Kaida | Marketing Lead | Remote. Apply on our site",
                                  "post_url": "https://news.ycombinator.com/item?id=6", "apply_url": "https://kaida.dev/jobs"},
                                 {"post_text": "no email and no link", "post_url": "https://news.ycombinator.com/item?id=7"}], "hn")
    assert len(report["added"]) == 2 and len(report["rejected"]) == 1      # nothing to apply with: not saved
    with db.connect() as con:
        rows = con.execute("SELECT status, note FROM leads").fetchall()
    assert [r["status"] for r in rows] == ["skipped", "skipped"]
    assert all(r["note"].startswith("fit 2 is under 6: a sales role") for r in rows)
    assert pipeline.draft_all_new()["drafted"] == 0 and pipeline.list_leads("review") == []


def test_job_boards_run_says_what_each_site_gave(monkeypatch):
    from outreach import boards
    acme = {"company": "Acme", "role": "Backend Engineer", "post_text": "Acme is hiring a Backend Engineer, Noida",
            "post_url": "https://wellfound.com/jobs/1", "apply_url": "https://wellfound.com/jobs/1"}
    seen = {"company": "Beta", "role": "Backend Engineer", "post_text": "Beta, Backend Engineer. Write to jobs@beta.io",
            "post_url": "https://news.ycombinator.com/item?id=2"}
    pipeline.add_leads([dict(seen)], "hn")                                  # already in the app from an earlier run

    def down():
        raise OSError("HTTP Error 403")
    monkeypatch.setattr(boards, "SOURCES", {"yc": lambda: [], "wellfound": lambda: [dict(acme)],
                                            "hn": lambda: [dict(seen)], "down": down})
    monkeypatch.setattr(boards, "LABELS", {**boards.LABELS, "down": "Down"})
    monkeypatch.setattr(settings, "boards", "yc,wellfound,hn,down")
    pipeline.collect_boards()

    s = pipeline.state()
    sites = s["last_boards"]["sites"]
    assert sites["yc"]["text"] == "YC: no jobs for your roles in India or remote right now"
    assert sites["wellfound"]["text"] == "Wellfound: 1 new of 1 matching (1 to apply on the site)"
    assert sites["hn"]["text"] == "Hacker News: nothing new (1 matching, all seen before)"
    assert sites["down"]["text"].startswith("Down: could not read the site (OSError: HTTP Error 403")
    assert not s["boards_running"] and s["boards_step"] == ""


def test_nothing_new_says_why():
    from outreach import boards
    r = {"found": 25, "seen": 24, "new": 1, "later": 0, "added": 0, "duplicates": 1, "rejected": 0}
    assert boards._site_text("wellfound", r) == "Wellfound: nothing new (25 matching: 24 seen before, 1 the same job as one you have)"


def test_wellfound_reads_more_pages_until_a_list_runs_out(monkeypatch):
    import json as jsonmod
    from outreach import boards
    monkeypatch.setattr(settings, "boards_pause_seconds", 0)
    monkeypatch.setattr(settings, "boards_pages", 3)
    monkeypatch.setattr(boards, "WELLFOUND_ROLES", ("backend-engineer",))
    monkeypatch.setattr(boards.time, "time", lambda: 0)

    def page(job_id):
        state = {"S:1": {"__typename": "StartupResult", "name": f"Co{job_id}", "highlightedJobListings": [{"__ref": "J"}]},
                 "J": {"id": job_id, "slug": "be", "title": "Backend Engineer", "locationNames": ["Noida"], "remote": False,
                       "acceptedRemoteLocationNames": [], "liveStartAt": 0}}
        return '<script id="__NEXT_DATA__">' + jsonmod.dumps({"props": {"pageProps": {"apolloState": {"data": state}}}}) + "</script>"
    empty = '<script id="__NEXT_DATA__">{"props": {"pageProps": {"apolloState": {"data": {}}}}}</script>'
    asked = []
    pages = {"/india?page=2": page("2"), "/india?page=3": empty, "/role/r/": empty}
    monkeypatch.setattr(boards, "_get", lambda url: asked.append(url) or next((v for k, v in pages.items() if k in url), page("1")))
    assert [p["company"] for p in boards.wellfound()] == ["Co1", "Co2"]      # page 2 found a job page 1 did not
    assert any("page=3" in u for u in asked) and any("/role/r/" in u for u in asked)



REAL_DRAFT_APPLY_NOTE = llm.draft_apply_note  # saved at import, before the fixture swaps in a fake


def test_apply_note_is_a_fit_pitch_not_an_email(monkeypatch):
    seen = {}

    def fake_ask(system, user, shape, temperature):
        seen.update(system=system, user=user)
        return llm.EmailBody(body="I'm an SDE 2 at Jarvis.\n\n- Scale: 50M+ a year.\n\nBased in Noida.\n\nBest regards,\nAmit")

    monkeypatch.setattr(llm, "ask_json", fake_ask)
    monkeypatch.setattr(llm, "profile_text", lambda: "Name: Test Person")
    note = REAL_DRAFT_APPLY_NOTE({"company": "Gamma AI", "role": "Backend  Engineer", "post_text": "We need Go and Kafka"})
    assert note.body == "I'm an SDE 2 at Jarvis.\n\n- Scale: 50M+ a year.\n\nBased in Noida."  # no sign-off, no signature
    assert note.subject == "Why I fit: Backend Engineer"
    assert "strong fit for THIS job" in seen["system"] and "I've already built what this role needs" in seen["system"]
    assert "{" not in seen["system"].split("Return JSON")[0]       # every template slot was filled
    assert "We need Go and Kafka" in seen["user"] and "Recruiter" not in seen["user"]


REAL_ANALYZE_POST = llm.analyze_post  # saved at import, before the fixture swaps in a fake


def test_scoring_uses_the_cheap_model_and_every_call_sends_the_effort(monkeypatch):
    calls = []

    class Done:
        returncode = 0
        stderr = ""

        def __init__(self, cmd):
            calls.append(cmd)
            self.stdout = json.dumps({"is_error": False, "structured_output": {
                "company": "Acme", "role": "Backend Engineer", "hr_name": "", "hr_email": "", "location": "",
                "experience": "", "fit_score": 7, "fit_reason": "ok", "red_flags": [], "resume": None, "body": "Hi"}})

    monkeypatch.setattr(settings, "llm_backend", "claude")
    monkeypatch.setattr(settings, "claude_model", "sonnet")
    monkeypatch.setattr(settings, "score_model", "haiku")
    monkeypatch.setattr(settings, "claude_effort", "medium")
    monkeypatch.setattr(llm.subprocess, "run", lambda cmd, **kw: Done(cmd))
    REAL_ANALYZE_POST("Acme is hiring a Backend Engineer, mail jobs@acme.example", [])
    llm.ask_json("system", "user", llm.EmailBody)                      # writing: the default model
    flag = lambda cmd, name: cmd[cmd.index(name) + 1]
    assert flag(calls[0], "--model") == "haiku" and flag(calls[1], "--model") == "sonnet"
    assert all(flag(c, "--effort") == "medium" for c in calls)


def test_a_site_read_recently_is_not_read_again(monkeypatch):
    from datetime import datetime, timedelta
    from outreach.app import app
    monkeypatch.setattr(settings, "browser_sites", "linkedin")
    monkeypatch.setattr(settings, "collect_min_gap_hours", 12)
    reads = []
    monkeypatch.setattr(collector, "_read_site", lambda site, r, m: (reads.append(site), ([], "log"))[1])
    collector.collect("24h")
    assert reads == ["linkedin"]
    out = collector.collect("24h")                                   # 1 minute later: no Claude run
    assert reads == ["linkedin"] and out["skipped"] and "skipped to save Claude tokens" in out["message"]
    with TestClient(app, base_url="http://job-outreach.localhost", client=("127.0.0.1", 50000)) as http:
        r = http.post("/api/collect").json()
        assert r["skipped"] and "next read after" in r["message"]          # the page offers "Read anyway"
    collector.collect("24h", force=True)                              # "Read anyway"
    assert reads == ["linkedin", "linkedin"]
    old = (datetime.now() - timedelta(hours=13)).isoformat(timespec="seconds")
    collector._reads_file().write_text(json.dumps({"linkedin": old}))
    collector.collect("24h")                                           # past the gap: read again
    assert reads == ["linkedin", "linkedin", "linkedin"]


def test_boards_read_recently_are_not_read_again(monkeypatch):
    from outreach import boards
    calls = []
    def down():
        raise OSError("HTTP Error 503")
    monkeypatch.setattr(boards, "SOURCES", {"yc": lambda: calls.append("yc") or [], "hn": lambda: calls.append("hn") or [],
                                            "down": down})
    monkeypatch.setattr(boards, "LABELS", {**boards.LABELS, "down": "Down"})
    monkeypatch.setattr(settings, "boards", "yc,hn,down")
    monkeypatch.setattr(settings, "collect_min_gap_hours", 12)

    pipeline.collect_boards()
    assert calls == ["yc", "hn"]
    out = pipeline.collect_boards()                     # the board that was down is read again, the others are not
    assert calls == ["yc", "hn"] and "Down: could not read" in pipeline.state()["last_boards"]["sites"]["down"]["text"]
    assert out["yc"]["read_recently"].startswith("YC: read 0.0 hours ago")

    monkeypatch.setattr(settings, "boards", "yc,hn")    # all read recently: nothing runs, the last summary stays
    out = pipeline.collect_boards()
    assert out["skipped"] and out["message"].startswith("YC: read 0.0 hours ago") and "Hacker News: read" in out["message"]
    assert calls == ["yc", "hn"]
    pipeline.collect_boards(force=True)                 # Read anyway
    assert calls == ["yc", "hn", "yc", "hn"]


def test_hiring_sites_show_logins_and_take_a_correction():
    sites = pipeline.hiring_sites()
    assert [x["key"] for x in sites][:3] == ["linkedin", "naukri", "instahyre"] and len(sites) <= 10
    assert all(x["logged_in"] is None for x in sites)          # nothing checked yet
    assert all(x["url"].startswith("https://") for x in sites)
    pipeline.set_site_login("cutshort", True)
    cut = next(x for x in pipeline.hiring_sites() if x["key"] == "cutshort")
    assert cut["logged_in"] is True and cut["note"] == "set by you"
    with pytest.raises(ValueError):
        pipeline.set_site_login("myspace", True)


def test_thread_mail_has_a_short_signature():
    lead = {"hr_name": "Priya Sharma", "role": "Backend Engineer", "company": "Acme Labs"}
    follow = llm.followup_body(lead, "2026-12-20T10:00:00")
    assert follow.endswith("Best regards,\nTest Person") and "+91" not in follow  # they have it from the first email
    assert llm.signature().endswith("+91 00000 00000")                          # first emails keep it


def test_cutshort_reads_matching_jobs(monkeypatch):
    import json as jsonmod
    from outreach import boards
    monkeypatch.setattr(settings, "boards_pause_seconds", 0)
    job = lambda i, title, loc="Bengaluru (Bangalore)", low=3, remote="remote_not_okay": {
        "headline": title, "publicUrl": f"https://cutshort.io/job/{i}", "locationsText": loc, "remoteType": remote,
        "expRange": {"min": low, "max": low + 2}, "companyDetails": {"name": f"Co{i}"}, "allSkills": ["Node.js", "MongoDB"],
        "salaryRangeText": "₹25L - ₹40L / yr", "sanitizedComment": "<p>Build <b>APIs</b> in Node.js.</p>"}
    data = {"props": {"pageProps": {"dehydratedState": {"queries": [{"state": {"data": {"data": {"pageData": {"jobs": [
        job(1, "Backend Engineer (Node.js)"), job(2, "UX Designer"), job(3, "Python Developer", loc="Dubai"),
        job(4, "Senior Backend Engineer", low=7), job(5, "Full Stack Developer", loc="Remote only", remote="remote_only")]}}}}}]}}}}
    page = f'<script id="__NEXT_DATA__" type="application/json">{jsonmod.dumps(data)}</script>'
    monkeypatch.setattr(boards, "_get", lambda url: page)
    posts = boards.cutshort()
    assert [p["company"] for p in posts] == ["Co1", "Co5"]  # not the designer, not Dubai, not a 7+ year job; each once
    assert posts[1]["location"] == "Remote (India)" and posts[0]["experience"] == "3-5 years"
    assert "Skills: Node.js, MongoDB" in posts[0]["post_text"] and "Build APIs in Node.js." in posts[0]["post_text"]
    assert posts[0]["apply_url"] == "https://cutshort.io/job/1" and not posts[0].get("hr_email")


def test_collect_button_reads_linkedin_again_after_an_hour(monkeypatch):
    from datetime import datetime, timedelta
    from outreach.app import app
    monkeypatch.setattr(settings, "browser_sites", "linkedin")
    monkeypatch.setattr(settings, "collect_min_gap_hours", 12)
    monkeypatch.setattr(settings, "collect_manual_gap_hours", 1)
    reads = []
    monkeypatch.setattr(collector, "_read_site", lambda site, r, m: (reads.append(site), ([], "log"))[1])
    ago = lambda h: json.dumps({"linkedin": (datetime.now() - timedelta(hours=h)).isoformat(timespec="seconds")})  # noqa: E731
    with TestClient(app, base_url="http://job-outreach.localhost", client=("127.0.0.1", 50000)) as http:
        collector._reads_file().write_text(ago(0.5))
        r = http.post("/api/collect").json()                       # 30 min ago: still skipped
        assert r["skipped"] and reads == []
        collector._reads_file().write_text(ago(2))
        assert http.post("/api/collect").json() == {"started": True}   # 2 h ago: your click reads again
    assert reads == ["linkedin"]
    collector._reads_file().write_text(ago(2))
    assert collector.collect("24h")["skipped"]                     # the night run keeps its 12 h gap


def test_salary_ranges_are_read_from_boards_and_posts():
    from outreach.pipeline import salary_lpa
    assert salary_lpa("Compensation: ₹20L – ₹50L • No equity") == {"lo": 20.0, "hi": 50.0, "text": "₹20L – ₹50L"}
    assert salary_lpa("Salary: ₹8L - ₹15L / yr\nSkills") == {"lo": 8.0, "hi": 15.0, "text": "₹8L - ₹15L"}
    assert salary_lpa("Salary: $150K - $180K | Visa: no")["lo"] == 127.5
    assert salary_lpa("Compensation: not given") is None and salary_lpa("Salary: Best in industry") is None
    assert salary_lpa("Compensation: 2.0% – 10.0%") is None
    assert salary_lpa("We're hiring a Node.js dev, 12-18 LPA, send CV")["hi"] == 18.0
    assert salary_lpa("Backend role, CTC up to 25 LPA") == {"lo": 0.0, "hi": 25.0, "text": "up to 25 LPA"}


def test_a_same_day_reread_stops_at_posts_already_seen():
    from datetime import datetime, timedelta
    assert "{{SINCE}}" not in collector.build_prompt("24h", 25) and "last read" not in collector.build_prompt("24h", 25)
    at = lambda h: json.dumps({"linkedin": (datetime.now() - timedelta(hours=h)).isoformat(timespec="seconds")})  # noqa: E731
    collector._reads_file().write_text(at(2.5))
    p = collector.build_prompt("24h", 25)
    assert "older than 4h" in p and "{{SINCE}}" not in p
    collector._reads_file().write_text(at(30))
    assert "older than" not in collector.build_prompt("24h", 25)   # the night read is unchanged


def _use_writer(monkeypatch, write):
    """The learning writer is two calls (a summary per source, then posts per topic): fake both with one function
    write(day, material) -> LearningDraft, where material is every source summary joined."""
    monkeypatch.setattr(llm, "summarize_source", lambda source, text: text)
    monkeypatch.setattr(llm, "plan_posts", lambda day, summaries: [write(day, "\n\n".join(f"From {k}:\n{v}" for k, v in summaries.items()))])


def test_learning_log_reads_todays_claude_sessions_and_drafts_posts(tmp_path, monkeypatch):
    import json as _json
    from datetime import date, datetime, timezone
    from fastapi.testclient import TestClient
    from outreach import app as app_mod, learning
    today = date.today().isoformat()
    now_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    proj = tmp_path / "projects" / "-Users-me-code-pylings"
    proj.mkdir(parents=True)
    rows = [{"type": "user", "timestamp": now_utc, "message": {"content": "how does backprop work in a pytorch nn.Linear layer?"}},
            {"type": "user", "timestamp": now_utc, "message": {"content": "<system-reminder>ignore me</system-reminder>"}},
            {"type": "user", "timestamp": now_utc, "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            {"type": "user", "timestamp": now_utc, "message": {"content": [{"type": "text", "text": "<ide_opened_file>x</ide_opened_file>"},
                                                                         {"type": "text", "text": "what is a transformer attention head?"}]}},
            {"type": "assistant", "timestamp": now_utc, "message": {"content": "an answer"}},
            {"type": "user", "timestamp": "2020-01-01T10:00:00Z", "message": {"content": "an old question from another day"}}]
    (proj / "s.jsonl").write_text("\n".join(_json.dumps(r) for r in rows))
    monkeypatch.setattr(settings, "claude_projects_dir", tmp_path / "projects")
    msgs = learning.claude_messages(*learning.window("today"))
    assert msgs == ["[pylings] how does backprop work in a pytorch nn.Linear layer?", "[pylings] what is a transformer attention head?"]

    seen = {}
    def fake(day, material):
        seen["material"] = material
        return llm.LearningDraft(title="Backprop in PyTorch", learned=["How autograd computes gradients."], built=[],
                                 linkedin_post="Today I learned how backprop works in PyTorch.\n\n#PyTorch", x_post="Learned backprop in PyTorch #PyTorch")
    _use_writer(monkeypatch, fake)
    c = TestClient(app_mod.app, base_url="http://job-outreach.localhost", client=("127.0.0.1", 50000))
    e = c.post("/api/learning/draft", json={"notes": "Colab: trained a tiny MLP"}).json()["entries"][0]
    assert "backprop" in seen["material"] and "tiny MLP" in seen["material"]
    assert e["title"] == "Backprop in PyTorch" and e["sources"] == "2 Claude Code messages, your pasted notes"
    assert e["material"]["Your notes"] == ["Colab: trained a tiny MLP"] and len(e["material"]["Claude Code"]) == 2   # the Summary section
    b = c.get("/api/learning").json()["batches"][0]
    assert set(b["summaries"]) == {"Claude Code", "Your notes"} and b["entry_ids"] == [e["id"]]
    e = c.patch(f"/api/learning/{e['id']}", json={"x": "edited", "posted": "x"}).json()
    assert e["x"] == "edited" and e["x_posted_at"] and not e["linkedin_posted_at"]
    assert c.patch("/api/me", json={"x_url": "https://x.com/me"}).json()["x_url"] == "https://x.com/me"
    assert c.get("/api/learning").json()["me"]["x_url"] == "https://x.com/me"
    # nothing to write from: a clear error, no Claude call
    monkeypatch.setattr(settings, "claude_projects_dir", tmp_path / "none")
    r = c.post("/api/learning/draft", json={"notes": ""})
    assert r.status_code == 400 and "Nothing to write from" in r.json()["detail"]
    assert c.get("/learning").status_code == 200



def test_learning_sources_github_udemy_chatgpt_and_batches(tmp_path, monkeypatch):
    import json as _json
    from datetime import datetime, timedelta
    from outreach import learning
    monkeypatch.setattr(settings, "claude_projects_dir", tmp_path / "none")
    # windows: the night batch covers yesterday's day-batch time until now, the day batch from the night batch
    now = datetime(2026, 12, 30, 6, 30)
    assert learning.window("night", now) == (datetime(2026, 12, 29, 17, 30), now)
    later = datetime(2026, 12, 30, 17, 30)
    assert learning.window("day", later) == (datetime(2026, 12, 30, 6, 30), later)

    # GitHub: only events inside the window, written as short lines
    stamp = (datetime.now() - timedelta(minutes=5)).astimezone().isoformat()
    events = [{"type": "PushEvent", "created_at": stamp, "repo": {"name": "me/tina"}, "payload": {"commits": [{"message": "Add barge-in\n\nlong"}]}},
              {"type": "WatchEvent", "created_at": stamp, "repo": {"name": "karpathy/nanoGPT"}, "payload": {}},
              {"type": "WatchEvent", "created_at": "2020-01-01T00:00:00Z", "repo": {"name": "old/repo"}, "payload": {}}]
    class R:
        def raise_for_status(self): pass
        def json(self): return events
    monkeypatch.setattr(learning.httpx, "get", lambda *a, **k: R())
    lines = learning.github_activity("me", *learning.window("today"))
    assert lines == ["pushed to me/tina: Add barge-in", "starred karpathy/nanoGPT"]

    # Udemy: the first read records where you are; the next one reports only progress since then
    answers = iter([{"courses": [{"course": "PyTorch Bootcamp", "progress": 20, "where": "Tensors"}]},
                    {"courses": [{"course": "PyTorch Bootcamp", "progress": 34, "where": "Autograd"}]},
                    {"items": [{"title": "Attention heads", "summary": "- what Q, K and V are"}]}])
    prompts = []
    def fake_browser(prompt):
        prompts.append(prompt); return next(answers)
    monkeypatch.setattr(learning, "_browser_read", fake_browser)
    assert learning.read_source("udemy")["text"] == "PyTorch Bootcamp: 20% done, at Tensors"
    assert learning.read_source("udemy")["text"] == "PyTorch Bootcamp: 20% -> 34%, now at Autograd"
    assert "never tick" in prompts[0].lower()
    learning.save_me({"chatgpt_project": "ML study", "github_user": "https://github.com/me/", "sources": {"chatgpt": True, "udemy": True}})
    assert learning.me()["github_user"] == "me"
    r = learning.read_source("chatgpt")
    assert r["count"] == 1 and '"ML study"' in prompts[-1] and "Never type" in prompts[-1]

    # the batch: reads what is on, then writes one entry from everything (Claude Code, GitHub, reads)
    seen = {}
    def fake_draft(day, material):
        seen["m"] = material
        return llm.LearningDraft(title="Autograd", learned=["x"], built=[], linkedin_post="p", x_post="x")
    _use_writer(monkeypatch, fake_draft)
    monkeypatch.setattr(learning, "_browser_read", lambda p: {"items": []} if "ChatGPT" in p else {"courses": [{"course": "PyTorch Bootcamp", "progress": 34}]})
    monkeypatch.setattr(learning, "window", lambda slot, now=None: (datetime.now() - timedelta(hours=1), datetime.now()))  # any time of day
    log = learning.batch("day")
    assert log["entry"] == "Autograd" and log["reads"] == {"chatgpt": 0, "udemy": 0}
    assert "starred karpathy/nanoGPT" in seen["m"] and "Attention heads" in seen["m"] and "20% -> 34%" in seen["m"]
    assert learning.entries()[0]["slot"] == "day"
    # nothing at all: the batch logs it and does not raise
    learning.save_me({"sources": {"github": False, "chatgpt": False, "udemy": False}})
    assert learning.batch("night")["entry"] is None


def test_learning_posts_always_carry_common_hashtags():
    li = llm.ensure_hashtags("Today I fine-tuned a small transformer in PyTorch.", "linkedin")
    tags = li.split("\n")[-1].split()
    assert tags[0] == "#LearningInPublic" and "#PyTorch" in tags and 4 <= len(tags) <= 5
    x = llm.ensure_hashtags("Learned how attention heads work in a transformer, finally clicked " + "x" * 150, "x")
    assert "#buildinpublic" in x and len(x) <= 280
    ok = "Built a RAG demo #LearningInPublic #RAG #AI #LLM"
    assert llm.ensure_hashtags(ok, "linkedin") == ok          # already has enough: untouched



def test_read_one_chat_by_link_and_make_an_entry_from_it(monkeypatch):
    from outreach import learning
    import pytest as _pytest
    with _pytest.raises(ValueError):
        learning.read_link("https://example.com/c/123")
    prompts = []
    monkeypatch.setattr(learning, "_browser_read", lambda p: prompts.append(p) or {"title": "Attention", "summary": "- Q, K and V\n- softmax over scores"})
    item = learning.read_link("https://chatgpt.com/c/abc-123?model=x")
    assert item["site"] == "ChatGPT" and "https://chatgpt.com/c/abc-123" in prompts[0] and "?model" not in prompts[0]
    assert "Never type" in prompts[0] and learning.link_reads()[0]["title"] == "Attention"
    assert learning.read_link("https://claude.ai/chat/0f1e2d")["site"] == "Claude"
    # a whole project: newest chats, and a second read skips chats it already summarized
    url = "https://chatgpt.com/g/g-p-6acb050dd020-learning-ai/project"
    assert learning.link_ok(url) and learning.link_ok("https://claude.ai/project/0f1e") and not learning.link_ok("https://chatgpt.com/g/g-p-x/files")
    prompts.clear()
    monkeypatch.setattr(learning, "_browser_read", lambda p: prompts.append(p) or {"project": "Learning AI", "items": [
        {"title": "Backprop", "summary": "- chain rule"}, {"title": "Attention", "summary": "- Q, K and V"}]})
    proj = learning.read_link(url)
    assert proj["title"] == "Learning AI (2 chats)" and proj["chats"] == ["Backprop", "Attention"] and "## Backprop" in proj["summary"]
    assert "Never type" in prompts[0] and "none yet" in prompts[0] and url in prompts[0]
    monkeypatch.setattr(learning, "_browser_read", lambda p: prompts.append(p) or {"project": "Learning AI", "items": []})
    assert learning.read_link(url) == {} and '"Backprop", "Attention"' in prompts[-1]
    assert learning.link_reads()[0]["title"] == "Learning AI (2 chats)"
    monkeypatch.setattr(learning, "_browser_read", lambda p: prompts.append(p) or {"title": "Attention", "summary": "- Q, K and V\n- softmax over scores"})
    seen = {}
    _use_writer(monkeypatch, lambda day, m: seen.setdefault("m", m) and llm.LearningDraft(
        title="Attention", learned=["x"], built=[], linkedin_post="p #LearningInPublic #AI #LLM #NLP", x_post="x #buildinpublic #AI"))
    learning.save_me({"sources": {"claude": False, "github": False}})
    e = learning.draft(None, "", True)["entries"][0]         # a picked chat counts even with every source off
    assert "Chats you picked" in seen["m"] and e["material"]["Chats you picked"]
    seen.clear()
    e = learning.draft(None, 'ChatGPT chat "Attention":\n- Q, K and V', only_notes=True)
    assert "Chats you picked" not in seen["m"] and "Q, K and V" in seen["m"]



def test_learning_merges_by_topic_and_keeps_separate_topics_apart(monkeypatch):
    from outreach import learning
    learning.save_me({"sources": {"claude": False, "github": False}})
    calls = []
    monkeypatch.setattr(llm, "summarize_source", lambda source, text: calls.append(source) or "- " + text.splitlines()[0])
    def plan(day, summaries):
        assert set(summaries) == {"Your notes"}
        return [llm.LearningDraft(title="Attention", sources=["ChatGPT", "Your notes"], learned=["a"], built=[], linkedin_post="p", x_post="x"),
                llm.LearningDraft(title="Docker layers", sources=["Your notes"], learned=["b"], built=[], linkedin_post="q", x_post="y")]
    monkeypatch.setattr(llm, "plan_posts", plan)
    r = learning.draft(None, "Coded attention in Colab\nLearned Docker layer caching")
    assert calls == ["Your notes"]                                  # long or raw sources get their own summary first
    assert [e["title"] for e in r["entries"]] == ["Attention", "Docker layers"]   # two topics, two posts
    assert r["entries"][0]["sources"] == "ChatGPT + Your notes" and learning.batches()[0]["entry_ids"] == [e["id"] for e in r["entries"]]
    monkeypatch.setattr(llm, "plan_posts", lambda day, s: [])
    with pytest.raises(ValueError):
        learning.draft(None, "nothing much")


def test_expected_ctc_question_looks_up_the_pay_and_keeps_the_22_floor(smtp, monkeypatch):
    from outreach.pipeline import expected_ctc
    monkeypatch.setattr(settings, "ctc_floor_lpa", 22.0)
    monkeypatch.setattr(settings, "ctc_default_range", "24-28")
    # always a tight range (4 LPA), never "25-50": from the middle of the post's own range up
    assert expected_ctc("Salary: 20-40 LPA", None)["range"] == "30-34 LPA"
    assert expected_ctc("Budget 15-25 LPA", None)["range"] == "22-25 LPA"        # the floor, within the post's top
    # else from the middle of what the company pays, raised to the 22 floor
    assert expected_ctc("", {"found": True, "low_lpa": 18, "high_lpa": 30})["range"] == "24-28 LPA"
    low = expected_ctc("", {"found": True, "low_lpa": 12, "high_lpa": 20})
    assert low["range"] == "22-26 LPA" and "22 LPA floor" in low["why"]
    assert expected_ctc("", {"found": False})["range"] == "24-28 LPA"            # nothing found: your default
    monkeypatch.setattr(settings, "ctc_default_range", "")
    assert expected_ctc("", None)["range"] == "22-26 LPA"                        # no default set: floor and up

    pipeline.add_leads([{"post_text": POST}])
    approve_all_and_send()
    monkeypatch.setattr(mailer, "fetch_replies", lambda checks, known=frozenset(): [
        m for m in [reply_msg("<r2@acmelabs.example>", "Thanks Amit. What are your current and expected CTC?")]
        if m["message_id"] not in known])
    looked = []
    monkeypatch.setattr(llm, "research_pay", lambda company, role, location="": looked.append(company) or llm.PayResearch(
        found=True, low_lpa=18, high_lpa=30, note="SDE 2, 2-5 yrs",
        sources=[llm.PaySource(site="AmbitionBox", figure="₹18L - ₹30L", url="https://www.ambitionbox.com/x")]))
    told = []
    real = llm.draft_reply
    monkeypatch.setattr(llm, "draft_reply", lambda lead, reply, ctc="": told.append(ctc) or real(lead, reply, ctc))
    pipeline.check_replies()
    [r] = pipeline.list_replies()
    assert looked == ["Acme Labs"] and told == ["24-28 LPA"]
    assert r["pay"]["range"] == "24-28 LPA" and r["pay"]["research"]["sources"][0]["site"] == "AmbitionBox"
    pipeline.draft_reply(r["id"])                                  # Write again: the research is kept, not repeated
    assert looked == ["Acme Labs"] and told[-1] == "24-28 LPA"
    pipeline.draft_reply(r["id"], fresh_pay=True)                  # Look up the pay again
    assert looked == ["Acme Labs", "Acme Labs"]
    assert not llm.ASKS_CTC_RE.search("Thanks, have sent to TA")   # a plain thank-you never triggers a search


def test_a_body_wrapped_in_json_twice_is_unwrapped():
    assert llm.EmailBody(body='{"body":"Hi Sneha,\\n\\nThanks."}').body == "Hi Sneha,\n\nThanks."
    assert llm.EmailBody(body="Hi Sneha, my notice period is 30 days.").body == "Hi Sneha, my notice period is 30 days."


def test_not_replying_to_spam_blocks_the_company_and_sends_nothing(smtp, monkeypatch):
    pipeline.add_leads([{"post_text": POST}])
    approve_all_and_send()
    monkeypatch.setattr(mailer, "fetch_replies", lambda checks, known=frozenset(): [
        m for m in [reply_msg("<r9@acmelabs.example>", "Pay 5000 to confirm your interview slot")] if m["message_id"] not in known])
    pipeline.check_replies()
    [r] = pipeline.list_replies()
    before = len(smtp.messages)
    out = pipeline.update_reply(r["id"], status="rejected", reason="spam", block=True)
    assert out["blocked"] == ["Acme Labs", "acmelabs.example"] and len(smtp.messages) == before   # nothing sent
    [r] = pipeline.list_replies()
    assert (r["status"], r["reject_reason"]) == ("rejected", "spam or scam")
    with pytest.raises(ValueError):
        pipeline.send_reply(r["id"], "Hi")                       # a reply you rejected can't go out by accident
    # a new post from that company (any spelling) or that domain is skipped before any Claude call
    rep = pipeline.add_leads([{"post_text": "Acme Labs Pvt Ltd hiring backend engineers, mail jobs@acmelabs.example",
                               "company": "Acme Labs Pvt Ltd", "hr_email": "jobs@acmelabs.example"}])
    assert rep["added"] == [] and rep["blocked"] and "spam or scam" in rep["blocked"][0]["why"]
    # undo: back to "needs an answer", and the blocks it made are gone
    pipeline.update_reply(r["id"], status="new")
    assert pipeline.list_replies()[0]["status"] == "new" and pipeline.blocked_list() == []
    # a Gmail sender: only that one address is blocked, never all of gmail.com
    with db.connect() as con:
        assert db.block(con, None, "someone@gmail.com", "other") == ["someone@gmail.com"]
        assert db.is_blocked(con, None, "other@gmail.com") is None


def test_a_job_you_emailed_yourself_is_marked_applied_and_never_sent_again(smtp, monkeypatch):
    pipeline.add_leads([{"post_text": POST}])
    with db.connect() as con:
        con.execute("UPDATE emails SET status = 'approved' WHERE kind = 'first'")      # approved for the morning send
    asked = []
    def mine(checks, known=frozenset()):
        asked.append([c[0] for c in checks])
        return {"priya.hr@acmelabs.example": {"subject": "Backend Engineer application", "body": "Hi Priya, I applied myself.",
                                              "message_id": "<mine@mail.gmail.com>", "sent_at": "2026-12-30T10:00:00"}}
    monkeypatch.setattr(mailer, "find_my_sends", mine)
    out = pipeline.check_replies()
    assert out["applied_by_you"] == ["Acme Labs <priya.hr@acmelabs.example>"] and asked == [["priya.hr@acmelabs.example"]]
    [lead] = pipeline.list_leads("all")
    assert pipeline.view_of(lead) == "sent" and "yourself" in lead["note"]
    with db.connect() as con:
        e = con.execute("SELECT * FROM emails WHERE kind = 'first'").fetchone()
    assert (e["status"], e["message_id"], e["body"]) == ("sent", "<mine@mail.gmail.com>", "Hi Priya, I applied myself.")
    before = len(smtp.messages)
    pipeline.send_approved()
    assert len(smtp.messages) == before                     # the app's own draft never goes out
    asked.clear()
    pipeline.check_replies()
    assert asked == []                                      # already sent: not looked up again
