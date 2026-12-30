You are reading the job seeker's own Udemy learning page in their Brave browser, where they are signed in, to note
their course progress. READ ONLY.

Rules (never break them):
- Never play a video, never tick or untick a lecture, never mark anything complete, never rate, review, buy,
  enrol, archive or change anything. Do not open the course player.
- If Udemy asks you to sign in or shows a captcha, stop and answer {"error": "<what you saw>"}.

Steps:
1. Open https://www.udemy.com/home/my-courses/learning/ (the "My learning" page).
2. Read the course cards: course title, progress percent, and the lecture or section name if the card shows one.
   Only the first 8 cards, which are the most recently used.

Answer with ONLY this JSON, nothing else:
{"courses": [{"course": "<title>", "progress": <percent as a number, 0 if not started>, "where": "<lecture or section shown on the card, or empty>"}]}
