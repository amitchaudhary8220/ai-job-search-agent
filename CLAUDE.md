# Job Outreach: notes for Claude

The user's job-application mailer. It can send real email as the user, so:

- Never send real email (DRY_RUN=false + a Gmail App Password) unless the user asks in chat for that send.
  Test sending against a local fake server: `uv run python -m aiosmtpd -n -l 127.0.0.1:1025`, then start the app
  with `SMTP_HOST=127.0.0.1 SMTP_PORT=1025 SMTP_SSL=false DRY_RUN=false GMAIL_APP_PASSWORD=local-test-only`.
- For experiments use a scratch database: `DB_PATH=/some/tmp/e2e.db OUTBOX_DIR=/some/tmp/outbox PORT=8766 FRIENDLY_PORT=0 uv run outreach`
  (FRIENDLY_PORT=0, or the scratch app may take port 80 and job-outreach.localhost would show the scratch data).
  `data/outreach.db` holds the user's real leads.
- Never ask for or handle the Gmail App Password: the user puts it in `.env` themselves.
- LinkedIn, X and Reddit are read-only and low-volume (the user's real accounts): change `prompts/*_collect.md`
  or `searches*.txt` only with care, and never add liking, commenting, replying, reposting, voting, following,
  connecting, messaging or Easy Apply. Job boards (YC, Wellfound, Cutshort): never apply for the user.
- `profile.md` is the only source of facts for emails: add only what the user has built or confirmed.
- Tests: `uv run pytest -q` (fake LLM, fake SMTP).
