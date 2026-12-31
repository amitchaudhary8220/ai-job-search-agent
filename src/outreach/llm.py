"""The two LLM jobs: read a hiring post (extract + score), and write the first email.

Two backends, picked with LLM_BACKEND in .env:
  claude     (default) runs the `claude` CLI in headless mode, so it uses your Claude subscription.
             No tools, no MCP servers, a JSON schema: Claude can only answer, never act.
  inception  Mercury through the OpenAI SDK, like projects 1-4 (needs INCEPTION_API_KEY).

The LLM never decides facts on its own:
  - the HR email must literally appear in the post (checked in code, not trusted to the model),
  - the email may only use facts from profile.md, and the signature is added by code.
"""

import json
import re
import subprocess
import tempfile

from pydantic import BaseModel, ValidationError, field_validator

from .config import settings

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
SIGNOFF_RE = re.compile(r"^((best|kind|warm|warmest)\s+)?(regards|wishes)\b|^(thanks|thank you|sincerely|cheers)[,!.]?$",
                        re.I)

_client = None


# Where a post was found, as the drafting prompt names it
SOURCE_NAMES = {"linkedin": "LinkedIn", "x": "X (Twitter)", "reddit": "Reddit", "hn": "Hacker News",
                "yc": "YC Work at a Startup", "wellfound": "Wellfound", "cutshort": "Cutshort"}

def client():
    """The OpenAI-SDK client for Inception (only built if you use that backend)."""
    global _client
    if _client is None:
        from openai import OpenAI
        _client = OpenAI(base_url="https://api.inceptionlabs.ai/v1", api_key=settings.inception_api_key,
                         timeout=60)
    return _client


def profile_text() -> str:
    """profile.md without <!-- comments --> (the comments are notes to you, not facts).
    profile.md is private (not in git): a fresh clone falls back to profile.example.md until you copy it."""
    path = settings.profile_path
    if not path.is_file() and (example := path.with_name("profile.example.md")).is_file():
        path = example
    return re.sub(r"<!--.*?-->", "", path.read_text(), flags=re.S).strip()


# ---------- shapes the LLM must return ----------

class PostAnalysis(BaseModel):
    company: str | None = None
    role: str | None = None
    hr_name: str | None = None
    hr_email: str | None = None
    location: str | None = None
    experience: str | None = None
    fit_score: int = 0
    fit_reason: str = ""
    red_flags: list[str] = []
    looks_like_scam: bool = False
    resume: str | None = None  # label of the resume that fits this job best

    @field_validator("fit_score", mode="before")
    @classmethod
    def clamp(cls, v):
        try:
            return max(0, min(10, int(v)))
        except (TypeError, ValueError):
            return 0


class EmailDraft(BaseModel):
    subject: str
    body: str


def ask_json(system: str, user: str, shape: type[BaseModel], temperature: float = 0.2,
             model: str | None = None) -> BaseModel:
    """Ask for JSON in `shape`, validated with pydantic. Tries up to 3 times.
    model: a cheaper Claude model for simple jobs (scoring); writing uses CLAUDE_MODEL."""
    last_error = None
    for _ in range(3):
        try:
            if settings.llm_backend == "claude":
                return _ask_claude(system, user, shape, temperature, model)
            return _ask_inception(system, user, shape, temperature)
        except (ValidationError, ValueError) as e:
            last_error = e
    raise ValueError(f"the LLM did not return a valid {shape.__name__}: {last_error}")


def _ask_claude(system: str, user: str, shape: type[BaseModel], temperature: float,
                model: str | None = None, tools: str = "") -> BaseModel:
    # tools: "" = none (read and answer only); "WebSearch,WebFetch" = may look things up on the web, nothing else
    tool_args = (["--tools", tools, "--allowedTools", tools, "--permission-mode", "dontAsk"] if tools
                 else ["--tools", ""])
    cmd = [settings.claude_bin, "-p", "--model", model or settings.claude_model,
           *(["--effort", settings.claude_effort] if settings.claude_effort else []),
           "--system-prompt", system,
           *tool_args,
           "--strict-mcp-config",         # no MCP servers (no Chrome, no Drive...)
           "--disable-slash-commands", "--no-session-persistence",
           "--output-format", "json", "--json-schema", json.dumps(shape.model_json_schema())]
    # Run from an empty folder so no project CLAUDE.md gets mixed into the prompt.
    done = subprocess.run(cmd, input=user, capture_output=True, text=True, timeout=420 if tools else 240,
                          cwd=tempfile.gettempdir())
    try:
        out = json.loads(done.stdout)
    except json.JSONDecodeError:
        raise ValueError(f"claude CLI failed (exit {done.returncode}): {(done.stderr or done.stdout)[:300]}")
    if out.get("is_error"):
        raise ValueError(f"claude CLI error: {str(out.get('result'))[:300]}")
    data = out.get("structured_output")
    return shape.model_validate(data) if data is not None else _parse(out.get("result") or "", shape)


def _ask_inception(system: str, user: str, shape: type[BaseModel], temperature: float) -> BaseModel:
    from openai import BadRequestError
    params = {"model": settings.model, "temperature": temperature, "max_tokens": 1200,
              "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
              "response_format": {"type": "json_schema",
                                  "json_schema": {"name": shape.__name__, "schema": shape.model_json_schema()}}}
    try:
        text = client().chat.completions.create(**params).choices[0].message.content or ""
    except BadRequestError:  # this model refuses schemas: ask for plain JSON instead
        params.pop("response_format")
        text = client().chat.completions.create(**params).choices[0].message.content or ""
    return _parse(text, shape)


def _parse(text: str, shape: type[BaseModel]) -> BaseModel:
    match = re.search(r"\{.*\}", text, re.S)
    return shape.model_validate_json(match.group(0) if match else text)


# ---------- job 1: read a post ----------

def emails_in(text: str) -> list[str]:
    return list(dict.fromkeys(e.rstrip(".") for e in EMAIL_RE.findall(text or "")))


def pick_email(candidate: str | None, text: str) -> str | None:
    """The email to use must be one that is really in the post. One email in the post = that one."""
    found = {e.lower(): e for e in emails_in(text)}
    if candidate and candidate.strip().lower() in found:
        return found[candidate.strip().lower()]
    return next(iter(found.values())) if len(found) == 1 else None


# Every email, note and reply a person reads. From recruiter and writing advice: specific beats generic, short beats
# long, and stock AI phrasing gets a message skipped (it reads as a bulk send).
HUMAN_VOICE = """
Write it the way a capable engineer types a quick, careful email to a person, not the way an AI writes:
- Specific to this one message: their company, their role, their words. A sentence that could go to anyone goes.
- Plain words and contractions where natural ("I'm", "I've"). Short sentences, varied in length. One idea each.
- Never these: "I hope this email finds you well", "I am writing to", "I wanted to reach out", "I came across your
  esteemed", "esteemed", "kindly revert", "do the needful", "please find attached herewith", "moreover",
  "furthermore", "additionally", "delve", "leverage", "utilize", "seamless", "robust", "cutting-edge", "dynamic",
  "synergy", "passionate", "excited", "thrilled", "exciting opportunity", "perfect fit", "I believe I would be a
  great asset", "look forward to hearing from you at your earliest convenience".
- No em dashes, no semicolons, no exclamation marks, no emojis, no bold, no lists of exactly three adjectives.
- No flattery of the company and no restating their post back to them. Numbers stay exactly as the facts give them.
- Read it once as the recruiter: if a line sounds like a template, rewrite it plainer.
"""


ANALYZE_SYSTEM = """You screen LinkedIn hiring posts for one job seeker.

The job seeker:
{profile}

Read the post and return JSON with:
- company: the hiring company (the consultancy's name if the client is not named)
- role: the job title in the post that best fits the job seeker, short
- hr_name: the person to write to, if the post names them (often the post's author), else null
- hr_email: where to send the application. It MUST be one of these, copied exactly: {emails}. null if none fits.
- location, experience: as written in the post, e.g. "Bengaluru / Remote", "3-6 years"; null if not given
- fit_score: 0-10. Judge mainly the KIND of role, not the exact framework: the job seeker wants backend roles in any
  stack, AI / GenAI / LLM engineer roles, applied AI / ML engineer roles, and backend-heavy full-stack roles. Backend and
  AI skills carry over between stacks.
  8-10 = one of those roles, and the stack and years match.
  6-7 = one of those roles with a different or partly different stack (Java / Spring Boot, Go, .NET, Django, Ruby...)
        or asking up to about 2 years more than the job seeker has; or an applied AI / ML engineer role that mixes
        LLM work with some PyTorch, transformers or fine-tuning (the job seeker is learning these). Still a match.
  3-5 = close but not quite: pure DevOps / SRE / data engineering, ML research or ML roles needing years of model-training experience, frontend-heavy
        full-stack, or 3+ years more than the job seeker has.
  0-2 = not those kinds of roles (frontend only, mobile, QA, security, sales, design, hardware) or not a software job.
- fit_reason: one short sentence written to the job seeker as "you" (e.g. "Backend role; they use Spring Boot and you work in Node.js, but your platform and database work carries over.")
- red_flags: short phrases, [] if none. Flag: asks for a fee or payment; contact only by WhatsApp/Telegram; years far from the job seeker's; the post seems older than 3 weeks; a personal email domain for a large company.
- looks_like_scam: true only if the post asks for money or is clearly not a real job
- resume: which of the job seeker's resumes fits this job best. Copy one label exactly from: {resumes}

Never invent anything that is not in the post."""


def describe_resumes(resumes: list[dict]) -> str:
    return "; ".join(f'"{r["label"]}" (use for: {r["use_for"] or "any role"})' for r in resumes) or "[] (use null)"


def analyze_post(text: str, resumes: list[dict], posted: str | None = None) -> PostAnalysis:
    emails = emails_in(text)
    system = ANALYZE_SYSTEM.format(profile=profile_text(), emails=emails or "[] (there is no email: use null)",
                                   resumes=describe_resumes(resumes))
    age = f"LinkedIn shows it was posted {posted} ago.\n\n" if posted else ""
    result = ask_json(system, f"{age}The post:\n\n{text}", PostAnalysis, model=settings.score_model)
    result.hr_email = pick_email(result.hr_email, text)
    labels = {r["label"].lower(): r["label"] for r in resumes}
    result.resume = labels.get((result.resume or "").strip().lower())  # an unknown label = use the default
    return result


SHARED_INBOX_RE = re.compile(r"^(hr|jobs?|careers?|hiring|talent|recruit\w*|resumes?|cvs?|apply|people|team|info|ta)([._-]|$)", re.I)


def name_fits_email(name: str | None, email: str | None) -> bool:
    """Greet the post's author by name only if the email reaches them: their own address, or a shared inbox.
    "Hi Pranav" sent to upasana@company.com would be wrong."""
    if not name or not email:
        return False
    local = email.split("@")[0].lower()
    first = re.sub(r"[^a-z]", "", name.split()[0].lower())
    return bool(first and first in local) or bool(SHARED_INBOX_RE.match(local))


# ---------- job 2: write the first email ----------

DRAFT_SYSTEM = """You write the first email from a job seeker to the recruiter who posted a hiring post.
Recruiters skim dozens of these a day: the email must be crisp, specific and easy to answer.

The job seeker (the ONLY facts you may use about them):
{profile}

Every email is the same short base, plus only the add-ons this particular job asks for.

The base (keep its sentences; fill every <...> part and remove the angle brackets):
{template}

The add-on menu (each line: the areas a post must ask for, then the facts to use):
{addons}

How to fill it:
- Greeting: "Hi <first name>," when the recruiter's name is known. If it is unknown but the email address
  is plainly one person's first name (upasana@..., rahul.k@...), use that name. Otherwise "Hi,".
- First sentence: <role> short and natural (drop long bracketed skill lists). For a recruiter hiring for a
  client: "for the <role> role for your <what the post says the client does> client", never the raw
  "(for an unnamed client)" or "at your client". If the job was not found on LinkedIn, write
  "I came across the <role> opening at <company>." instead.
- <GENAI LINE>: never skip the AI side. If the job does not ask for AI / LLM / GenAI work, write the one GenAI fact from the profile
  that best fits this company or post, starting "On the GenAI side, I": the Jira assistant (LLM tool calling over
  ~20 APIs) for SaaS, internal tools or workflow products; the RAG document Q&A for documents, search, knowledge or
  content products; the receptionist agent (a tool-calling LLM agent) for customer support, voice or bookings;
  the summarizer with LLM evals for data, analytics or quality work. One sentence, at most 22 words, no tool list.
  If nothing fits better, write exactly "I also build GenAI features with LLM tool calling and RAG."
  If the job does ask for AI, delete it: the GenAI add-ons say more.
- <ADD-ONS>: what the post stresses most, matched to the menu: at most 2 add-ons, best match first, ONE sentence
  each that a reader understands on its own: what the thing is in plain words, what you did, then the result as
  before -> after ("I built the platform's streamed export pipeline, which cut 1.1M-row exports from 10-15 minutes
  to about 2.5."). Never a bare number with no context, and never "X went from ... where ..." phrasing. Name a tool only when the post names it (an AI job naming
  LangChain or RAG keeps those); no bracketed implementation details like "(MongoDB aggregation cursor to
  Google Cloud Storage)". E.g. "I built ..." or "On the GenAI side, I ...". An AI / LLM job gets the GenAI
  and RAG ones; a plain backend job gets none of them. If nothing on the menu matches, delete the paragraph.
  Never repeat a fact the base already states. {resume_focus}
- <FACTS>: "Based in Noida" plus, when the post's city is one the profile is open to (and not Noida),
  ", open to <that city>", or ", open to remote" for a remote job; then "." If the profile states a
  notice period, add " Notice period: <it>."
  If the post asks for expected CTC / salary expectations / ECTC, add "Expected CTC: <range>." with exactly the
  "Expected CTC to state" range given in the message (already worked out: never widen or change it). Never mention
  salary when the post does not ask. If the post asks for the current CTC, add "Current CTC: <the profile's>."
  Never state the current CTC when the post does not ask for it, nothing else.
- Never write filler: "I'm writing to express my interest", "I would appreciate the opportunity",
  "particularly interests me", "passionate", "excited", "perfect fit", compliments about the company.
- Never list basics every backend developer has, even when the post asks for them: OAuth, JWT, REST APIs,
  authentication, API security, Git/GitHub, HTML/CSS, Postman, Agile, clean code, debugging.
- Never claim a skill, number, title or fact that is not in the profile or the menu, and never upgrade a
  fact with a stronger verb (led, rebuilt, redesigned, designed the platform, architected, spearheaded).
  If the post asks for something the profile lacks, leave it out.
  Skills the profile marks as "currently learning" may only be written as learning ("I'm currently learning PyTorch and
  model fine-tuning"), at most once, and only when the post asks for them: never as experience.
- If the job's main stack is one the profile does not list (Spring Boot, Go, .NET, Django...), never claim it and
  never apologise for it: lead with the backend work that carries over (the platform at scale, databases, background
  jobs). If the profile lists the language at a basic level (e.g. "Java (core)"), you may add "I also know core Java."
  Nothing stronger.
- 70-110 words: every sentence must earn its place. Plain text, no markdown, short paragraphs as in the base. Do NOT write a sign-off or
  signature: it is added automatically. End on the resume line: no closing question, no call request.

""" + HUMAN_VOICE.replace("{", "{{").replace("}", "}}") + """
Return JSON: {{"body": "..."}}"""


class EmailBody(BaseModel):
    body: str

    @field_validator("body")
    @classmethod
    def _unwrap(cls, v: str) -> str:
        """Now and then the model puts the whole JSON inside "body" ('{"body": "Hi ..."}'): take the text out."""
        t = v.strip()
        for _ in range(2):
            if not (t.startswith("{") and '"body"' in t[:20]):
                break
            try:
                t = str(json.loads(t)["body"]).strip()
            except (ValueError, KeyError, TypeError):
                m = re.match(r'\{\s*"body"\s*:\s*"(.*)"\s*\}\s*$', t, re.S)
                if not m:
                    break
                t = m.group(1).encode().decode("unicode_escape", errors="ignore").strip()
        return t


NOTE_SYSTEM = """You write the note a job seeker pastes into a job site's application form (Wellfound, YC Work at
a Startup, a company careers page). It is NOT an email: the site already shows their name, resume and links.
The note answers one question for the founder or hiring manager: why is this person a strong fit for THIS job?
They skim it in seconds, so it is a short opener and 2-3 proof points mapped to what the post asks for.

The job seeker (the ONLY facts you may use about them):
{profile}

The format (keep the opener's wording; fill every <...> part and remove the angle brackets):
{template}

Proof points to choose from (each line: the areas a post must ask for, then the facts to use):
{addons}

How to fill it:
- Read the post first and list what it stresses most (the role's core work, then named skills). Each bullet
  answers one of those needs, most important first, in the post's own words before the colon (1-4 words:
  "High-scale APIs:", "Background jobs:", "LLM agents:", "Data pipelines:").
- After the colon, ONE short sentence starting with a capital letter: what was built and its number. Use facts
  from the profile or the proof-point list; every bullet a different fact. Name a tool only when the post names
  it. No bracketed implementation details. A job about AI / LLMs (or at a company whose product is AI) gets the
  GenAI and RAG facts as bullets; a plain backend job gets backend bullets only.
- <GENAI LINE>: never skip the AI side. If no bullet is about GenAI, write the one GenAI fact from the profile
  that best fits this company or post, starting "On the GenAI side, I": the Jira assistant (LLM tool calling over
  ~20 APIs) for SaaS, internal tools or workflow products; the RAG document Q&A for documents, search, knowledge or
  content products; the receptionist agent (a tool-calling LLM agent) for customer support, voice or bookings;
  the summarizer with LLM evals for data, analytics or quality work. One sentence, at most 22 words, no tool list.
  If nothing fits better, write exactly "I also build GenAI features with LLM tool calling and RAG."
  Otherwise delete it.
- 2 bullets, or 3 when the post clearly asks for a third area the profile covers. Never pad.
- If the job's main stack is one the profile does not list (Spring Boot, Go, .NET, Django...), never claim it and
  never apologise for it: the bullets carry the backend work that transfers (the platform at scale, databases,
  background jobs). If the profile lists the language at a basic level (e.g. "Java (core)"), you may start
  <FACTS> with "I also know core Java." Nothing stronger.
- <FACTS>: "Based in Noida" plus, when the post's city is one the profile is open to (and not Noida),
  ", open to <that city>", or ", open to remote" for a remote job; then ". " If the profile states a notice
  period, add "Notice period: <it>."
  If the post asks for expected CTC / salary expectations / ECTC, add "Expected CTC: <range>." with exactly the
  "Expected CTC to state" range given in the message (already worked out: never widen or change it). Never mention
  salary when the post does not ask. If the post asks for the current CTC, add "Current CTC: <the profile's>."
  Never state the current CTC when the post does not ask for it, nothing else.
- No greeting, no "I came across", no "my resume is attached", no call or meeting ask, no sign-off, no name.
- Never write filler: "passionate", "excited", "perfect fit", "I believe", "I would love", compliments about
  the company.
- Never list basics every backend developer has: OAuth, JWT, REST APIs, authentication, Git/GitHub, HTML/CSS,
  Postman, Agile, clean code, debugging.
- Never claim a skill, number, title or fact that is not in the profile or the proof-point list, and never upgrade
  a fact with a stronger verb than the profile uses (led, rebuilt, redesigned, spearheaded). If the post asks for
  something the profile lacks, leave it out.
  Skills the profile marks as "currently learning" may only be written as learning ("I'm currently learning PyTorch and
  model fine-tuning"), at most once, and only when the post asks for them: never as experience.
- 50-100 words. Plain text: the bullets start with "- ", no other markdown.

""" + HUMAN_VOICE.replace("{", "{{").replace("}", "}}") + """
Return JSON: {{"body": "..."}}"""


def _prompt_file(name: str) -> str:
    """A file from prompts/, without its <!-- comments -->: the parts you can edit without touching code."""
    path = settings.profile_path.parent / "prompts" / name
    return re.sub(r"<!--.*?-->", "", path.read_text(), flags=re.S).strip()


def email_template() -> str:
    return _prompt_file("email_template.md")


def email_addons() -> str:
    return _prompt_file("email_addons.md")


def note_template() -> str:
    return _prompt_file("note_template.md")


def subject_for(lead: dict) -> str:
    """"Application: <role> | <name>, <tagline>": recruiters filter by role, name and experience at a glance."""
    role = " ".join((lead.get("role") or "Backend Engineer").split())
    if len(role) > 45:  # "Full Stack Developer (React.js, Redux, Node.js)" -> "Full Stack Developer"
        role = re.sub(r"\s*\([^)]*\)", "", role).strip() or role
    tagline = f", {settings.subject_tagline}" if settings.subject_tagline else ""
    return f"Application: {role[:60]} | {settings.sender_name}{tagline}"[:150]


def signature(short: bool = False) -> str:
    """Same layout as your own emails: "Best regards," + name, then phone and LinkedIn on their own lines.
    short: only "Best regards," + name, for mail in a thread they already have (follow-ups, answers to their reply)."""
    parts = ["Best regards,\n" + settings.sender_name] + ([] if short else
                                                          [x for x in (settings.sender_phone, settings.sender_linkedin) if x])
    return "\n\n".join(parts)


def strip_signoff(body: str) -> str:
    """Drop a sign-off paragraph the model added anyway, so the signature never appears twice."""
    paragraphs = [p for p in re.split(r"\n\s*\n", body.strip()) if p.strip()]
    while paragraphs and SIGNOFF_RE.match(paragraphs[-1].strip().splitlines()[0].strip()):
        paragraphs.pop()
    return "\n\n".join(paragraphs)


def _ctc_for(lead: dict) -> str:
    """The tight expected-CTC range for this job (from the post's own pay, else your default): see expected_ctc."""
    from .pipeline import expected_ctc  # here, not at the top: pipeline imports this module
    return expected_ctc(lead.get("post_text") or "", None)["range"]


def draft_first_email(lead: dict, resume: dict | None = None) -> EmailDraft:
    focus = ""
    if resume and resume.get("use_for"):
        focus = (f'The attached resume is the "{resume["label"]}" version (for {resume["use_for"]}): when two '
                 "add-ons fit the post equally, pick the one on that side.")
    system = DRAFT_SYSTEM.format(profile=profile_text(), resume_focus=focus, template=email_template(),
                                 addons=email_addons())
    user = "\n".join([
        f"Company: {lead.get('company') or 'unknown'}",
        f"Role: {lead.get('role') or 'unknown'}",
        f"Recruiter's name: {lead.get('hr_name') or 'unknown'}",
        f"Location: {lead.get('location') or 'not given'}",
        f"Experience asked: {lead.get('experience') or 'not given'}",
        f"Found on: {SOURCE_NAMES.get(lead.get('source') or 'linkedin', lead.get('source'))}",
        f"Expected CTC to state (only if the post asks): {_ctc_for(lead)}",
        "", "The post:", lead.get("post_text") or "(no post text)",
    ])
    body = ask_json(system, user, EmailBody, temperature=0.4).body
    return EmailDraft(subject=subject_for(lead), body=f"{strip_signoff(body)}\n\n{signature()}")


def draft_apply_note(lead: dict, resume: dict | None = None) -> EmailDraft:
    """The "why I fit" note for a job site's application form: no greeting, no signature, no call ask."""
    focus = ""
    if resume and resume.get("use_for"):
        focus = (f'The resume on the site is the "{resume["label"]}" version (for {resume["use_for"]}): when two '
                 "proof points fit the post equally, pick the one on that side.")
    system = NOTE_SYSTEM.format(profile=profile_text(), template=note_template(), addons=email_addons())
    user = "\n".join([
        f"Company: {lead.get('company') or 'unknown'}",
        f"Role: {lead.get('role') or 'unknown'}",
        f"Location: {lead.get('location') or 'not given'}",
        f"Experience asked: {lead.get('experience') or 'not given'}",
        *([focus] if focus else []),
        f"Expected CTC to state (only if the post asks): {_ctc_for(lead)}",
        "", "The job post:", lead.get("post_text") or "(no post text)",
    ])
    body = ask_json(system, user, EmailBody, temperature=0.4).body
    role = " ".join((lead.get("role") or "this role").split())[:60]
    return EmailDraft(subject=f"Why I fit: {role}", body=strip_signoff(body))


def followup_body(lead: dict, first_sent_at: str) -> str:
    """The follow-up is a fixed template: short, polite, nothing for an LLM to get wrong."""
    greeting = f"Hi {lead['hr_name'].split()[0]}," if lead.get("hr_name") else "Hi,"
    sent_on = first_sent_at[:10]
    from datetime import date
    sent_on = date.fromisoformat(sent_on).strftime("%-d %b")
    return (f"{greeting}\n\nFollowing up on my email from {sent_on} about the {lead.get('role') or 'open'} role"
            f" at {lead.get('company') or 'your company'}. I'm still keen on it, and my resume is attached again."
            f"\n\nIn short: 3+ years of backend engineering (Node.js, TypeScript, MongoDB) and hands-on GenAI work:"
            f" LLM agents with tool calling, and RAG."
            f"\n\n{signature(short=True)}")


# ---------- learning log: posts about what you learned ----------

class LearningDraft(BaseModel):          # one topic: its summary and its two posts
    title: str
    sources: list[str] = []
    learned: list[str]
    built: list[str]
    linkedin_post: str
    x_post: str


class LearningPlan(BaseModel):
    topics: list[LearningDraft]


class SourceSummary(BaseModel):
    summary: str


SOURCE_SUMMARY_SYSTEM = """You summarize one source of a software engineer's learning for one day, so a writer can
later turn it into posts. The engineer is a backend developer (Node.js, TypeScript) moving into GenAI and ML.

Write 3-8 bullets, each starting "- ", each a complete thought a reader understands on its own: what they learned,
understood, got stuck on, or built. Keep related details together in one bullet rather than cutting them up. Use only
what the text shows.

Leave out: their employer, colleagues, clients, internal or work projects and anything that looks confidential;
job hunting and job applications; personal matters; keys, tokens, URLs and file paths; routine app chores (fixing a
button, a deploy) unless they taught something. If nothing in it is learning, answer with an empty summary."""

LEARNING_SYSTEM = """You turn one day of a software engineer's learning into posts that they will read, edit and
publish themselves on LinkedIn and X. They are a backend engineer (Node.js, TypeScript, MongoDB) moving into GenAI and
ML, and they post to show what they are learning and to reach more people.

You get a summary from each source (coding sessions, ChatGPT chats, Udemy, GitHub, chats they picked, their notes).

1. Group the material into TOPICS. Items about the same thing from different sources belong to ONE topic: merge them
   into one coherent story (e.g. a ChatGPT chat explaining attention + the notebook where they coded it). Different
   things are different topics. At most 3 topics; leave out small one-off items that would make a thin post.
2. For each topic return:
- title: at most 8 words.
- sources: which sources it draws on, e.g. ["ChatGPT", "Claude Code"].
- learned: 2-5 concepts, one plain sentence each. built: 0-4 things built or got working; [] if only studied.
- linkedin_post: 70-150 words. Open with a specific, concrete first line (a moment, a surprise or a problem), not a
  generic hook. Then what happened and what they learned, in short paragraphs or 2-4 "- " lines, with at least one real
  detail from the material. End with an honest takeaway or a genuine question to readers. Then the hashtag line.
- x_post: at most 260 characters INCLUDING hashtags: one concrete thing, conversational, then the hashtags.

Pick the shape that fits each topic, the way good dev.to and Medium learning posts do:
- "TIL": one small, concrete thing they learned and why it matters (best for X and short LinkedIn posts).
- Story: the problem or question -> what they tried -> what finally worked -> the takeaway.
- "N things that clicked": for a study day, 2-3 points, each with a concrete example.
One idea per post. Short paragraphs (1-2 sentences). Show, don't announce: a real detail (an error, a number from
the material, a line of reasoning) beats an adjective. Write for a developer one step behind them.

Sound like a person, not an AI: first person, contractions, plain words, varied sentence length, a little
personality; it's fine to admit what was hard. Never use: "delve", "dive into", "unlock", "game-changer",
"journey", "excited to share", "thrilled", "I'm happy to announce", "in today's fast-paced world", "let's",
"harness", "leverage", "seamless", "robust", em dashes, or emoji lists. At most one emoji per post.
Say "I'm learning", "I built", "I tried": never claim expertise. Use ONLY what the material shows: never invent
results, numbers, tools or projects.

Hashtags (always include them: they are how new people find these posts). Use the widely followed tags on each
platform, matched to the topic, written exactly like this:
- LinkedIn: 4-5 tags: one community tag (#LearningInPublic or #100DaysOfCode), then 3-4 topic tags from: #AI
  #ArtificialIntelligence #MachineLearning #DeepLearning #GenerativeAI #GenAI #LLM #AIAgents #RAG #PyTorch #Python
  #DataScience #NLP #SoftwareEngineering #BackendDevelopment #NodeJS #TypeScript #OpenSource #VoiceAI #Developers
- X: 2-3 tags: one community tag (#buildinpublic or #100DaysOfCode), then 1-2 topic tags from: #AI #MachineLearning
  #LLM #GenAI #AIAgents #PyTorch #Python #DeepLearning #RAG #DevCommunity #OpenSource
Never invent niche or joke tags, never more than the counts above.

Leave out entirely: their employer, colleagues, clients, internal or work projects, job hunting, personal matters,
keys, URLs and file paths. If nothing is worth a post, return {"topics": []}."""


def summarize_source(source: str, text: str) -> str:
    """One cheap call per long source, so nothing is cut off at random before the writer sees it."""
    return ask_json(SOURCE_SUMMARY_SYSTEM, f"Source: {source}\n\n{text[:30000]}", SourceSummary,
                    model=settings.score_model).summary.strip()


HASHTAG_RE = re.compile(r"#\w+")
TOPIC_TAGS = [("pytorch", "#PyTorch"), ("fine-tun", "#MachineLearning"), ("transformer", "#DeepLearning"),
              ("rag", "#RAG"), ("agent", "#AIAgents"), ("llm", "#LLM"), ("genai", "#GenAI"), ("python", "#Python"),
              ("node", "#NodeJS"), ("voice", "#VoiceAI"), ("open source", "#OpenSource"), ("github", "#OpenSource")]


def ensure_hashtags(text: str, platform: str, topic: str = "") -> str:
    """A safety net: a post that came back with too few hashtags gets the common ones for its platform and topic."""
    want = 4 if platform == "linkedin" else 2
    have = HASHTAG_RE.findall(text)
    if len(have) >= want:
        return text
    low = f"{topic} {text}".lower()
    tags = ["#LearningInPublic" if platform == "linkedin" else "#buildinpublic"]
    tags += [t for k, t in TOPIC_TAGS if k in low] + ["#AI", "#MachineLearning" if platform == "linkedin" else "#100DaysOfCode"]
    seen = {h.lower() for h in have}
    add = [t for t in dict.fromkeys(tags) if t.lower() not in seen][:max(0, (5 if platform == "linkedin" else 3) - len(have))]
    if platform == "x":                         # stay inside 280 characters
        while add and len(text.rstrip()) + 1 + len(" ".join(add)) > 280:
            add.pop()
        return (text.rstrip() + " " + " ".join(add)).strip() if add else text
    return text.rstrip() + "\n\n" + " ".join(add)


def plan_posts(day: str, summaries: dict[str, str]) -> list[LearningDraft]:
    """Group the per-source summaries into topics and write one LinkedIn + X post per topic."""
    material = "\n\n".join(f"From {k}:\n{v}" for k, v in summaries.items() if v.strip())
    topics = ask_json(LEARNING_SYSTEM, f"Day: {day}\n\n{material}", LearningPlan, temperature=0.6).topics[:3]
    for d in topics:
        topic = " ".join([d.title, *d.learned, *d.built])
        d.linkedin_post = ensure_hashtags(d.linkedin_post, "linkedin", topic)
        d.x_post = ensure_hashtags(d.x_post, "x", topic)
    return topics


# ---------- job 4: answer an HR's reply ----------

REPLY_SYSTEM = """You write a job seeker's answer to a person at a company who replied to the seeker's job application email.

The seeker (the only facts you may use):
{profile}

Rules:
- Answer what their message says and nothing more: professional, warm and brief. 1-3 short sentences, under 60 words.
  No pitch, no skills recap, no "I hope this email finds you well", no emojis.
- They send a template, a form or a list of questions to fill in (lines like "Name:", "Total Experience:",
  "Current CTC:", "Notice Period:", or numbered questions): after one short line like "Please find my details
  below:", answer EVERY item point by point, in their order, with their exact labels, one line each
  ("Total Experience: 3+ years"). No prose around the fields; the 60-word limit does not apply. Fill each field from
  the facts above; a field the facts do not cover (PAN, a date, last working day, an address)
  gets a square-bracket placeholder like [PAN], never a guess. "Reason for change" (and "why are you
  looking for a change?" in a message): "Looking for more challenging work, building systems at a larger scale and
  growing deeper into backend and GenAI engineering." Never mention money, the current employer's faults or
  personal reasons. Yes/no fields ("Okay with the location?", "Can you work from office?",
  "Willing to relocate?"): "Yes".
- They forwarded the profile (to TA, HR, the hiring manager, a colleague) or say they will: thank them for it,
  courteously. Do not ask for a contact, a timeline or anything else.
- They ask something (notice period, availability, location, experience, expected CTC): answer only from the facts
  above. Location: the seeker is open to ANY location for now. When they ask about a location, relocation, working
  from office or a hybrid setup, the answer is yes ("Yes, I'm open to relocating to <their city>."; a "Preferred
  location" field: "Open to any location"; "Current location": "Noida"). Never bring up location when they do not ask. Expected CTC: write exactly the "Expected CTC to state" range given in the message below, as "My expected CTC
  is <range>.", with no explanation of how it was worked out and no market data; never widen or change it.
  Current CTC: only when they ask for it, the profile's figure, as "My current CTC is
  <it>." When a fact is not above (a date, a document),
  write a placeholder in square brackets, like [date], for the seeker to fill in. Never guess one.
{budget_rules}
- Date of birth: only when they ask for it, from the facts above, exactly as written there.
- They propose a call or interview: accept and confirm the time they gave; if they ask for slots, write [your available slots].
- They say no: thank them graciously and ask to be kept in mind for future roles.
- Start with "Hi <their first name>," (from the name given; "Hi," if none). No sign-off and no name at the end:
  the signature is added after.
""" + HUMAN_VOICE.replace("{", "{{").replace("}", "}}") + """
Return JSON: {{"body": "..."}}"""


# An HR asking what you expect to be paid
ASKS_CTC_RE = re.compile(
    r"\b(e\.?ctc|expected\s+(ctc|salary|compensation|package|pay)|(salary|ctc|compensation|package|pay)\s+expectations?"
    r"|expectations?\s+(on|for|regarding|around|about)\s+(the\s+)?(salary|ctc|compensation|package|pay)"
    r"|current\s+(and|&|/)\s+expected|expected\s+(and|&|/)\s+current|how\s+much\s+(are\s+you|do\s+you)\s+expect)", re.I)


class PaySource(BaseModel):
    site: str               # AmbitionBox, Glassdoor, Levels.fyi...
    figure: str             # what the page says, e.g. "₹18L - ₹32L for Software Engineer (3-5 yrs)"
    url: str = ""


class PayResearch(BaseModel):
    found: bool = False     # True only with figures for THIS company
    low_lpa: float | None = None
    high_lpa: float | None = None
    sources: list[PaySource] = []
    note: str = ""          # one line: which role/experience the figures are for


PAY_RESEARCH_SYSTEM = """You look up what a company pays in India for a role, for a job seeker with about 3 years of
experience who must answer "what is your expected CTC?".

Search the web (AmbitionBox, Glassdoor, Levels.fyi, and if needed 6figr, Naukri or Indeed salary pages) for the
company's salaries for this role or the closest one (e.g. Software Engineer, SDE 2, Backend Developer, AI Engineer)
at roughly 2-5 years of experience, in India. At most 4 searches; open a page only if the search result does not
show the figure.

Rules:
- Use only figures you actually saw on a page for THIS company. Never guess, never use another company's numbers,
  never use general market averages. If you find nothing for this company, return found: false.
- Convert to total yearly CTC in lakhs (LPA): ₹18,00,000 = 18; ₹1.2 Cr = 120; monthly ₹1.5L = 18.
- low_lpa / high_lpa: the lowest and highest figure the sources give for this role at 2-5 years (not the whole
  company's range). Take them from the figures as written, never your own estimate.
- sources: each figure with its site and the page URL from your search results.
- note: one short line on which role and experience the figures cover.
Return JSON only."""


def research_pay(company: str, role: str, location: str = "") -> PayResearch:
    """What the company pays for this role, from AmbitionBox / Glassdoor / Levels.fyi (Claude with web search)."""
    user = f"Company: {company}\nRole: {role}\nLocation: {location or 'India'}"
    for _ in range(2):
        try:
            return _ask_claude(PAY_RESEARCH_SYSTEM, user, PayResearch, 0.1, settings.claude_model, tools="WebSearch,WebFetch")
        except (ValidationError, ValueError):
            continue
    return PayResearch(note="the search did not finish")


def budget_rules(floor: float | None = None, walkaway: float | None = None) -> str:
    """How to answer "our budget is X": from CTC_FLOOR_LPA / CTC_WALKAWAY_LPA in .env, so no figure lives in the code."""
    floor = settings.ctc_floor_lpa if floor is None else floor
    walk = settings.ctc_walkaway_lpa if walkaway is None else walkaway
    f, w = f"{floor:g}", f"{walk:g}"
    if floor and walk and walk < floor:
        return f"""- They say the expected CTC is above their budget, or name a figure or a range:
  - it reaches {f} LPA or more: accept it warmly and say you are happy to move ahead;
  - its top is {w} to {f} LPA and the opportunity looks very good (fit score 8 or more, or a well-known strong
    company): say you can be flexible to <their figure, never below {w} LPA> for the right role and would like to
    move ahead;
  - its top is {w} to {f} LPA otherwise: say you are flexible for the right role and ask whether there is any room
    to get closer to {f} LPA; do not name a figure below {f};
  - its top is below {w} LPA: thank them, say it is below what you can consider, and ask to be kept in mind for
    roles with a higher budget.
  Never write a figure below {w} LPA, and never mention it unless they push below {f}."""
    if floor:
        return f"""- They say the expected CTC is above their budget, or name a figure: {f} LPA or more, accept it warmly; below
  {f} LPA, say you are flexible for the right role and ask whether there is room to get closer to {f} LPA. Never
  write a figure below {f} LPA."""
    return """- They say the expected CTC is above their budget, or name a figure: thank them and say you are open to
  discussing it for the right role. Never agree to a specific lower figure."""


def draft_reply(lead: dict, reply: dict, ctc: str = "") -> str:
    """The answer to an HR's reply: short, courteous, facts only from profile.md. Returns the body with the signature.
    ctc: the expected CTC range to state, already worked out (pay research + your floor)."""
    first = (reply.get("from_name") or "").replace('"', "").split()
    first_name = first[0].title() if first and "@" not in first[0] else "unknown"
    user = "\n".join([
        f"Company: {lead.get('company') or 'unknown'}",
        f"Role the seeker applied for: {lead.get('role') or 'unknown'}",
        f"How good this opportunity looks: fit score {lead.get('fit_score') or 'unknown'}/10",
        f"Their first name: {first_name}",
        "", "The job post (for context):", (lead.get("post_text") or "(none)")[:1500],
        "", "Their message:", reply.get("body") or "(empty)",
        *(["", f"Expected CTC to state: {ctc}"] if ctc else []),
    ])
    body = ask_json(REPLY_SYSTEM.format(profile=profile_text(), budget_rules=budget_rules()), user, EmailBody,
                    temperature=0.3).body
    return f"{strip_signoff(body)}\n\n{signature(short=True)}"
