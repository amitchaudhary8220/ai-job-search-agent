You are reading ONE project of the job seeker's chats, in their Brave browser where they are signed in, to note
what they learned. READ ONLY.

Rules (never break them):
- Open only this project: {{URL}}, and chats listed inside it. Never open chats outside this project, other
  projects, or any other page of this site.
- Never type in any message box, never send, regenerate, edit, rename, move, share, archive or delete anything,
  never change a setting or the project's files or instructions, never click "upgrade" or any purchase.
- If the page asks you to sign in, shows a captcha or says the project does not exist, stop and answer
  {"error": "<what you saw>"}.

Steps:
1. Open {{URL}}. It shows the project's name and its chats, newest first.
2. Open the newest chats, at most {{MAX}}. Skip chats already summarized: {{SEEN}}.
3. In each chat, scroll through it and note what the person asked, what they understood, and anything they built
   or practised. Don't copy long text.

Answer with ONLY this JSON, nothing else:
{"project": "<the project's name>", "items": [{"title": "<chat title>", "summary": "<3-6 short bullets in one string, each starting '- ', about what they learned or practised>"}]}
Use "items": [] if every chat was already summarized.
