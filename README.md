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

The initial temporary cycle is **Week 2, practice only**, until **Sunday January 3, 2027 at 00:00 Nigeria time** (the end of Saturday January 2). At that instant it advances to Week 3; after that, each new week begins Sunday at 00:00 Nigeria time. If deployed after January 3, the app calculates the corresponding subsequent week. If the schedule runs out, the teacher must choose a week.

On the teacher dashboard, use **Weekly question pools** to select a week, set its reset date and time in Nigeria time, and optionally select **Practice only**. Click **Apply selected week** and type `CHANGE` to confirm. **Reset this week** clears and regenerates the active week's questions with the displayed cutoff and mode. Either action takes effect immediately: it **deletes the existing question pools and unfinished or unsent quizzes and closes the test session**. Saved scores and accounts are retained. The next syllabus week begins at the chosen cutoff; subsequent weeks begin on Sundays. Choosing a later time does not extend already-delivered quizzes: they are invalidated when the new setting is applied.

On the first deployment of this schedule update, old weekly pools and unfinished quizzes are also deleted because their deadlines use the previous schedule. Back up first; saved student accounts and official scores are not deleted.

The application automatically queues 100 questions for each subject with topics, reserving 20 for tests and the rest for practice (during a practice-only week all 100 are for practice). The teacher can instead manually queue a subject for 50–100 questions and choose a test reserve (zero or at least 10, leaving at least 10 for practice). Practice-only weeks always use zero reserved. To use non-default sizes before automatic jobs begin, set `WEEKLY_AUTO_GENERATE=0`, restart, and use the dashboard. Generation runs one subject at a time and can take considerable time or consume significant Groq quota. The dashboard shows queued/generating/ready/failed and question counts. A partial failure retains drafts; click Retry to resume with the original settings. `WEEKLY_BATCH_LIMIT` (default 20, max 40) limits each run; token/rate limits, Groq errors, network problems or duplicate output can require retries. A subject becomes available only when its complete target has been generated. No live Groq availability or correctness is guaranteed.

Question text is deduplicated across subjects for a week, then randomly partitioned into separate persisted test and practice pools; only the appropriate pool is selected by each mode. Test questions are never deliberately drawn for practice. Practice can be repeated, needs no session code, and its results are not added to the official test score history. Test mode requires the teacher to open a session and share its code. Teachers can open it on **any day**; it remains open through restarts until closed, replaced, or the week changes. A delivered test can still submit after the session closes, but not after weekly expiry. Students also need their personal sign-in code. Session codes are shared access controls, not a tamper-resistant examination system.

The background scheduler only runs while the web process is awake. A sleeping Render free instance **cannot generate or physically delete at an exact time**. On wake/startup and periodic checks it catches up, expires stale records and queues the new week. APIs also enforce expiry at access even if maintenance is delayed. If a restart interrupts generation, drafts remain but the teacher must retry the interrupted subject. Consider an always-on single instance if preparation needs to begin promptly; monitor Groq quota and dashboard status. No external cron is configured.

## Moving between subjects and questions

Students can jump between their chosen subjects, select question numbers, use Previous and Next, and revisit or change answers before submitting. Answered question numbers are highlighted. Each subject reopens at the last question visited in that subject on this device. Answers and position are stored locally.

There is one overall countdown: `TIME_PER_QUESTION` (default 60 seconds) multiplied by the number of questions. For example, 40 questions receive 40 minutes. The countdown starts when the student selects **Begin quiz**, continues while navigating, during confirmations, offline and after closing the page, and does not restart on refresh. When it ends, the current answers are submitted automatically while the page is running, or on reopening (queued until online if needed, subject to the weekly cutoff); unanswered questions count as unanswered. An in-progress quiz from the old version is converted using its current question deadline plus the original allocation for questions that were still ahead, without restarting that deadline.

The countdown uses the student's device clock and is enforced by the browser, **not by the server**. It is intended for flexible practice, not as tamper-resistant exam timing. The weekly cutoff remains server-enforced and can end an attempt before its countdown finishes. This navigation adds no per-question server traffic; it does not change Render's cold starts or guarantee capacity for any particular number of users.

## Expiry, offline work, and scores

Weekly content and attempts expire at the teacher-selected cutoff; the normal weekly cutoff is **Sunday 00:00 Africa/Lagos**, immediately after Saturday 11:59 p.m. Expired weekly questions, delivered quiz sessions and unfinished/unsent attempts are deleted on maintenance/access; expired submissions are rejected even if cleanup was delayed. The updated browser removes expired quiz/answer data and question reviews when it runs; a completely closed or offline device cannot be remotely wiped. A device with the old app may retain local data until it updates or reconnects. Submissions after expiry are lost, including unsent offline work. Existing saved official test scores and accounts remain. A teacher week change invalidates the current attempt immediately; an offline device learns this only on reconnection.

Once a quiz is delivered it can be answered offline, and saved answers retry on reconnect **only until expiry**. Keep device time accurate; the browser uses its local clock for the offline cutoff and overall quiz timer, while the server enforces the authoritative deadline. Keep the page/browser data until submission succeeds. Public results should not be treated as a secure exam: codes are simple credentials, and student devices can be modified.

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
