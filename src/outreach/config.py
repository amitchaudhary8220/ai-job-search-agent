"""All settings come from .env (Python's version of process.env + the dotenv package).

load_dotenv() does NOT overwrite variables that already exist, so INCEPTION_API_KEY
from ~/.zshrc wins over a missing line in .env.

`settings` is one shared object: other modules read settings.x when they need it, and tests
can swap a value with monkeypatch.setattr(settings, "x", ...).
"""

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]  # .../05-job-outreach
load_dotenv(ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _int(name: str, default: int) -> int:
    return int(_env(name, str(default)) or default)


def _flag(name: str, default: bool) -> bool:
    return _env(name, str(default)).lower() in ("1", "true", "yes", "on")


def _path(name: str, default: str) -> Path:
    p = Path(os.path.expanduser(_env(name, default)))
    return p if p.is_absolute() else ROOT / p


@dataclass
class Settings:
    # LLM. "claude" = the claude CLI on your subscription (default). "inception" = Mercury API, like projects 1-4.
    llm_backend: str = field(default_factory=lambda: _env("LLM_BACKEND", "claude").lower())
    claude_model: str = field(default_factory=lambda: _env("CLAUDE_MODEL", "sonnet"))   # writing + reading LinkedIn
    score_model: str = field(default_factory=lambda: _env("SCORE_MODEL", "haiku"))      # scoring a post: cheap is enough
    # Pay figures stay in .env (private), not in the code: 0 = not set
    ctc_floor_lpa: float = field(default_factory=lambda: float(_env("CTC_FLOOR_LPA", "0")))        # never ask below this
    ctc_walkaway_lpa: float = field(default_factory=lambda: float(_env("CTC_WALKAWAY_LPA", "0")))  # lowest you'd accept, for a strong role
    ctc_default_range: str = field(default_factory=lambda: _env("CTC_DEFAULT_RANGE", ""))            # "24-28": when nothing is known
    ctc_range_width: float = field(default_factory=lambda: float(_env("CTC_RANGE_WIDTH", "4")))     # a tight range, not "25-50"
    claude_effort: str = field(default_factory=lambda: _env("OUTREACH_EFFORT", "medium"))  # low/medium/high, every call
    claude_bin: str = field(default_factory=lambda: _env("CLAUDE_BIN") or shutil.which("claude") or "claude")
    inception_api_key: str = field(default_factory=lambda: _env("INCEPTION_API_KEY"))
    model: str = field(default_factory=lambda: _env("INCEPTION_MODEL", "mercury-2.5"))

    # Who the email is from (the signature is built from these, never written by the LLM)
    sender_name: str = field(default_factory=lambda: _env("SENDER_NAME"))
    sender_phone: str = field(default_factory=lambda: _env("SENDER_PHONE"))
    sender_linkedin: str = field(default_factory=lambda: _env("SENDER_LINKEDIN"))
    # Learning log: today's Claude Code sessions are read from here (your own messages only)
    # Learning log batches: the day batch (for an X post at 18:00) and the night batch (posts next morning)
    learn_day_at: str = field(default_factory=lambda: _env("LEARN_DAY_AT") or "17:30")
    learn_night_at: str = field(default_factory=lambda: _env("LEARN_NIGHT_AT") or "06:30")
    claude_projects_dir: Path = field(default_factory=lambda: Path(_env("CLAUDE_PROJECTS_DIR") or Path.home() / ".claude" / "projects"))

    # Gmail: an App Password (Google Account > Security > App passwords), never your real password
    gmail_address: str = field(default_factory=lambda: _env("GMAIL_ADDRESS"))
    gmail_app_password: str = field(default_factory=lambda: _env("GMAIL_APP_PASSWORD").replace(" ", ""))

    resume_path: Path = field(default_factory=lambda: _path("RESUME_PATH", "resume.pdf"))  # the first resume
    resume_label: str = field(default_factory=lambda: _env("RESUME_LABEL", "Main"))
    resume_use_for: str = field(default_factory=lambda: _env("RESUME_USE_FOR", "any role"))
    profile_path: Path = field(default_factory=lambda: _path("PROFILE_PATH", "profile.md"))
    db_path: Path = field(default_factory=lambda: _path("DB_PATH", "data/outreach.db"))
    outbox_dir: Path = field(default_factory=lambda: _path("OUTBOX_DIR", "data/outbox"))

    # What the LinkedIn collector looks for (the searches themselves are in searches.txt)
    target_roles: str = field(default_factory=lambda: _env(
        "TARGET_ROLES", "Backend engineer roles in any stack (Node.js, Python, Java / Spring Boot, Go...), AI / GenAI / LLM"
                        " engineer roles, AI / ML engineer roles (applied ML, LLM fine-tuning), or backend-heavy full-stack roles; about 2-6 years of experience; India or remote"))
    collect_max_posts: int = field(default_factory=lambda: _int("COLLECT_MAX_POSTS", 25))
    # The sites Claude reads in your Brave with your logins, in this order (collector.py): linkedin, x
    # (reddit is written too, but the Claude browser extension is not allowed on reddit.com, so it is off)
    browser_sites: str = field(default_factory=lambda: _env("BROWSER_SITES", "linkedin"))
    # A site read with Claude in the last N hours is not read again (it would only spend tokens on posts
    # already seen). 0 turns this off. "Read anyway" on the page, or --force, skips the check.
    collect_min_gap_hours: int = field(default_factory=lambda: _int("COLLECT_MIN_GAP_HOURS", 12))
    collect_manual_gap_hours: int = field(default_factory=lambda: _int("COLLECT_MANUAL_GAP_HOURS", 1))  # Collect button
    # The scheduled night job only runs inside this window (your Claude plan is idle then).
    # A run that fails (Brave closed, network) is retried every NIGHT_RETRY_MINUTES while still inside it.
    night_window: str = field(default_factory=lambda: _env("NIGHT_WINDOW", "00:00-05:00"))
    night_retry_minutes: int = field(default_factory=lambda: _int("NIGHT_RETRY_MINUTES", 20))
    night_attempts: int = field(default_factory=lambda: _int("NIGHT_ATTEMPTS", 3))
    # If your Claude usage limit is used up when the night job runs, it waits until this time and tries once more.
    night_limit_retry_at: str = field(default_factory=lambda: _env("NIGHT_LIMIT_RETRY_AT", "03:00"))
    # Port 80 too, so the page opens as http://job-outreach.localhost with no port to remember. 0 = off.
    friendly_port: int = field(default_factory=lambda: _int("FRIENDLY_PORT", 80))

    # MongoDB Atlas: a cloud copy of leads / emails / resume list (the PDFs stay on the Mac). Empty = off.
    mongodb_uri: str = field(default_factory=lambda: _env("MONGODB_URI"))
    mongodb_db: str = field(default_factory=lambda: _env("MONGODB_DB", "job_outreach"))

    # Safety rails
    dry_run: bool = field(default_factory=lambda: _flag("DRY_RUN", True))           # true = write .eml files, send nothing
    daily_limit: int = field(default_factory=lambda: _int("DAILY_LIMIT", 300))      # emails per day, first + follow-ups; 0 = no cap
    send_gap_seconds: int = field(default_factory=lambda: _int("SEND_GAP_SECONDS", 20))
    followup_days: int = field(default_factory=lambda: _int("FOLLOWUP_DAYS", 5))
    same_hr_cooldown_days: int = field(default_factory=lambda: _int("SAME_HR_COOLDOWN_DAYS", 30))
    # The same company + role (even from another recruiter or a new post link) is applied to once in this many days
    # Job boards read by the night job besides LinkedIn (boards.py): yc, wellfound, cutshort, hn
    boards: str = field(default_factory=lambda: _env("BOARDS", "yc,wellfound,cutshort,hn"))
    boards_max_new: int = field(default_factory=lambda: _int("BOARDS_MAX_NEW", 40))       # new posts per board per run
    boards_pages: int = field(default_factory=lambda: _int("BOARDS_PAGES", 3))            # Wellfound list pages per role
    boards_max_age_days: int = field(default_factory=lambda: _int("BOARDS_MAX_AGE_DAYS", 14))
    boards_pause_seconds: float = 2.0                                                        # between requests to a site
    # Subject: "Application: <role> | <name>, <tagline>"
    subject_tagline: str = field(default_factory=lambda: _env("SUBJECT_TAGLINE", "3+ yrs Backend & GenAI"))
    same_job_cooldown_days: int = field(default_factory=lambda: _int("SAME_JOB_COOLDOWN_DAYS", 7))
    min_fit_score: int = field(default_factory=lambda: _int("MIN_FIT_SCORE", 6))    # "Draft all" skips weaker matches
    # 0 = off (you approve every email). 9 = drafts for posts scored 9-10 with no red flags are approved automatically.
    auto_approve_min_fit: int = field(default_factory=lambda: _int("AUTO_APPROVE_MIN_FIT", 0))

    # Mail servers (overridable so tests can point at a local fake server)
    smtp_host: str = field(default_factory=lambda: _env("SMTP_HOST", "smtp.gmail.com"))
    smtp_port: int = field(default_factory=lambda: _int("SMTP_PORT", 465))
    smtp_ssl: bool = field(default_factory=lambda: _flag("SMTP_SSL", True))
    imap_host: str = field(default_factory=lambda: _env("IMAP_HOST", "imap.gmail.com"))

    @property
    def gmail_ready(self) -> bool:
        return bool(self.gmail_address and self.gmail_app_password)


settings = Settings()
