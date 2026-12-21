import os
import tempfile
import time

# Set before importing server, which creates its engine at import time.
tmp = tempfile.TemporaryDirectory()
os.environ['DATABASE_URL'] = 'sqlite:///' + tmp.name + '/test.db'
os.environ['GROQ_API_KEY'] = 'test-key'
os.environ['FACILITATOR_PASSWORD'] = 'teacher-test'
os.environ['ACCESS_CODE'] = 'class-test'

from fastapi.testclient import TestClient
import server

client = TestClient(server.app)


def test_quiz_flow_and_idempotent_submission(monkeypatch):
    assert client.post('/api/register', json={'name': 'Test Student', 'access_code': 'bad'}).status_code == 403
    r = client.post('/api/register', json={'name': 'Test Student', 'access_code': 'class-test'})
    assert r.status_code == 200
    code = r.json()['code']
    assert client.post('/api/login', json={'code': code}).status_code == 200
    headers = {'X-Student-Code': code}
    config = client.get('/api/config').json()
    week = config['weeks'][0]
    subject = next(k for k, v in week['subjects'].items() if v is not None)
    question = {'subject': subject, 'topic': '', 'question': 'A question?', 'options': ['A', 'B', 'C', 'D'], 'answer': 1, 'explanation': 'Because B.'}
    monkeypatch.setattr(server.quiz, 'build_quiz', lambda *args: [question] * 5)
    r = client.post('/api/quiz', json={'week': week['label'], 'subjects': [subject], 'count': 5}, headers=headers)
    assert r.status_code == 200
    job_id = r.json()['job_id']
    assert client.get('/api/quiz/jobs/' + job_id).status_code == 401
    for _ in range(100):
        status = client.get('/api/quiz/jobs/' + job_id, headers=headers).json()
        if status['status'] != 'preparing':
            break
        time.sleep(.01)
    assert status['status'] == 'ready'
    data = status['quiz']
    assert 'answer' not in data['questions'][0] and 'explanation' not in data['questions'][0]
    url = '/api/quiz/' + data['id'] + '/submit'
    assert client.post(url, json={'answers': [0]}, headers=headers).status_code == 400
    assert client.post(url, json={'answers': [1]*5}).status_code == 401
    r = client.post(url, json={'answers': [1, 1, 0, None, 1]}, headers=headers)
    assert r.status_code == 200
    assert r.json()['subjects'][subject] == [3, 5]
    assert client.post(url, json={'answers': [0]*5}, headers=headers).json() == r.json()
    scores = client.get('/api/scores', headers=headers).json()
    assert len(scores) == 1 and scores[0]['Score'] == '3 / 5'
    assert client.get('/api/teacher').status_code == 401
    assert len(client.get('/api/teacher', headers={'X-Teacher-Password': 'teacher-test'}).json()['students']) == 1


def test_invalid_selection():
    config = client.get('/api/config').json()
    assert client.get('/').status_code == 200
    assert client.get('/sw.js').status_code == 200
    assert client.post('/api/quiz', json={'week': config['current_week'], 'subjects': [], 'count': 5}, headers={'X-Student-Code': 'bad'}).status_code == 401


def test_teacher_management():
    headers = {'X-Teacher-Password': 'teacher-test'}
    r = client.post('/api/register', json={'name': 'Other Student', 'access_code': 'class-test'})
    old_code = r.json()['code']
    overview = client.get('/api/teacher', headers=headers).json()
    student = next(s for s in overview['students'] if s['name'] == 'Other Student')
    sid = student['student_id']
    assert client.get(f'/api/teacher/details/{sid}').status_code == 401
    assert client.get(f'/api/teacher/details/{sid}', headers=headers).json()['student']['code'] == old_code
    assert len(client.get('/api/teacher/export', headers=headers).json()['attempts']) == 1
    assert client.post(f'/api/teacher/students/{sid}/reset-code').status_code == 401
    new_code = client.post(f'/api/teacher/students/{sid}/reset-code', headers=headers).json()['code']
    assert new_code != old_code
    assert client.post('/api/login', json={'code': old_code}).status_code == 401
    assert client.post('/api/login', json={'code': new_code}).status_code == 200
    assert client.delete(f'/api/teacher/students/{sid}', headers=headers).status_code == 200
    assert client.post('/api/login', json={'code': new_code}).status_code == 401
    assert client.post('/api/teacher/clear', headers=headers, json={'scope': 'scores', 'confirmation': 'wrong'}).status_code == 400
    assert client.post('/api/teacher/clear', headers={'X-Teacher-Password': 'wrong'}, json={'scope': 'scores', 'confirmation': 'RESET'}).status_code == 401
    assert client.post('/api/teacher/clear', headers=headers, json={'scope': 'scores', 'confirmation': 'RESET'}).json()['scores_removed'] == 1
    assert len(client.get('/api/teacher', headers=headers).json()['students']) == 1
    assert client.get('/api/teacher/export', headers=headers).json()['attempts'] == []
    assert client.post('/api/teacher/clear', headers=headers, json={'scope': 'everything', 'confirmation': 'RESET'}).json()['students_removed'] == 1
