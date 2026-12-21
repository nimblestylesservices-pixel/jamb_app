"""HTTP API for the lightweight quiz client. Run with uvicorn server:app."""
import hmac
import json
import os
import uuid
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import Column, String, Text, Table, delete, select, update

import db
import quiz_engine as quiz

engine = db.make_engine()
# Quiz and its answer key stay on the server, including across restarts with Postgres.
quiz_sessions = Table("quiz_sessions", db.metadata,
    Column("id", String(36), primary_key=True),
    Column("student_id", db.Integer, nullable=False),
    Column("week_label", String(60), nullable=False),
    Column("questions", Text, nullable=False),
    Column("result", Text, nullable=True))
db.metadata.create_all(engine)
store = quiz.Store()
quiz_executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix="quiz-prep")
quiz_jobs = {}
job_lock = threading.Lock()

if quiz.PREWARM_SUBJECTS:
    threading.Thread(target=quiz.prewarm, args=(store, quiz.current_week(quiz.load_weeks())), daemon=True).start()

app = FastAPI(title="JAMB Practice Quiz")
app.mount('/static', StaticFiles(directory='static'), name='static')

@app.get('/')
def index():
    return FileResponse('static/index.html')

@app.get('/sw.js')
def service_worker():
    return FileResponse('static/sw.js', media_type='application/javascript', headers={'Cache-Control': 'no-cache'})

class Login(BaseModel):
    code: str
class Registration(BaseModel):
    name: str
    access_code: str = ''
class Start(BaseModel):
    week: str
    subjects: list[str]
    count: int = Field(ge=5, le=10)
class Submit(BaseModel):
    answers: list[int | None]

def student(code: str | None):
    found = db.find_student(engine, code or '')
    if not found:
        raise HTTPException(401, 'Invalid student code. Please sign in again.')
    return found

def teacher(password: str | None):
    expected = os.getenv('FACILITATOR_PASSWORD', '')
    if not expected or not hmac.compare_digest((password or '').encode(), expected.encode()):
        raise HTTPException(401, 'Invalid teacher password or teacher access is not configured.')

@app.get('/api/health')
def health():
    return {'status': 'ok'}

@app.get('/api/config')
def config():
    weeks = quiz.load_weeks()
    return {'weeks': weeks, 'current_week': quiz.current_week(weeks)['label'],
            'seconds': quiz.TIME_PER_QUESTION, 'max_subjects': quiz.MAX_SUBJECTS,
            'access_code_required': bool(os.getenv('ACCESS_CODE', ''))}

@app.post('/api/login')
def login(data: Login):
    s = student(data.code)
    return {'name': s['name'], 'code': s['code']}

@app.post('/api/register')
def register(data: Registration):
    expected = os.getenv('ACCESS_CODE', '')
    if expected and not hmac.compare_digest(data.access_code.encode(), expected.encode()):
        raise HTTPException(403, 'Wrong class access code.')
    try:
        s = db.register_student(engine, data.name)
    except db.NameTaken:
        raise HTTPException(409, 'That name is already registered. Use your code or ask your teacher.')
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {'name': s['name'], 'code': s['code']}

@app.post('/api/quiz')
def start(data: Start, x_student_code: str | None = Header(default=None)):
    s = student(x_student_code)
    week = next((w for w in quiz.load_weeks() if w['label'] == data.week), None)
    if not week or not data.subjects or len(data.subjects) > quiz.MAX_SUBJECTS or len(set(data.subjects)) != len(data.subjects) or any(subject not in week['subjects'] or week['subjects'][subject] is None for subject in data.subjects):
        raise HTTPException(400, 'Please select a valid week and up to four subjects.')
    if not quiz.get_api_key():
        raise HTTPException(503, 'GROQ_API_KEY is not set on the server.')
    job_id = str(uuid.uuid4())
    with job_lock:
        # Discard old completed jobs; running work is never discarded.
        now = time.time()
        for key in [key for key, job in quiz_jobs.items() if job['status'] != 'preparing' and now - job['updated'] > 3600]:
            del quiz_jobs[key]
        if sum(job['status'] == 'preparing' for job in quiz_jobs.values()) >= 30:
            raise HTTPException(503, 'Too many quizzes are being prepared. Please try again shortly.')
        quiz_jobs[job_id] = {'student_id': s['id'], 'status': 'preparing', 'updated': now}
    quiz_executor.submit(prepare_quiz, job_id, s['id'], week, data.subjects, data.count)
    return {'job_id': job_id}


def prepare_quiz(job_id, student_id, week, subjects, count):
    try:
        questions = quiz.build_quiz(store, week, subjects, count)
        uid = str(uuid.uuid4())
        result = {'id': uid, 'week': week['label'], 'seconds': quiz.TIME_PER_QUESTION,
                  'questions': [{k: v for k, v in q.items() if k not in ('answer', 'explanation')} for q in questions]}
        # Coordinate destructive teacher actions with completing background work.
        with job_lock:
            if quiz_jobs[job_id]['status'] != 'preparing':
                return
            with engine.begin() as conn:
                conn.execute(quiz_sessions.insert().values(id=uid, student_id=student_id, week_label=week['label'], questions=json.dumps(questions)))
            quiz_jobs[job_id].update(status='ready', quiz=result, updated=time.time())
    except Exception:
        with job_lock:
            quiz_jobs[job_id].update(status='failed', message='Questions could not be prepared right now. Please wait and try again.', updated=time.time())


@app.get('/api/quiz/jobs/{job_id}')
def quiz_job(job_id: str, x_student_code: str | None = Header(default=None)):
    s = student(x_student_code)
    with job_lock:
        job = quiz_jobs.get(job_id)
        if not job or job['student_id'] != s['id']:
            raise HTTPException(404, 'Preparation expired or the server restarted. Please start again.')
        return {key: value for key, value in job.items() if key not in ('student_id', 'updated')}

@app.post('/api/quiz/{quiz_id}/submit')
def submit(quiz_id: str, data: Submit, x_student_code: str | None = Header(default=None)):
    s = student(x_student_code)
    with engine.begin() as conn:
        row = conn.execute(select(quiz_sessions).where(quiz_sessions.c.id == quiz_id, quiz_sessions.c.student_id == s['id']).with_for_update()).mappings().first()
        if not row:
            raise HTTPException(404, 'Quiz not found for this student.')
        if row['result']:
            return json.loads(row['result'])
        questions = json.loads(row['questions'])
        if len(data.answers) != len(questions) or any(a is not None and (type(a) is not int or a not in range(4)) for a in data.answers):
            raise HTTPException(400, 'Invalid answers.')
        per = {}
        review = []
        for q, answer in zip(questions, data.answers):
            correct, total = per.get(q['subject'], (0, 0))
            per[q['subject']] = (correct + int(answer == q['answer']), total + 1)
            review.append({**q, 'selected': answer})
        result = {'week': row['week_label'], 'subjects': per, 'review': review}
        # Atomic claim prevents duplicate score rows on retry, including SQLite.
        claimed = conn.execute(update(quiz_sessions).where(quiz_sessions.c.id == quiz_id, quiz_sessions.c.result.is_(None)).values(result=json.dumps(result)))
        if not claimed.rowcount:
            return json.loads(conn.execute(select(quiz_sessions.c.result).where(quiz_sessions.c.id == quiz_id)).scalar_one())
        now = db._now()
        conn.execute(db.attempts.insert(), [{'attempt_uid': quiz_id, 'student_id': s['id'], 'week_label': row['week_label'], 'subject': subject, 'correct': c, 'total': t, 'taken_at': now} for subject, (c, t) in per.items()])
        return result

@app.get('/api/scores')
def scores(x_student_code: str | None = Header(default=None)):
    s = student(x_student_code)
    df = db.load_attempts(engine, s['id'])
    if df.empty:
        return []
    return db.attempt_log(df).fillna('').to_dict(orient='records')

@app.get('/api/teacher')
def teacher_dashboard(x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    students = db.load_students(engine)
    attempts = db.load_attempts(engine)
    order = {w['label']: i + 1 for i, w in enumerate(quiz.load_weeks())}
    weekly = db.weekly_table(attempts, order, quiz.WEEK_SCORE_MODE)
    summary = db.class_summary(students, attempts, weekly) if not students.empty else students
    return {'students': json.loads(summary.to_json(orient='records', date_format='iso')), 'weekly': json.loads(weekly.to_json(orient='records', date_format='iso'))}


class ClearData(BaseModel):
    scope: str
    confirmation: str


def json_rows(frame):
    return json.loads(frame.to_json(orient='records', date_format='iso'))


@app.get('/api/teacher/details/{student_id}')
def teacher_details(student_id: int, x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    students = db.load_students(engine)
    selected = students[students['id'] == student_id]
    if selected.empty:
        raise HTTPException(404, 'Student not found.')
    attempts = db.load_attempts(engine, student_id)
    return {'student': json_rows(selected[['id', 'name', 'code']])[0],
            'attempts': json_rows(db.attempt_log(attempts)),
            'subjects': json_rows(db.subject_table(attempts)) if not attempts.empty else []}


@app.get('/api/teacher/export')
def teacher_export(x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    students = db.load_students(engine)
    attempts = db.load_attempts(engine)
    if attempts.empty:
        return {'attempts': []}
    raw = attempts.merge(students[['id', 'name']], left_on='student_id', right_on='id', how='left')
    return {'attempts': json_rows(raw[['name', 'week_label', 'subject', 'correct', 'total', 'taken_at', 'attempt_uid']])}


@app.post('/api/teacher/students/{student_id}/reset-code')
def reset_student_code(student_id: int, x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    with engine.connect() as conn:
        if not conn.execute(select(db.students.c.id).where(db.students.c.id == student_id)).first():
            raise HTTPException(404, 'Student not found.')
    return {'code': db.reset_code(engine, student_id)}


@app.delete('/api/teacher/students/{student_id}')
def delete_student(student_id: int, x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    with job_lock:
        with engine.begin() as conn:
            if not conn.execute(select(db.students.c.id).where(db.students.c.id == student_id)).first():
                raise HTTPException(404, 'Student not found.')
            conn.execute(delete(quiz_sessions).where(quiz_sessions.c.student_id == student_id))
            conn.execute(delete(db.attempts).where(db.attempts.c.student_id == student_id))
            conn.execute(delete(db.students).where(db.students.c.id == student_id))
        for job in quiz_jobs.values():
            if job['student_id'] == student_id:
                job.update(status='failed', message='The student was removed.', updated=time.time())
                job.pop('quiz', None)
    return {'ok': True}


@app.post('/api/teacher/clear')
def clear_data(data: ClearData, x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    if data.confirmation != 'RESET' or data.scope not in ('scores', 'everything'):
        raise HTTPException(400, 'Choose a valid scope and type RESET to confirm.')
    with job_lock:
        with engine.begin() as conn:
            conn.execute(delete(quiz_sessions))
            scores = conn.execute(delete(db.attempts)).rowcount
            students = conn.execute(delete(db.students)).rowcount if data.scope == 'everything' else 0
        for job in quiz_jobs.values():
            job.update(status='failed', message='The teacher cleared the quiz data. Please start again.', updated=time.time())
            job.pop('quiz', None)
    return {'scores_removed': scores, 'students_removed': students}
