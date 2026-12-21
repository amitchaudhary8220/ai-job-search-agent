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

from . import collector, db, pipeline
from .config import settings

STATIC = Path(__file__).parent / "static"


def resume_dir() -> Path:
    return settings.db_path.parent / "resumes"  # data/resumes, next to the database


@asynccontextmanager
async def lifespan(_app):
    db.init()
    yield


app = FastAPI(title="Job Outreach", lifespan=lifespan)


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


class SkipIn(BaseModel):
    note: str | None = None


class LeadResume(BaseModel):
    resume_id: int | None = None


class ResumeEdit(BaseModel):
    label: str | None = None
    use_for: str | None = None
    make_default: bool = False


# ---------- page + state ----------

@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/state")
def get_state():
    return pipeline.state()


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
def collect(background: BackgroundTasks, range: str = "auto"):
    """Claude reads LinkedIn in your browser (takes a few minutes), then the emails get written."""
    if range != "auto" and range not in collector.RANGES:
        raise HTTPException(400, f"range must be one of {list(collector.RANGES)}")
    if collector.COLLECT_STATE["running"]:
        raise HTTPException(400, "already collecting")
    background.add_task(collector.collect, range)
    return {"started": True}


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


def main():
    import uvicorn
    uvicorn.run("outreach.app:app", host="127.0.0.1", port=int(os.getenv("PORT", "8765")))
