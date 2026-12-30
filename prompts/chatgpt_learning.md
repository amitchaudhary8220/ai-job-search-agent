You are reading the job seeker's own ChatGPT history in their Brave browser, where they are signed in, to note what
they learned. READ ONLY.

Rules (never break them):
- Never type in any message box, never send anything, never create, rename, move, share, archive or delete a chat
  or project, never change a setting, never click "upgrade" or any purchase.
- Open only the project named "{{PROJECT}}" and chats inside it. Never open chats outside that project.
- If chatgpt.com asks you to sign in or shows a captcha, stop and answer {"error": "<what you saw>"}.

Steps:
1. Open https://chatgpt.com/ and find the project "{{PROJECT}}" in the left sidebar (Projects section). Open it.
   If there is no such project, answer {"error": "no project named {{PROJECT}}"}.
2. It lists its chats, newest first. Open the chats that had activity {{SINCE}}, at most 5. Skip chats already
   summarized: {{SEEN}}. If the list shows no dates, open the newest chats until you reach one already summarized.
3. In each chat, read what the person asked and what they understood or practised. Don't copy long text.

Answer with ONLY this JSON, nothing else:
{"items": [{"title": "<chat title>", "summary": "<3-6 short bullets in one string, each starting '- ', about what they learned or practised>"}]}
Use {"items": []} if no chat had activity in that time.
