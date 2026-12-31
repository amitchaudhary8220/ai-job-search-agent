"""HTTP API + the review page.   uv run outreach   ->   http://127.0.0.1:8765

Thin layer: every route calls one function in pipeline.py (like Express routes calling a service).
It listens on 127.0.0.1 only: this app can send email as you, so it is not exposed to your network.
"""

import os
import re
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from . import collector, db, learning, pipeline
from .config import settings

STATIC = Path(__file__).parent / "static"


def resume_dir() -> Path:
    return settings.db_path.parent / "resumes"  # data/resumes, next to the database


@asynccontextmanager
async def lifespan(_app):
    db.init()
    yield


app = FastAPI(title="Job Outreach", lifespan=lifespan)

LOCAL_CLIENTS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
LOCAL_NAMES = {"127.0.0.1", "localhost", "job-outreach.localhost", "::1"}


def from_this_mac(scope: dict) -> bool:
    """True only for a browser on this Mac that asked for one of the app's own names."""
    client = scope.get("client")
    host = dict(scope.get("headers") or []).get(b"host", b"").decode("latin-1").lower()
    name = host[1:host.find("]")] if host.startswith("[") else host.rsplit(":", 1)[0]
    return bool(client) and client[0] in LOCAL_CLIENTS and name in LOCAL_NAMES


class LocalOnly:
    """The page approves and sends email as you, so it answers only this Mac.
    Port 80 must listen on every network (macOS gives port 80 to a normal user only on 0.0.0.0), so:
    - another device (same Wi-Fi) is refused, judged by the connection's real address;
    - a Host that is not one of the app's names is refused, so a website cannot point its own
      domain at 127.0.0.1 (DNS rebinding) and drive this page through your browser."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and not from_this_mac(scope):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
            await send({"type": "http.response.body", "body": b"Forbidden: this page only answers the Mac that runs it\n"})
            return
        await self.inner(scope, receive, send)


app.add_middleware(LocalOnly)


# Errors from pipeline.py become proper HTTP errors (like an Express error middleware).
@app.exception_handler(LookupError)
async def not_found(_req: Request, exc: LookupError):
    return JSONResponse({"detail": str(exc)}, status_code=404)


@app.exception_handler(ValueError)
async def bad_request(_req: Request, exc: ValueError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


class LeadIn(BaseModel):
    company: str | None = None
    role: str | None = None
    hr_name: str | None = None
    hr_email: str | None = None
    location: str | None = None
    experience: str | None = None
    post_url: str | None = None
    post_text: str | None = None
    posted: str | None = None


class PasteIn(BaseModel):
    text: str
    post_url: str | None = None


class EmailEdit(BaseModel):
    subject: str
    body: str


class ReplyEdit(BaseModel):
    draft: str | None = None
    status: str | None = None   # new | done (no answer needed) | rejected (you won't answer)
    reason: str | None = None   # for rejected: spam | company | not_interested | other
    block: bool = False         # for rejected: never email this company / sender again


class ReplySend(BaseModel):
    body: str


class SkipIn(BaseModel):
    note: str | None = None


class LeadResume(BaseModel):
    resume_id: int | None = None


class ResumeEdit(BaseModel):
    label: str | None = None
    use_for: str | None = None
    make_default: bool = False


# ---------- page + state ----------

# The app's pages: one file, and the page shows the part its address names (/review, /history...).
PAGES = {"review", "approved", "apply", "replies", "history", "skipped", "all", "find", "sites", "explore", "learning", "settings"}


@app.get("/")
def index():
    # no-cache: the browser checks for a newer page each time, so an update shows without a hard refresh
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/explore")
def get_explore():
    return pipeline.explore()


@app.get("/api/trends")
def get_trends():
    return pipeline.trends()


@app.get("/api/learning")
def learning_list():
    return {"entries": learning.entries(), "batches": learning.batches(), "me": learning.me(), "status": learning.sources_status()}


@app.post("/api/learning/read/{source}")
def learning_read(source: str, background: BackgroundTasks):
    if source not in ("chatgpt", "udemy"):
        raise HTTPException(404, "only chatgpt and udemy are read in the browser")
    if learning.READ_STATE["running"]:
        raise HTTPException(409, f"already reading {learning.READ_STATE['running']}")
    def run():
        try:
            learning.read_source(source)
        except Exception:
            pass  # the message is in READ_STATE["last"]
    background.add_task(run)
    return {"started": source}


class LearningIn(BaseModel):
    day: str | None = None
    notes: str = ""
    use_claude: bool = True
    only_notes: bool = False


@app.post("/api/learning/draft")
def learning_draft(body: LearningIn):
    try:
        return learning.draft(body.day, body.notes, body.use_claude, only_notes=body.only_notes)
    except ValueError as e:
        raise HTTPException(400, str(e))


class LinkIn(BaseModel):
    url: str


@app.post("/api/learning/read-link")
def learning_read_link(body: LinkIn, background: BackgroundTasks):
    if not learning.link_ok(body.url):
        raise HTTPException(400, learning.LINK_HELP)
    if learning.READ_STATE["running"]:
        raise HTTPException(409, f"already reading {learning.READ_STATE['running']}")
    def run():
        try:
            learning.read_link(body.url)
        except Exception:
            pass  # the message is in READ_STATE["last"]
    background.add_task(run)
    return {"started": "link"}


class LearningEdit(BaseModel):
    linkedin: str | None = None
    x: str | None = None
    posted: str | None = None
    unposted: str | None = None


@app.patch("/api/learning/{eid}")
def learning_edit(eid: int, body: LearningEdit):
    try:
        return learning.update(eid, body.linkedin, body.x, body.posted, body.unposted)
    except KeyError:
        raise HTTPException(404, "no such entry")


@app.delete("/api/learning/{eid}")
def learning_delete(eid: int):
    learning.delete(eid)
    return {"ok": True}


class MeIn(BaseModel):
    linkedin_url: str | None = None
    x_url: str | None = None
    github_user: str | None = None
    chatgpt_project: str | None = None
    sources: dict[str, bool] | None = None


@app.patch("/api/me")
def me_edit(body: MeIn):
    return learning.save_me(body.model_dump(exclude_none=True))


@app.get("/{page}")
def page(page: str):
    if page not in PAGES:
        raise HTTPException(404, "no such page")
    return index()


@app.get("/api/state")
def get_state():
    return pipeline.state()


@app.get("/api/hiring-sites")
def hiring_sites():
    return pipeline.hiring_sites()


@app.post("/api/hiring-sites/{key}/login")
def hiring_site_login(key: str, logged_in: bool = True):
    try:
        pipeline.set_site_login(key, logged_in)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"ok": True}


@app.get("/api/history")
def get_history():
    return pipeline.history()


@app.get("/api/leads.csv")
def leads_csv():
    from datetime import date
    return Response("\ufeff" + pipeline.csv_text(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="job-leads-{date.today()}.csv"'})


@app.get("/api/leads")
def get_leads(view: str = "review"):
    return pipeline.list_leads(view)


# ---------- leads in ----------

@app.post("/api/leads/import")
def import_leads(items: list[LeadIn], source: str = "linkedin"):
    return pipeline.add_leads([i.model_dump() for i in items], source)


@app.post("/api/leads/paste")
def paste_post(body: PasteIn):
    if len(body.text.strip()) < 40:
        raise HTTPException(400, "paste the whole post text")
    return pipeline.add_leads([{"post_text": body.text, "post_url": body.post_url}], "manual")


@app.post("/api/collect")
def collect(background: BackgroundTasks, range: str = "auto", force: bool = False):
    """Claude reads LinkedIn in your browser (takes a few minutes), then the emails get written."""
    if range != "auto" and range not in collector.RANGES:
        raise HTTPException(400, f"range must be one of {list(collector.RANGES)}")
    if collector.COLLECT_STATE["running"]:
        raise HTTPException(400, "already collecting")
    sites = collector.browser_sites()
    gap = settings.collect_manual_gap_hours  # your click: new HR posts appear during the day, so a short gap
    fresh = {} if force else collector.fresh_sites(sites, gap_hours=gap)
    if sites and len(fresh) == len(sites):  # read recently: no Claude run, the page offers "Read anyway"
        return {"skipped": True, "message": "; ".join(collector.skip_text(s, t, gap_hours=gap) for s, t in fresh.items()) + "."}
    background.add_task(collector.collect, range, force=force, gap_hours=gap)
    return {"started": True}


@app.post("/api/boards/collect")
def boards_collect(background: BackgroundTasks, force: bool = False):
    """Read YC, Wellfound, Cutshort and Hacker News now (a few minutes: Claude scores each new post).
    Boards read within COLLECT_MIN_GAP_HOURS are skipped unless force."""
    from . import boards
    if pipeline.BOARDS_STATE["running"]:
        raise HTTPException(400, "already reading the job boards")
    message = boards.skip_message(force)
    if message:
        return {"skipped": True, "message": message}
    background.add_task(pipeline.collect_boards, force=force)
    return {"started": True}


@app.post("/api/leads/{lead_id}/applied")
def applied(lead_id: int):
    pipeline.mark_applied(lead_id)
    return {"ok": True}


# ---------- drafts + review ----------

@app.post("/api/drafts/all")
def draft_all():
    return pipeline.draft_all_new()


@app.post("/api/drafts/approve-all")
def approve_all():
    return {"approved": pipeline.approve_all_drafts()}


@app.post("/api/leads/{lead_id}/draft")
def draft_one(lead_id: int):
    return pipeline.draft_for_lead(lead_id)


@app.post("/api/leads/{lead_id}/skip")
def skip(lead_id: int, body: SkipIn | None = None):
    pipeline.skip_lead(lead_id, body.note if body else None)
    return {"ok": True}


@app.post("/api/leads/{lead_id}/restore")
def restore(lead_id: int):
    pipeline.restore_lead(lead_id)
    return {"ok": True}


@app.patch("/api/leads/{lead_id}/resume")
def lead_resume(lead_id: int, body: LeadResume):
    pipeline.set_lead_resume(lead_id, body.resume_id)
    return {"ok": True}


@app.patch("/api/emails/{email_id}")
def edit_email(email_id: int, body: EmailEdit):
    pipeline.edit_email(email_id, body.subject, body.body)
    return {"ok": True}


@app.post("/api/emails/{email_id}/approve")
def approve(email_id: int):
    pipeline.set_email_status(email_id, approve=True)
    return {"ok": True}


@app.post("/api/emails/{email_id}/unapprove")
def unapprove(email_id: int):
    pipeline.set_email_status(email_id, approve=False)
    return {"ok": True}


# ---------- send, replies, follow-ups ----------

@app.post("/api/send")
def send(background: BackgroundTasks):
    plan = pipeline.send_plan()
    if plan["message"]:
        raise HTTPException(400, plan["message"])
    if settings.dry_run:  # quick: just writes files, so answer with the result
        return pipeline.send_approved()
    background.add_task(pipeline.send_approved)  # real sends pause between emails: run after responding
    return {"started": plan["count"]}


@app.post("/api/replies/check")
def replies():
    return pipeline.check_replies()


@app.get("/api/replies")
def replies_list():
    return pipeline.list_replies()


@app.post("/api/replies/{rid}/draft")
def reply_draft(rid: int, repay: bool = False):
    try:
        return pipeline.draft_reply(rid, fresh_pay=repay)
    except KeyError as e:
        raise HTTPException(404, str(e))


@app.patch("/api/replies/{rid}")
def reply_edit(rid: int, edit: ReplyEdit):
    try:
        out = pipeline.update_reply(rid, edit.draft, edit.status, edit.reason, edit.block)
    except KeyError as e:
        raise HTTPException(404, str(e))
    return {"ok": True, **out}


@app.get("/api/blocked")
def blocked():
    return pipeline.blocked_list()


@app.delete("/api/blocked/{bid}")
def unblock(bid: int):
    pipeline.unblock(bid)
    return {"ok": True}


@app.post("/api/replies/{rid}/send")
def reply_send(rid: int, data: ReplySend):
    """Only from the Send button on the Replies page: you read the answer and click."""
    try:
        return pipeline.send_reply(rid, data.body)
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/followups/draft")
def followups():
    return pipeline.draft_followups()


# ---------- resumes ----------

@app.get("/api/resumes")
def resumes():
    with db.connect() as con:
        return db.list_resumes(con)


@app.post("/api/resumes")
async def add_resume(label: str = Form(...), use_for: str = Form(""), file: UploadFile = File(...)):
    data = await file.read()
    if not data.startswith(b"%PDF"):
        raise HTTPException(400, "that file is not a PDF")
    label = label.strip()
    if not label:
        raise HTTPException(400, "give the resume a label, e.g. GenAI")
    resume_dir().mkdir(parents=True, exist_ok=True)
    path = resume_dir() / (re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") + ".pdf")
    try:
        with db.connect() as con:
            resume_id = db.add_resume(con, label, use_for.strip(), str(path))
    except sqlite3.IntegrityError:
        raise HTTPException(400, f'there is already a resume called "{label}"')
    path.write_bytes(data)
    return {"id": resume_id}


@app.patch("/api/resumes/{resume_id}")
def edit_resume(resume_id: int, body: ResumeEdit):
    try:
        with db.connect() as con:
            db.update_resume(con, resume_id, body.label, body.use_for, body.make_default)
    except sqlite3.IntegrityError:
        raise HTTPException(400, "that label is already used")
    return {"ok": True}


@app.delete("/api/resumes/{resume_id}")
def delete_resume(resume_id: int):
    with db.connect() as con:
        row = con.execute("SELECT path FROM resumes WHERE id = ?", (resume_id,)).fetchone()
        if not row:
            raise HTTPException(404, "no such resume")
        db.delete_resume(con, resume_id)
    path = Path(row["path"])
    if path.parent == resume_dir():  # only delete copies the app made, never your original file
        path.unlink(missing_ok=True)
    return {"ok": True}


@app.get("/api/resumes/{resume_id}/file")
def resume_file(resume_id: int):
    with db.connect() as con:
        row = con.execute("SELECT path FROM resumes WHERE id = ?", (resume_id,)).fetchone()
    if not row or not Path(row["path"]).is_file():
        raise HTTPException(404, "file not found")
    return FileResponse(row["path"], media_type="application/pdf")


def _listen(host: str, port: int):
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    return sock


def main():
    import uvicorn
    port = int(os.getenv("PORT", "8765"))
    sockets = [_listen("127.0.0.1", port)]
    if friendly := settings.friendly_port:
        try:  # all networks, as macOS requires for port 80 without sudo: LocalOnly turns other devices away
            sockets.append(_listen("0.0.0.0", friendly))
            print(f"Open http://job-outreach.localhost{'' if friendly == 80 else f':{friendly}'}", flush=True)
        except OSError as e:
            print(f"Port {friendly} is not free ({e}): open http://job-outreach.localhost:{port}", flush=True)
    # proxy_headers=False: an X-Forwarded-For header must not be able to pass for this Mac
    uvicorn.Server(uvicorn.Config(app, proxy_headers=False)).run(sockets=sockets)
