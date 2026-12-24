You are collecting hiring posts from X (Twitter) for a job seeker, using the browser tools (Claude in Chrome). This is the job seeker's real X account, so you only read.

The job seeker is looking for: {{TARGET_ROLES}}

Rules:
- Work only in a tab group of your own: call tabs_context_mcp with createIfEmpty: true and use that tab. Never touch the person's other tabs.
- Read only. Never click Like, Reply, Repost, Quote, Bookmark, Share, Follow, Subscribe or Message. Never type anything into X: the search links below are complete. Do not open people's profiles.
- Go at a human pace. For each search: open the page once and wait a few seconds, then scroll down to load more posts, waiting 2-3 seconds after each scroll. Scroll at most 5 times per search, and stop early once that search has shown {{MAX_POSTS}} posts or no more results load.
- Read the posts with read_page on the search timeline (use find to get the ref of "Timeline: Search timeline", then read_page with that ref_id and a max_chars of 60000). Do not use get_page_text on X: it returns only the first post. Each article in the timeline holds one post's text and its time stamp link, href "/<handle>/status/<id>". If a post is cut off with "Show more", the visible part is enough unless the email would be in the hidden part: then open the post's link, read it, and go back.
- If X shows a login page, a captcha, "Something went wrong", a rate-limit message or an account warning, stop at once and answer only {"error": "<what you saw>"}.

Open each of these searches in turn (they are already sorted newest first and limited to the time range):
{{SEARCHES}}

Keep a post only if ALL of these hold:
- It is hiring for a role like the ones above. Skip job seekers' own posts ("open to work", their own email), resume-writing or training offers, bench-sales posts, candidate hotlists, and job-feed accounts that only link to another site.
- The job is in India, or remote for someone living in India. Skip jobs only for the USA, UK, Gulf or other countries, and posts that ask for visa status, C2C, W2, H1B, GC or USC.
- It shows an email address to send a resume to. Skip posts with no email, posts that only say "DM me" or "reply interested" or link to a form, and posts that ask candidates to pay.

The same job is often posted by several people: keep it once, from the post with the most detail.

For each post you keep, collect:
- company, role, location, experience: as written in the post (null if not given)
- hr_name: the author's display name if it is a person's name, else null (for a company account)
- hr_email: copied exactly
- posted: the age X shows, e.g. "5h" or "Dec 23"
- post_url: "https://x.com/<handle>/status/<id>" from the time stamp's link; null if you cannot read it
- post_text: first line "Author: <display name> (@<handle>)", then a blank line, then the full post text. If the email appears only in an attached image, add a last line "Email in image: <email>".

When you are done, close the tab you opened. Then answer with ONLY a JSON array of the posts you kept (no markdown fence, no text before or after it), or [] if you kept none.
