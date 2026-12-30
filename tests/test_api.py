import os
import tempfile
import time
from datetime import datetime, timedelta, timezone

# Configure before import; production database and Groq are never touched.
tmp = tempfile.TemporaryDirectory()
os.environ['DATABASE_URL'] = 'sqlite:///' + tmp.name + '/test.db'
os.environ['GROQ_API_KEY'] = 'test-key'
os.environ['FACILITATOR_PASSWORD'] = 'teacher-test'
os.environ['WEEKLY_AUTO_GENERATE'] = '0'

from fastapi.testclient import TestClient
from sqlalchemy import select, update
import db
import server
import weekly

client = TestClient(server.app)
TEACHER = {'X-Teacher-Password': 'teacher-test'}


def student(name):
    code = db.register_student(server.engine, name)['code']
    return {'X-Student-Code': code}


def wait_job(job, headers):
    for _ in range(200):
        response = client.get('/api/quiz/jobs/' + job, headers=headers)
        assert response.status_code == 200, response.text
        if response.json()['status'] != 'preparing':
            return response.json()
        time.sleep(.01)
    raise AssertionError('quiz job timed out')


def seed(subject, target=50, reserved=20):
    cycle = server.pools.current()
    week = server.pools.syllabus(cycle)
    topic = week['subjects'][subject][0]
    with server.engine.begin() as conn:
        conn.execute(weekly.batches.insert().values(cycle_start=cycle['start'], revision=cycle['revision'], subject=subject, target=target, reserved=reserved, status='ready', updated_at=db._now()))
        import json
        for i in range(target):
            q = {'subject': subject, 'topic': topic, 'question': f'{subject} question {i}', 'options': ['A','B','C','D'], 'answer': 1, 'explanation': 'B'}
            conn.execute(weekly.questions.insert().values(id=f'{subject}-{i}', cycle_start=cycle['start'], revision=cycle['revision'], subject=subject, topic=topic, scope='test' if i < reserved else 'practice', fingerprint=f'{subject}-{i}', content=json.dumps(q)))
    return cycle


def choose_reset(label='Week 3'):
    response = client.post('/api/teacher/weekly/week', headers=TEACHER, json={'week': label, 'reset': True})
    assert response.status_code == 200, response.text


def test_registration_closed_and_existing_student_login():
    assert client.post('/api/register', json={'name': 'No New Student', 'access_code': 'anything'}).status_code == 403
    headers = student('Existing Student')
    assert client.post('/api/login', json={'code': headers['X-Student-Code']}).status_code == 200
    assert client.get('/api/config').json()['current_week'] in ('Week 2', 'Week 3', 'Week 4', 'Week 5', 'Week 6', 'Week 7', 'Week 8', 'Week 9', 'Week 10', 'Week 11', 'Week 12')
    assert client.get('/api/teacher/weekly').status_code == 401
    assert client.post('/api/teacher/session/open').status_code == 401


def test_separate_pools_code_gate_submission_and_scores():
    choose_reset()
    headers = student('Pool Student')
    week = server.pools.syllabus(server.pools.current())
    subject = next(s for s, topics in week['subjects'].items() if topics)
    seed(subject)
    base = {'week': week['label'], 'subjects': [subject], 'count': 5}
    assert client.post('/api/quiz', headers=headers, json={**base, 'mode': 'test'}).status_code == 403
    practice = client.post('/api/quiz', headers=headers, json={**base, 'mode': 'practice'})
    assert practice.status_code == 200, practice.text
    p = wait_job(practice.json()['job_id'], headers)
    assert p['status'] == 'ready' and p['progress']['prepared'] == 5
    code = client.post('/api/teacher/session/open', headers=TEACHER).json()['code']
    assert client.post('/api/quiz', headers=headers, json={**base, 'mode': 'test', 'session_code': 'wrong'}).status_code == 403
    response = client.post('/api/quiz', headers=headers, json={**base, 'mode': 'test', 'session_code': code})
    t = wait_job(response.json()['job_id'], headers)
    assert t['status'] == 'ready'
    assert set(q['question'] for q in p['quiz']['questions']).isdisjoint(q['question'] for q in t['quiz']['questions'])
    assert 'answer' not in t['quiz']['questions'][0]
    assert client.post('/api/teacher/session/close', headers=TEACHER).status_code == 200
    # Delivered quizzes remain valid until the weekly deadline.
    purl = '/api/quiz/' + p['quiz']['id'] + '/submit'
    turl = '/api/quiz/' + t['quiz']['id'] + '/submit'
    assert client.post(purl, headers=headers, json={'answers':[1]*5}).status_code == 200
    assert client.get('/api/scores', headers=headers).json() == []
    first = client.post(turl, headers=headers, json={'answers':[1,None,None,None,None]})
    assert first.status_code == 200 and first.json()['subjects'][subject] == [1,5]
    assert client.post(turl, headers=headers, json={'answers':[0]*5}).json() == first.json()
    assert len(client.get('/api/scores', headers=headers).json()) == 1


def test_expiry_purges_old_content_and_rejects_unsent():
    choose_reset()
    headers = student('Expiry Student')
    week = server.pools.syllabus(server.pools.current())
    subject = next(s for s, topics in week['subjects'].items() if topics)
    cycle = seed(subject)
    response = client.post('/api/quiz', headers=headers, json={'week':week['label'], 'subjects':[subject], 'count':5, 'mode':'practice'})
    q = wait_job(response.json()['job_id'], headers)['quiz']
    # Simulate a Monday boundary with persisted rows that have expired.
    past = db._now() - timedelta(seconds=1)
    with server.engine.begin() as conn:
        conn.execute(update(weekly.cycles).where(weekly.cycles.c.start == cycle['start']).values(expires_at=past))
        conn.execute(update(weekly.links).where(weekly.links.c.quiz_id == q['id']).values(expires_at=past))
    assert client.post('/api/quiz/'+q['id']+'/submit', headers=headers, json={'answers':[1]*5}).status_code == 410
    with server.engine.connect() as conn:
        assert not conn.execute(select(weekly.questions).where(weekly.questions.c.cycle_start == cycle['start'])).first()
        assert not conn.execute(select(server.quiz_sessions).where(server.quiz_sessions.c.id == q['id'])).first()
    start, expiry = weekly.cycle_window(datetime(2027, 1, 2, 22, 59, tzinfo=timezone.utc))
    assert start == '2026-12-27' and expiry == datetime(2027, 1, 2, 23)
    assert weekly.cycle_window(datetime(2027, 1, 2, 23, tzinfo=timezone.utc))[0] == '2027-01-03'


def test_teacher_override_invalidates_quizzes_and_session():
    choose_reset()
    headers = student('Override Student')
    week = server.pools.syllabus(server.pools.current())
    subject = next(s for s, topics in week['subjects'].items() if topics)
    seed(subject)
    code = client.post('/api/teacher/session/open', headers=TEACHER).json()['code']
    response = client.post('/api/quiz', headers=headers, json={'week':week['label'], 'subjects':[subject], 'count':5, 'mode':'test', 'session_code':code})
    job = response.json()['job_id']
    q = wait_job(job, headers)['quiz']
    choose_reset('Week 4')
    assert client.get('/api/teacher/session', headers=TEACHER).json()['open'] is False
    assert client.get('/api/quiz/jobs/'+job, headers=headers).status_code in (403,409)
    assert client.post('/api/quiz/'+q['id']+'/submit', headers=headers, json={'answers':[1]*5}).status_code == 410
    assert client.get('/api/config').json()['current_week'] == 'Week 4'
    choose_reset()


def test_generation_persists_unique_disjoint_partitions_and_retry(monkeypatch):
    choose_reset()
    week = server.pools.syllabus(server.pools.current())
    subject = next(s for s, topics in week['subjects'].items() if topics)
    counter = iter(range(10000))
    def batch(store, week, subject, topics):
        return [{'subject':subject,'topic':topics[0], 'question':f'Generated {next(counter)}', 'options':['A','B','C','D'], 'answer':1, 'explanation':'B', '_topic_guard':'weekly-prompt-v3'} for _ in range(10)]
    monkeypatch.setattr(server.quiz, 'generate_batch', batch)
    response = client.post('/api/teacher/weekly/generate', headers=TEACHER, json={'subject':subject,'target':50,'reserved':20})
    assert response.status_code == 200, response.text
    for _ in range(200):
        row = next(r for r in client.get('/api/teacher/weekly', headers=TEACHER).json()['subjects'] if r['subject'] == subject)
        if row['status'] not in ('queued','generating'): break
        time.sleep(.01)
    assert row['status'] == 'ready', row
    assert (row['practice'],row['test'],row['draft']) == (30,20,0)
    assert client.post('/api/teacher/weekly/generate', headers=TEACHER, json={'subject':subject,'target':50,'reserved':20}).status_code == 409
    cycle = server.pools.current()
    a = server.pools.select_questions(cycle, subject, 'practice', 10)
    b = server.pools.select_questions(cycle, subject, 'test', 10)
    assert set(q['question'] for q in a).isdisjoint(q['question'] for q in b)


def test_week_progression_and_exhaustion():
    start, _ = weekly.cycle_window()
    setting = {'anchor_start':start, 'anchor_week':'Week 3'}
    from datetime import date
    next_week = (date.fromisoformat(start)+timedelta(days=7)).isoformat()
    assert server.pools._mapped_week(setting, next_week)['label'] == 'Week 4'
    import pytest
    with pytest.raises(weekly.WeeklyError):
        server.pools._mapped_week(setting, (date.fromisoformat(start)+timedelta(days=700)).isoformat())


def test_failed_generation_resumes_without_losing_drafts(monkeypatch):
    choose_reset()
    week = server.pools.syllabus(server.pools.current())
    subject = next(s for s, topics in week['subjects'].items() if topics)
    serial = iter(range(10000))
    calls = {'n': 0}
    def generate(store, week, subject, topics):
        calls['n'] += 1
        if calls['n'] == 2:
            raise RuntimeError('simulated interruption')
        return [{'subject':subject, 'topic':topics[0], 'question':f'Resume {next(serial)}', 'options':['A','B','C','D'], 'answer':1, 'explanation':'B', '_topic_guard':'weekly-prompt-v3'} for _ in range(10)]
    monkeypatch.setattr(server.quiz, 'generate_batch', generate)
    payload = {'subject':subject, 'target':50, 'reserved':20}
    def await_finish():
        for _ in range(200):
            row = next(r for r in client.get('/api/teacher/weekly', headers=TEACHER).json()['subjects'] if r['subject'] == subject)
            if row['status'] not in ('queued','generating'): return row
            time.sleep(.01)
        raise AssertionError('generation did not finish')
    assert client.post('/api/teacher/weekly/generate', headers=TEACHER, json=payload).status_code == 200
    row = await_finish()
    assert row['status'] == 'failed' and row['draft'] == 10
    assert client.post('/api/teacher/weekly/generate', headers=TEACHER, json={**payload,'target':60}).status_code == 409
    assert client.post('/api/teacher/weekly/generate', headers=TEACHER, json=payload).status_code == 200
    row = await_finish()
    assert row['status'] == 'ready' and (row['practice'],row['test']) == (30,20)


def test_temporary_week2_practice_and_sunday_transition(monkeypatch, tmp_path):
    from sqlalchemy import create_engine
    engine = create_engine('sqlite:///' + str(tmp_path / 'schedule.db'), connect_args={'check_same_thread':False})
    local = weekly.WeeklyPools(engine, server.quiz_sessions, server.class_session, server.store)
    with engine.begin() as conn:
        conn.execute(server.class_session.insert().values(id=1, code='OLD'))
    clock = {'now': datetime(2026, 12, 30, 12, tzinfo=timezone.utc)}
    monkeypatch.setattr(weekly, 'now_utc', lambda: clock['now'])
    first = local.current()
    assert first['week_label'] == 'Week 2' and first['practice_only'] is True
    assert first['expires_at'] == datetime(2027, 1, 2, 23)
    subject = next(s for s, topics in local.syllabus(first)['subjects'].items() if topics)
    import pytest
    with pytest.raises(weekly.WeeklyError, match='practice only'):
        local.select_questions(first, subject, 'test', 5)
    clock['now'] = datetime(2027, 1, 2, 22, 59, tzinfo=timezone.utc)
    assert local.current()['week_label'] == 'Week 2'
    clock['now'] = datetime(2027, 1, 2, 23, tzinfo=timezone.utc)
    next_cycle = local.current()
    assert next_cycle['week_label'] == 'Week 3' and not next_cycle['practice_only']
    assert next_cycle['expires_at'] == datetime(2027, 1, 9, 23)
    clock['now'] = datetime(2027, 1, 17, 0, tzinfo=timezone.utc)
    assert local.current()['week_label'] == 'Week 5'


def test_teacher_custom_cutoff_and_expired_time_rejected():
    choose_reset('Week 2')
    future = (weekly.now_utc() + timedelta(days=2)).isoformat()
    res = client.post('/api/teacher/weekly/week', headers=TEACHER, json={'week':'Week 2','cutoff':future,'practice_only':True})
    assert res.status_code == 200 and res.json()['practice_only'] is True
    assert client.post('/api/teacher/session/open', headers=TEACHER).status_code == 409
    headers = student('Practice Only')
    week = server.pools.syllabus(server.pools.current())
    subject = next(s for s, topics in week['subjects'].items() if topics)
    response = client.post('/api/quiz', headers=headers, json={'week':'Week 2','subjects':[subject], 'count':5,'mode':'test'})
    assert response.status_code == 403
    past = (weekly.now_utc() - timedelta(minutes=1)).isoformat()
    assert client.post('/api/teacher/weekly/week', headers=TEACHER, json={'week':'Week 3','cutoff':past}).status_code == 409
    assert client.get('/api/teacher/weekly', headers=TEACHER).json()['week'] == 'Week 2'
    assert client.post('/api/teacher/weekly/week', headers=TEACHER, json={'week':'Week 3','cutoff':'2028-01-01T00:00:00'}).status_code == 400
    choose_reset()
