"""A copy of the app's data in MongoDB Atlas (database job_outreach).

SQLite on the Mac stays the working database: the 1 AM job must keep working even if Atlas or the
network is down. sync() upserts every lead, email and resume entry into Atlas, keyed by the SQLite id,
so running it again only updates. Resume PDFs never leave the Mac: only their label and "use for" go up.

Collections: leads, emails, replies, resumes   (like the SQLite tables, with _id = the SQLite id)
             site_logins            (Hiring sites: which platforms you are logged in to, _id = the site key)
"""

from .config import settings
from . import db

TABLES = {
    "leads": "SELECT * FROM leads",
    "emails": "SELECT * FROM emails",
    "replies": "SELECT * FROM replies",
    "resumes": "SELECT id, label, use_for, is_default, created_at FROM resumes",  # no file paths, no PDFs
}


def sync() -> dict:
    if not settings.mongodb_uri:
        return {"skipped": "MONGODB_URI is not set in .env"}
    from pymongo import MongoClient, UpdateOne  # imported here: the app runs fine without Atlas

    with db.connect() as con:
        data = {name: [dict(r) for r in con.execute(sql)] for name, sql in TABLES.items()}
    from .pipeline import _logins  # data/site_logins.json: the logins you confirmed on the Hiring sites page
    data["site_logins"] = [{"id": key, **value} for key, value in _logins().items()]
    client = MongoClient(settings.mongodb_uri, serverSelectionTimeoutMS=15000, appname="job-outreach")
    try:
        target = client[settings.mongodb_db]
        counts = {}
        for name, rows in data.items():
            ops = [UpdateOne({"_id": r["id"]}, {"$set": {k: v for k, v in r.items() if k != "id"}}, upsert=True)
                   for r in rows]
            if ops:
                target[name].bulk_write(ops, ordered=False)
            # a resume deleted on the page is deleted in Atlas too (leads and emails are never deleted)
            if name == "resumes":
                target[name].delete_many({"_id": {"$nin": [r["id"] for r in rows]}})
            counts[name] = len(rows)
        return {"synced": counts, "database": settings.mongodb_db}
    finally:
        client.close()
