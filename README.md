# AI Job-Search Agent

![Python](https://img.shields.io/badge/Python-3776AB) ![FastAPI](https://img.shields.io/badge/FastAPI-009688) ![Claude](https://img.shields.io/badge/Claude-D97757) ![SQLite](https://img.shields.io/badge/SQLite-003B57)

An agent that runs every night: it **collects hiring posts** (LinkedIn through a browser agent, plus YC, Wellfound, Cutshort and Hacker News), **scores each one against my profile**, and **drafts a tailored application**: an email to the recruiter, or a short "why I fit" note for job sites. I review everything in a small web app; approved emails go out from Gmail the next morning with the right resume.

## Screenshots

_From a copy of the app filled with made-up jobs; the real app holds real recruiters' details, so it stays private._

![Overview: mission control with applications in flight, today's numbers and what needs you](docs/screenshots/overview.png)

| Apply on site: site and pay filters, skill match, a note ready to paste | Explore: market trends, highest-paid skills, who pays |
|---|---|
| ![Apply on site](docs/screenshots/apply.png) | ![Explore](docs/screenshots/explore.png) |

## Highlights

- **Multi-source collection:** a Claude browser agent reads LinkedIn search results (read-only); public job boards are read over plain HTTP.
- **LLM scoring with a rubric:** every post gets a 0–10 fit score and a reason; scams, duplicates and poor fits are dropped.
- **Grounded writing:** emails use only facts from one profile file, with rules against invented or upgraded claims; a cheaper model scores and a stronger one writes.
- **Guardrails:** schema-validated LLM output, 7-day dedupe of the same job, a daily send cap, and reply detection that stops follow-ups.
- **Human in the loop:** nothing is sent without approval; job-site applications are never submitted automatically.
- **Web app:** review queue, pay and site filters, reply drafting, and a market view of the skills job posts ask for.
- **Tested:** pytest with a fake LLM and a fake SMTP server.

**Tech stack:** Python · FastAPI · SQLite · Claude (Haiku + Sonnet via the claude CLI) · Gmail SMTP/IMAP · MongoDB Atlas sync · vanilla JS · pytest · uv

## Part of a series

Five projects, each building on the last, from a single LLM call to a product:

| # | Project | What it adds |
|---|---|---|
| 1 | [llm-conversation-summarizer](https://github.com/amitchaudhary8220/llm-conversation-summarizer) | Structured summaries from a local LLM, with evals |
| 2 | [tool-calling-receptionist-agent](https://github.com/amitchaudhary8220/tool-calling-receptionist-agent) | An LLM agent that calls tools, built from scratch |
| 3 | [tina-voice-agent](https://github.com/amitchaudhary8220/tina-voice-agent) | A real-time voice agent (STT → LLM → TTS) on a Mac, English + Hindi |
| 4 | [tina-phone-line](https://github.com/amitchaudhary8220/tina-phone-line) | That voice agent on a real phone line (Pipecat) + an offline Android app |
| 5 | **ai-job-search-agent** (this repo) | An agent that finds hiring posts and drafts tailored applications |

---

## Project notes

_The detailed write-up from building it: setup, each step, and what I learned._

### 05 · Job Outreach

Hiring posts (LinkedIn and X, plus YC, Wellfound, Cutshort and Hacker News) → a personalized email to the HR who posted
it → sent from your Gmail with the right resume.
Claude does the reading and writing on your Claude subscription; you approve before anything is sent.

```
01:00  night job     Claude (claude CLI + your Brave extension) searches LinkedIn, then X, read-only
                     (one run per site, with your logins; searches in searches.txt and searches_x.txt.
                      Reddit is written too but off: the Claude browser extension refuses reddit.com)
                     -> keeps posts with an HR email -> the app scores each one against profile.md,
                        drops duplicates and scams, picks a resume, and writes the email
           (only between 00:00 and 05:00; a failed run retries every 20 min inside that window;
            the full list is refreshed in data/leads.csv: company, designation, HR email, status...)
       then  job boards    YC Work at a Startup, Wellfound and Hacker News "Who is hiring?" (public pages, no
                     login, no Claude for the reading): India or open-to-India remote backend/full-stack/AI roles.
                     A post with an email gets an email; one without gets a short "why I fit" note
                     (opener, 2-3 proof points matched to the post, location) to paste in the site's
                     application form (the app never applies for you). Its format: prompts/note_template.md
morning  you         open http://job-outreach.localhost, edit / approve / skip (2 minutes)
09:00  send job      sends what you approved: Gmail, resume attached, 300 a day max (Gmail allows about 500)
+5 days              no reply? a short follow-up in the same thread (also approved by you)
```

## One-time setup

1. `make setup`, then fill in `.env` (`.env.example` explains every line).
2. **Gmail App Password**: Google Account → Security → 2-Step Verification → App passwords → create one,
   paste it as `GMAIL_APP_PASSWORD` in `.env`. Never your real Google password.
3. Copy `profile.example.md` to `profile.md` and fill it in: it is the **only** source of facts for your emails.
   `profile.md` stays on your machine (it is in `.gitignore`), so your CTC and other details never reach GitHub.
   Pay figures for negotiating go in `.env`: `CTC_FLOOR_LPA` (never ask below) and `CTC_WALKAWAY_LPA`.
4. `make run`, open http://job-outreach.localhost, and under **Resumes** add your other versions (GenAI, Backend,
   Full-stack...) with a "use for" line each.
5. Try it in dry run (`DRY_RUN=true`, the default): emails are written to `data/outbox/*.eml` (double-click to
   open in Mail) and nothing is sent. When the drafts look right, set `DRY_RUN=false` and restart.
6. Daily schedule: `make schedule`. For the night run Brave must be open and signed in to LinkedIn, and the
   Mac plugged in with the lid open. To wake it on time, run the `sudo pmset ...` line that `make schedule` prints.

## Safety rails

- The collecting Claude may only use the browser tools: it cannot run commands, write files or send anything.
  It only reads: no likes, comments, connects, messages or Easy Apply. It stops at a captcha or security check.
- The HR email must appear in the post text: the app checks this in code, it never trusts a guessed address.
- One email per HR address per 30 days, one follow-up per lead, 15 emails a day, 20-30 s between sends.
- Each email is claimed in the database before it is sent, so the 09:00 job and the Send button can't
  both send it.
- `AUTO_APPROVE_MIN_FIT=0` (default): you approve every email. Set it to 9 to let strong, clean matches go
  out without you, once you trust the drafts.

## The page

- Tabs: **To review** (drafts), **Approved** (waiting for 09:00), **Apply on site** (job-board posts with no
  email: open the job, paste the note, click Mark applied), **History**, **Skipped**, **All**. The open tab is
  in the URL (`/#history`), so a refresh keeps it; with no tab in the URL it opens where the work is.
- **History** lists every email that really went out (a dry run's .eml files don't count): date, company, role,
  who it went to, first email or follow-up, which resume, and what happened after (waiting with the follow-up
  date, followed up, replied, bounced). Click a row to read the email; the search box filters by company,
  role, name or address.
- **Sources** (right column): every site the app reads, whether it sends an email or needs you to apply on the
  site, and how many jobs each gave, were emailed or applied to; plus the sites looked at and not added, and why.
  **Job boards** reads YC, Wellfound, Cutshort and Hacker News now instead of waiting for the night.
- Under the buttons: when the last LinkedIn collect ran and what it found (kept in `data/last_collect.json`,
  so it survives a refresh, a restart and the night job).

## CSV

- **Out:** `data/leads.csv` is rewritten after every night run; the page has **Download CSV**; `make export`.
  Columns: added, company, designation, hr_name, hr_email, location, experience, fit_score, status, first_sent_at...
- **In:** `uv run outreach-cli import my-list.csv` takes any CSV with an email column (it understands
  Company / Company Name, Designation / Role / Title, Email / HR Email, Name, Location, Link, Description).
  Rows go through the same checks (duplicates, valid email), then **Write emails** → approve → send.

## MongoDB Atlas

The app works from a local SQLite file (`data/outreach.db`), so the night job never depends on the network.
With `MONGODB_URI` set in `.env`, every night run (and `make sync`) copies `leads`, `emails` and the resume
list (labels only) into the Atlas database `job_outreach`. Resume PDFs stay on this Mac.

## Commands

From any terminal, after `make install-command` once:

```
job-outreach            start the page in the background and open it (same as: job-outreach start)
job-outreach stop       stop the page; the 01:00 and 09:00 jobs stay scheduled
job-outreach restart    after changing .env
job-outreach status     page up?  nightly jobs on?  leads in each tab
job-outreach logs       follow the page's log
job-outreach schedule on|off|status
job-outreach boards                 read YC, Wellfound, Cutshort and Hacker News now
job-outreach collect --sites x                  read only some of the logged-in sites
job-outreach collect --range 24h     anything else goes to outreach-cli
```

In the browser, type `job-outreach.localhost` once; after that, typing `job-outreach` autocompletes it.
(Any `*.localhost` name points at this Mac. The page also listens on port 80 for this, on every network, as macOS
requires without sudo; it refuses every request that is not from this Mac or not for its own names. FRIENDLY_PORT=0 turns it off.)

The page runs under launchd (`data/local.job-outreach.app.plist`, log `data/logs/app.log`): closing the terminal
does not stop it, and launchd restarts it if it crashes. It does not start by itself after a Mac restart.

Inside the project folder, `make help` lists them all: `run`, `collect`, `night`, `send`, `status`, `schedule`, `unschedule`, `test`.

## How it is built

| File | What it does |
| --- | --- |
| `src/outreach/collector.py` | runs `claude -p --chrome` with only the browser tools, imports the JSON it returns |
| `src/outreach/llm.py` | the two LLM jobs (read a post, write an email); Claude CLI or Inception |
| `src/outreach/pipeline.py` | every flow: add leads, draft, approve, send, replies, follow-ups |
| `src/outreach/mailer.py` | Gmail SMTP (send) and IMAP (replies, bounces) |
| `src/outreach/db.py` | SQLite: `resumes`, `leads`, `emails` |
| `src/outreach/app.py` + `static/index.html` | FastAPI + the review page |
| `prompts/linkedin_collect.md`, `searches.txt` | what the collector is told and what it searches |
| `scripts/schedule.sh` | the launchd jobs |
