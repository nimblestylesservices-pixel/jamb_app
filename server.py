"""HTTP API for the lightweight quiz client. Run with uvicorn server:app."""
import hmac
import json
import os
import uuid
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import Column, Integer, String, Text, Table, delete, insert, select, update
from sqlalchemy.exc import IntegrityError

import db
import quiz_engine as quiz
import weekly
from typing import Literal
from datetime import datetime, timezone

engine = db.make_engine()
# Quiz and its answer key stay on the server, including across restarts with Postgres.
quiz_sessions = Table("quiz_sessions", db.metadata,
    Column("id", String(36), primary_key=True),
    Column("student_id", db.Integer, nullable=False),
    Column("week_label", String(60), nullable=False),
    Column("questions", Text, nullable=False),
    Column("result", Text, nullable=True))
# One shared admission code; NULL means the teacher has closed entry.
class_session = Table("class_session", db.metadata,
    Column("id", Integer, primary_key=True),
    Column("code", String(12), nullable=True))
db.metadata.create_all(engine)
try:
    with engine.begin() as conn:
        conn.execute(insert(class_session).values(id=1, code=None))
except IntegrityError:
    pass  # Existing database/session survives a server restart.
store = quiz.Store()
quiz_executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix="quiz-prep")
quiz_jobs = {}
job_lock = threading.Lock()

pools = weekly.WeeklyPools(engine, quiz_sessions, class_session, store)

app = FastAPI(title="JAMB Practice Quiz")

@app.exception_handler(weekly.WeeklyError)
async def weekly_error(request, exc):
    return JSONResponse(status_code=409, content={'detail': str(exc)})

@app.exception_handler(quiz.TopicsConfigurationError)
async def topics_error(request, exc):
    return JSONResponse(status_code=503, content={"detail": str(exc)})

@app.on_event('startup')
def start_weekly_scheduler():
    pools.remove_legacy_sessions()
    pools.recover_and_start()

@app.on_event('shutdown')
def stop_weekly_scheduler():
    pools.shutdown()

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
    session_code: str = Field(default='', max_length=32)
    mode: Literal['practice', 'test'] = 'test'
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

def active_session_code():
    with engine.connect() as conn:
        return conn.execute(select(class_session.c.code).where(class_session.c.id == 1)).scalar_one()


def require_session(code: str):
    active = active_session_code()
    supplied = db.clean_code(code)
    if not active:
        raise HTTPException(403, 'The teacher has not opened a session. Please wait for your teacher.')
    if not hmac.compare_digest(supplied.encode(), active.encode()):
        raise HTTPException(403, 'Wrong session code. Ask your teacher for the current code.')
    return active


@app.get('/api/teacher/session')
def session_status(x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    try:
        pools.current()
    except weekly.WeeklyError as exc:
        return {'open': False, 'code': None, 'message': str(exc)}
    code = active_session_code()
    return {'open': bool(code), 'code': code}


@app.post('/api/teacher/session/open')
def open_session(x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    with job_lock:
        cycle = pools.current()
        if cycle['practice_only']:
            raise HTTPException(409, 'This week is practice only. Tests will be available in the next test week.')
        old = active_session_code()
        code = db.new_code()
        while code == old:
            code = db.new_code()
        with engine.begin() as conn:
            conn.execute(update(class_session).where(class_session.c.id == 1).values(code=code))
    return {'open': True, 'code': code}


@app.post('/api/teacher/session/close')
def close_session(x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    with job_lock:
        with engine.begin() as conn:
            conn.execute(update(class_session).where(class_session.c.id == 1).values(code=None))
    return {'open': False, 'code': None}


@app.get('/api/health')
def health():
    return {'status': 'ok'}

@app.get('/api/config')
def config():
    cycle = pools.current()
    weeks = quiz.load_weeks()
    return {'weeks': weeks, 'current_week': cycle['week_label'],
            'cycle_start': cycle['start'], 'cycle_expires_at': cycle['expires_at'].isoformat() + 'Z',
            'seconds': quiz.TIME_PER_QUESTION, 'max_subjects': quiz.MAX_SUBJECTS,
            'registration_open': False, 'practice_only': cycle['practice_only']}

@app.post('/api/login')
def login(data: Login):
    s = student(data.code)
    return {'name': s['name'], 'code': s['code']}

@app.post('/api/register')
def register(data: Registration):
    raise HTTPException(403, 'New registration is closed. Only existing students can sign in.')

@app.post('/api/quiz')
def start(data: Start, x_student_code: str | None = Header(default=None)):
    s = student(x_student_code)
    cycle = pools.current()
    week = pools.syllabus(cycle)
    if data.mode == 'test' and cycle['practice_only']:
        raise HTTPException(403, 'This week is practice only; tests are not available.')
    if data.week != cycle['week_label']:
        raise HTTPException(409, 'Only the current class week is available. Refresh the page.')
    if not data.subjects or len(data.subjects) > quiz.MAX_SUBJECTS or len(set(data.subjects)) != len(data.subjects) or any(not week['subjects'].get(subject) for subject in data.subjects):
        raise HTTPException(400, 'Please select up to four subjects with topics for this week.')
    job_id = str(uuid.uuid4())
    with job_lock:
        session_code = require_session(data.session_code) if data.mode == 'test' else None
        # Fail before creating a job if a partition isn't ready or is too small.
        for subject in data.subjects:
            pools.select_questions(cycle, subject, data.mode, data.count)
        # Discard old completed jobs; running work is never discarded.
        now = time.time()
        for key in [key for key, job in quiz_jobs.items() if job['status'] != 'preparing' and now - job['updated'] > 3600]:
            del quiz_jobs[key]
        if sum(job['status'] == 'preparing' for job in quiz_jobs.values()) >= 30:
            raise HTTPException(503, 'Too many quizzes are being prepared. Please try again shortly.')
        quiz_jobs[job_id] = {'student_id': s['id'], 'session_code': session_code, 'status': 'preparing', 'updated': now,
                             'subjects_topics': {subject: list(week['subjects'][subject]) for subject in data.subjects},
                             'week_label': week['label'], 'cycle_start': cycle['start'], 'cycle_revision': cycle['revision'], 'mode': data.mode,
                             'progress': {'total': len(data.subjects) * data.count, 'prepared': 0, 'current_subject': None,
                                          'subjects': [{'subject': subject, 'prepared': 0, 'total': data.count} for subject in data.subjects]}}
    quiz_executor.submit(prepare_quiz, job_id, s['id'], week, data.subjects, data.count)
    return {'job_id': job_id}


def job_topics_current(job):
    cycle = pools.current()
    if cycle['start'] != job['cycle_start'] or cycle['revision'] != job['cycle_revision']:
        return False
    week = pools.syllabus(cycle)
    return week['label'] == job['week_label'] and all(week['subjects'].get(subject) == topics and bool(topics)
                              for subject, topics in job['subjects_topics'].items())


def prepare_quiz(job_id, student_id, week, subjects, count):
    try:
        with job_lock:
            job = quiz_jobs[job_id]
            if not job_topics_current(job):
                raise weekly.WeeklyError('The class week changed. Please start again.')
            cycle = pools.current()
            mode = job['mode']
        questions = []
        for subject in subjects:
            questions.extend(pools.select_questions(cycle, subject, mode, count))
            with job_lock:
                job = quiz_jobs[job_id]
                if job['status'] != 'preparing':
                    return
                progress = job['progress']
                progress['current_subject'] = subject
                entry = next(item for item in progress['subjects'] if item['subject'] == subject)
                entry['prepared'] = count
                progress['prepared'] = sum(item['prepared'] for item in progress['subjects'])
                job['updated'] = time.time()
        uid = str(uuid.uuid4())
        result = {'id': uid, 'week': week['label'], 'mode': mode, 'seconds': quiz.TIME_PER_QUESTION,
                  'expires_at': cycle['expires_at'].isoformat() + 'Z',
                  'questions': [{k: v for k, v in q.items() if k not in ('answer', 'explanation')} for q in questions]}
        with job_lock, pools.lock:
            job = quiz_jobs[job_id]
            if job['status'] != 'preparing':
                return
            if not job_topics_current(job):
                raise weekly.WeeklyError('The class week changed. Please start again.')
            if mode == 'test' and active_session_code() != job['session_code']:
                raise weekly.WeeklyError('The test session has closed. Ask your teacher for a new code.')
            with engine.begin() as conn:
                conn.execute(quiz_sessions.insert().values(id=uid, student_id=student_id, week_label=week['label'], questions=json.dumps(questions)))
                conn.execute(weekly.links.insert().values(quiz_id=uid, cycle_start=cycle['start'], revision=cycle['revision'], mode=mode, expires_at=cycle['expires_at']))
            job.update(status='ready', quiz=result, updated=time.time())
    except Exception as exc:
        with job_lock:
            job = quiz_jobs.get(job_id)
            if job and job['status'] == 'preparing':
                message = str(exc) if isinstance(exc, weekly.WeeklyError) else 'Could not prepare the quiz. Please ask your teacher.'
                job.update(status='failed', message=message, updated=time.time())


@app.get('/api/quiz/jobs/{job_id}')
def quiz_job(job_id: str, x_student_code: str | None = Header(default=None)):
    s = student(x_student_code)
    with job_lock:
        job = quiz_jobs.get(job_id)
        if not job or job['student_id'] != s['id']:
            raise HTTPException(404, 'Preparation expired or the server restarted. Please start again.')
        if job['mode'] == 'test':
            require_session(job['session_code'])
        if not job_topics_current(job):
            raise HTTPException(409, 'The weekly topics changed while preparing. Please start again.')
        # Copy nested progress while locked; the worker may update it concurrently.
        return json.loads(json.dumps({key: value for key, value in job.items() if key not in ('student_id', 'updated', 'session_code', 'subjects_topics', 'week_label', 'cycle_start', 'cycle_revision')}))

@app.post('/api/quiz/{quiz_id}/submit')
def submit(quiz_id: str, data: Submit, x_student_code: str | None = Header(default=None)):
    s = student(x_student_code)
    with pools.lock:
        cycle = pools.current()  # Purges expired questions and attempts first.
        with engine.begin() as conn:
            link = conn.execute(select(weekly.links).where(weekly.links.c.quiz_id == quiz_id)).mappings().first()
            if not link or link['cycle_start'] != cycle['start'] or link['revision'] != cycle['revision'] or link['expires_at'] <= weekly.utc_naive():
                raise HTTPException(410, 'This quiz expired or the teacher changed the week. Its answers can no longer be submitted.')
            row = conn.execute(select(quiz_sessions).where(quiz_sessions.c.id == quiz_id, quiz_sessions.c.student_id == s['id']).with_for_update()).mappings().first()
            if not row:
                raise HTTPException(404, 'Quiz not found for this student.')
            if row['result']:
                return json.loads(row['result'])
            questions = json.loads(row['questions'])
            if len(data.answers) != len(questions) or any(a is not None and (type(a) is not int or a not in range(4)) for a in data.answers):
                raise HTTPException(400, 'Invalid answers.')
            per, review = {}, []
            for q, answer in zip(questions, data.answers):
                correct, total = per.get(q['subject'], (0, 0))
                per[q['subject']] = (correct + int(answer == q['answer']), total + 1)
                review.append({**q, 'selected': answer})
            result = {'week': row['week_label'], 'mode': link['mode'], 'expires_at': link['expires_at'].isoformat() + 'Z', 'subjects': per, 'review': review}
            if weekly.utc_naive() >= link['expires_at']:
                raise HTTPException(410, 'This quiz has expired and cannot be submitted.')
            claimed = conn.execute(update(quiz_sessions).where(quiz_sessions.c.id == quiz_id, quiz_sessions.c.result.is_(None)).values(result=json.dumps(result)))
            if not claimed.rowcount:
                return json.loads(conn.execute(select(quiz_sessions.c.result).where(quiz_sessions.c.id == quiz_id)).scalar_one())
            if link['mode'] == 'test':
                conn.execute(db.attempts.insert(), [{'attempt_uid': quiz_id, 'student_id': s['id'], 'week_label': row['week_label'], 'subject': subject, 'correct': c, 'total': t, 'taken_at': db._now()} for subject, (c, t) in per.items()])
            return result

@app.get('/api/scores')
def scores(x_student_code: str | None = Header(default=None)):
    s = student(x_student_code)
    df = db.load_attempts(engine, s['id'])
    if df.empty:
        return []
    return db.attempt_log(df).fillna('').to_dict(orient='records')

class WeeklySelect(BaseModel):
    week: str
    reset: bool = False
    cutoff: datetime | None = None
    practice_only: bool = False

class WeeklyGenerate(BaseModel):
    subject: str
    target: int = Field(default=100, ge=50, le=100)
    reserved: int = Field(default=20, ge=0, le=90)

@app.get('/api/teacher/weekly')
def teacher_weekly(x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    try:
        result = pools.status()
    except weekly.WeeklyError as exc:
        result = {'week': None, 'subjects': [], 'error': str(exc), 'automatic': weekly.AUTO_GENERATE}
    result['weeks'] = [w['label'] for w in quiz.load_weeks()]
    return result

@app.post('/api/teacher/weekly/week')
def teacher_choose_week(data: WeeklySelect, x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    if data.cutoff is not None and data.cutoff.tzinfo is None:
        raise HTTPException(400, 'Include a timezone offset in the reset time.')
    pools.select_week(data.week, reset=data.reset, cutoff=data.cutoff, practice_only=data.practice_only)
    return pools.status()

@app.post('/api/teacher/weekly/generate')
def teacher_generate_weekly(data: WeeklyGenerate, x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    return pools.request_generation(data.subject, data.target, data.reserved)

@app.get('/api/teacher')
def teacher_dashboard(x_teacher_password: str | None = Header(default=None)):
    teacher(x_teacher_password)
    students = db.load_students(engine)
    attempts = db.load_attempts(engine)
    order = {w['label']: i + 1 for i, w in enumerate(quiz.load_weeks())}
    weekly = db.weekly_table(attempts, order, quiz.WEEK_SCORE_MODE)
    summary = db.class_summary(students, attempts, weekly) if not students.empty else students
    session_code = active_session_code()
    return {'students': json.loads(summary.to_json(orient='records', date_format='iso')), 'weekly': json.loads(weekly.to_json(orient='records', date_format='iso')), 'session': {'open': bool(session_code), 'code': session_code}}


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
