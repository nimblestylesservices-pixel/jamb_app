# UTME Practice

A lightweight HTML/CSS/JavaScript student and teacher application with a FastAPI backend. There is no Streamlit dependency. The student and teacher interfaces are available from the same URL; choose **Teacher** on the sign-in screen.

## Test locally

You need Python 3.10 or newer, internet access for installation and Groq, and a Groq API key.

```sh
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Copy `.env.example` to `.env`, and set `GROQ_API_KEY` and `FACILITATOR_PASSWORD`. Optionally set `ACCESS_CODE` to restrict new registrations. The local database defaults to `jamb_quiz.db` in the working directory. Do not commit `.env` or your database.

```sh
uvicorn server:app --host 0.0.0.0 --port 8000
```

Open http://localhost:8000. Students register for a personal code or sign in with one; teachers select **Teacher** and enter `FACILITATOR_PASSWORD`. The teacher dashboard provides class and weekly scores, student subject/attempt details, CSV exports, code reset, student deletion and clear-data actions. Clearing scores also deletes unfinished quizzes. Save exports before destructive actions.

## Deploying to an existing Render service

1. Back up the database. The existing `students` and `attempts` tables are reused; deployment creates a `quiz_sessions` table as well. Existing student codes and scores are retained when using the same persistent `DATABASE_URL`.
2. In the existing Render web service settings, change the **Build Command** to `pip install -r requirements.txt` and the **Start Command** to:

   ```sh
   uvicorn server:app --host 0.0.0.0 --port $PORT
   ```

   An existing Streamlit start command must be replaced. `render.yaml` is also included for a new Blueprint deployment; it does not automatically overwrite the settings of an independently configured existing service.
3. Set `GROQ_API_KEY`, `FACILITATOR_PASSWORD`, and, if needed, `ACCESS_CODE` in Render's Environment settings. If values were previously stored in Streamlit secrets, copy them into Render environment variables. Set `DATABASE_URL` to a persistent PostgreSQL database. Without it, local SQLite is used; its file may disappear when Render restarts, redeploys or replaces the instance, losing students, scores and unfinished quizzes.
4. Deploy the branch after merging/committing it as appropriate. The health check path is `/api/health`. Use one application worker: shared question pools, generation jobs and token limits are process-local. Run from the repository root.

Render's free instances may spin down after inactivity and take time to start again; no application change can guarantee an always-on free instance. An always-on paid service avoids that cold start. Keep the web service, PostgreSQL and users as geographically close as your hosting options allow. Database connections use pre-ping and recycling to help recover from idle disconnects.

## Teacher-controlled sessions

Sessions are closed by default. On the welcome screen select **Teacher** and sign in with `FACILITATOR_PASSWORD`. If you are already signed in as a student, use **Teacher sign in** on the setup screen to switch accounts. The session controls are at the top of the teacher dashboard, above every reports tab. Select **Open session & generate code**, then give the displayed session code to your students. Each student also needs their own personal sign-in code. After signing in, they enter the session code on the quiz setup page; no new quiz can be prepared without the current code. The optional `ACCESS_CODE` is separate and is used only when registering a student.

The session remains open until a teacher explicitly closes it, including if the teacher signs out or the server restarts (provided the database persists). Generate a new code to invalidate the previous one. Closing or replacing the code prevents new starts, including preparations not yet begun. A quiz already delivered to a student can continue offline and submit its score after the session closes; this preserves work during network disruptions. Session codes are shared access controls, not individual student credentials or a substitute for a secure exam system.

While questions are prepared, the progress bar shows the number ready out of the total requested, with per-subject counts and the current subject. For example, four subjects with ten questions each show 40 / 40 when ready. Counts update when cached questions or a generated batch become available, so the bar may pause or jump rather than moving continuously. The student starts the timer with **Begin quiz** after preparation finishes.

## Submitting early or signing out during a quiz

Every question has **Submit quiz early** and **Submit & sign out** buttons. To use either, review the warning and type `SUBMIT`; cancel to keep answering. The final question's Submit button also asks for confirmation. Unanswered questions count in the total and are recorded as unanswered. The countdown continues during confirmation, and ordinary next-question and timeout behaviour is unchanged.

Submitting and signing out requires the server to acknowledge the answers first. If the connection is lost, the finished attempt stays on the device and retries; the student remains signed in until the server saves it. Keep browser data intact until submission completes. They can later sign back in to view their scores.

## Weekly-topic safeguards

`topics.json` is the source of truth. A subject with no topics is unavailable; if the file is missing or invalid, the application will not fall back to the full syllabus. Generated items must use an exact topic from that week and pass a separate model review that classifies each question without seeing the writer's topic label. Questions with missing, mismatched, ambiguous or failed reviews are discarded. When fewer than the requested number pass, additional batches are generated and reviewed until enough distinct questions are available or the retry/budget limit is reached. If not enough pass, no quiz starts. A change to the topics while a quiz is being prepared requires the student to restart preparation. Existing quizzes already delivered to a student are not retroactively changed.

The reviewer is a separate AI call using a different Groq model: `TOPIC_REVIEW_MODEL` defaults to `llama-3.3-70b-versatile`, while the writer uses `GROQ_MODEL` (default `openai/gpt-oss-120b`). Set `TOPIC_REVIEW_MODEL` to another available Groq model if needed; the app refuses to start a quiz if the writer and reviewer model names are the same. `MAX_PREPARATION_BATCHES` (default 6, allowed range 1–12) bounds how many generation/review batches are attempted per subject. It uses additional tokens and may increase preparation time or cause a quiz to be unavailable when the allowance or network is limited. **AI classification is not a guarantee**: both the writer and reviewer can make mistakes, and checks do not prove answer correctness. For a guarantee that only teacher-approved material is used, a manually reviewed question bank and approval workflow would be needed. Teachers should review material before relying on scores for consequential decisions.

## Switching accounts on a shared phone

Use **Switch account** in the header from any student screen; there is no need to clear the browser cache. Confirm sign-out, then enter the next student's personal code. When a quiz or unsent result is still on the device, switching requires typing `DISCARD`, because those local answers may otherwise be lost. To keep them, cancel and submit or retry first. Other updated tabs on the same browser adopt the new account and cannot restore the previous login. Existing saved progress is migrated from the older storage format on first load; very old, still-open app versions should be refreshed when convenient.

## Connections and quiz behaviour

Registration, sign-in, preparing questions, teacher functions, score history and results submission require a server connection. Questions are generated by Groq in background jobs; the browser checks progress periodically instead of keeping a long request open. If preparation is interrupted, the page retries; a server restart discards the in-memory job and the student must start preparation again. Pools are also in memory and are rebuilt after restart. Once a pool has enough questions it is reused without waiting for an optional top-up. The first preparation for a subject can still take several minutes due to Groq limits and network speed.

Once a quiz starts, questions, answers and the question deadline are saved in the browser. The countdown runs locally, without page refreshes or per-second server requests. If connectivity is lost, the student can keep answering; finished answers stay on the device and retry automatically when possible, or manually via **Retry sending**. Keep the page/browser data until the result appears. After the first successful online load, a service worker caches the application shell for an offline reload. The browser's network indicator does not guarantee the server is reachable. Private browsing, clearing site data, switching devices, storage restrictions, a reset by the teacher or loss of the server database can prevent recovery. Do not share a browser between students during an unfinished quiz.

The deadline uses the device clock and continues while a question is open or the page is closed; reopening after it expires advances to the next question. This is practice software, not a tamper-resistant examination system. Student codes act as simple credentials; keep them private and use HTTPS. Set a strong teacher password and restrict access to it.

`topics.json` defines weekly topics. `TIME_PER_QUESTION` (default 60), `GROQ_MODEL`, `TOPIC_REVIEW_MODEL`, `MAX_PREPARATION_BATCHES`, `BATCH_SIZE`, `MAX_POOL`, `TPM_BUDGET`, `DAILY_TOKEN_BUDGET`, `PREWARM_SUBJECTS` (comma-separated names for the current week), and `WEEK_SCORE_MODE` (`best`, `latest` or `first`) can be configured as environment variables. Prewarming costs Groq tokens and runs again after a restart. Groq keys and databases are not included in the local test ZIP.

## Tests

```sh
pip install pytest httpx
python -m pytest -q

# Frontend interaction tests (requires Node.js)
npm ci
npm test
```
