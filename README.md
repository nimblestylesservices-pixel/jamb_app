# UTME Practice

A FastAPI and HTML/CSS/JavaScript student and teacher application; no Streamlit. **Public registration is closed.** Existing students and scores are retained in the same database. Students sign in with their existing personal code; the teacher can reset a code in the dashboard.

## Local setup

Python 3.10+ is required (with timezone data), plus a Groq API key and internet access for generating questions.

```sh
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows: .venv\Scripts\activate
pip install -r requirements.txt
# Copy .env.example to .env; set GROQ_API_KEY and FACILITATOR_PASSWORD
uvicorn server:app --host 0.0.0.0 --port 8000
```

Open http://localhost:8000. The default local database is `jamb_quiz.db`; use a copy of your existing database if you need the existing students locally. Do not commit `.env`, databases, or credentials. A fresh database has no students and the public app does not create them.

## Deploy to Render with Neon/Postgres

Back up the database first. Set `DATABASE_URL` to the **existing persistent Postgres database**, `GROQ_API_KEY`, and a strong `FACILITATOR_PASSWORD`. Deployment creates additional weekly tables without deleting existing students or scores. Database user needs permission to create tables. Legacy quiz sessions have no recorded expiry, so they are deleted on first startup; old unsent quizzes cannot be submitted. Saved official scores are retained. Build command: `pip install -r requirements.txt`. Start command:

```sh
uvicorn server:app --host 0.0.0.0 --port $PORT
```

Use **one worker and one instance**: background scheduling, generation jobs, token-budget accounting and locks are process-local; multiple instances may conflict. `/api/health` is the health check. If Render was running Streamlit, change its existing service commands; the included `render.yaml` does not overwrite an existing service automatically. Without `DATABASE_URL`, SQLite is used and its file may disappear on Render restart/deployment.

## Weekly banks and teacher controls

On first deployment the current class cycle is **Week 3**, irrespective of the calendar dates in `topics.json`. Each Monday in Africa/Lagos it advances one configured week. Teachers can select a different week on the dashboard; subsequent weeks advance from that override. If the schedule runs out, the teacher must choose a week. The dashboard allows a deliberate reset of the current week; applying a different week or resetting **deletes its questions and unfinished quizzes and closes the test session**. Students' saved scores and accounts are not deleted.

The application automatically queues 100 questions for each subject with topics, reserving 20 for tests and the rest for practice. The teacher can instead manually queue a subject for 50–100 questions and choose a test reserve (at least 10, leaving at least 10 for practice). To use non-default sizes before automatic jobs begin, set `WEEKLY_AUTO_GENERATE=0`, restart, and use the dashboard. Generation runs one subject at a time and can take considerable time or consume significant Groq quota. The dashboard shows queued/generating/ready/failed and question counts. A partial failure retains drafts; click Retry to resume with the original settings. `WEEKLY_BATCH_LIMIT` (default 20, max 40) limits each run; token/rate limits, Groq errors, network problems or duplicate output can require retries. A subject becomes available only when its complete target has been generated. No live Groq availability or correctness is guaranteed.

Question text is deduplicated across subjects for a week, then randomly partitioned into separate persisted test and practice pools; only the appropriate pool is selected by each mode. Test questions are never deliberately drawn for practice. Practice can be repeated, needs no session code, and its results are not added to the official test score history. Test mode requires the teacher to open a session and share its code. Teachers can open it on **any day**; it remains open through restarts until closed, replaced, or the week changes. A delivered test can still submit after the session closes, but not after weekly expiry. Students also need their personal sign-in code. Session codes are shared access controls, not a tamper-resistant examination system.

The background scheduler only runs while the web process is awake. A sleeping Render free instance **cannot generate or physically delete at an exact time**. On wake/startup and periodic checks it catches up, expires stale records and queues the new week. APIs also enforce expiry at access even if maintenance is delayed. If a restart interrupts generation, drafts remain but the teacher must retry the interrupted subject. Consider an always-on single instance if preparation needs to begin promptly; monitor Groq quota and dashboard status. No external cron is configured.

## Expiry, offline work, and scores

Weekly content and attempts expire at **Monday 00:00 Africa/Lagos**, immediately after Sunday 11:59 p.m. Expired weekly questions, delivered quiz sessions and unfinished/unsent attempts are deleted on maintenance/access; expired submissions are rejected even if cleanup was delayed. The updated browser removes expired quiz/answer data and question reviews when it runs; a completely closed or offline device cannot be remotely wiped. A device with the old app may retain local data until it updates or reconnects. Submissions after expiry are lost, including unsent offline work. Existing saved official test scores and accounts remain. A teacher week change invalidates the current attempt immediately; an offline device learns this only on reconnection.

Once a quiz is delivered it can be answered offline, and saved answers retry on reconnect **only until expiry**. Keep device time accurate; the browser uses its local clock for the offline cutoff and question timer, while the server enforces the authoritative deadline. Keep the page/browser data until submission succeeds. Public results should not be treated as a secure exam: codes are simple credentials, and student devices can be modified.

Students may submit early or submit and sign out from any question by typing `SUBMIT`; unanswered questions count toward the total. Sign-out after submission waits for the server acknowledgement, but the attempt is lost if it expires first. Use **Switch account** to change users; discarding unsent work requires `DISCARD`. Four subjects with ten questions each show 40/40 when preparation is complete.

## Topic safeguards

`topics.json` is the only syllabus source. Subjects without topics are unavailable. The generator receives a strict prompt confined to that week's topics, and the app rejects malformed questions and labels outside those topics; no second AI review is used. **A prompt and matching label cannot guarantee actual topic relevance or answer correctness.** Model mistakes remain possible; review questions independently before relying on scores for consequential decisions. Changing topics during generation invalidates it; reset the affected week after changing `topics.json` to discard already generated content and quizzes.

## Tests

```sh
pip install pytest httpx
python -m pytest -q
npm ci
npm test
```

Generation tests mock Groq; they do not verify live Groq, Neon, or Render. The local test ZIP excludes keys and databases.
