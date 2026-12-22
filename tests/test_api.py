import os
import tempfile
import time
import threading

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
    def build(*args, on_progress=None):
        on_progress(subject, 5)
        return [question] * 5
    monkeypatch.setattr(server.quiz, 'build_quiz', build)
    payload = {'week': week['label'], 'subjects': [subject], 'count': 5}
    assert client.post('/api/quiz', json=payload, headers=headers).status_code == 403
    assert client.post('/api/teacher/session/open').status_code == 401
    teacher_headers = {'X-Teacher-Password': 'teacher-test'}
    session_code = client.post('/api/teacher/session/open', headers=teacher_headers).json()['code']
    assert client.post('/api/quiz', json={**payload, 'session_code': 'WRONG'}, headers=headers).status_code == 403
    r = client.post('/api/quiz', json={**payload, 'session_code': session_code}, headers=headers)
    assert r.status_code == 200
    job_id = r.json()['job_id']
    assert client.get('/api/quiz/jobs/' + job_id).status_code == 401
    for _ in range(100):
        status = client.get('/api/quiz/jobs/' + job_id, headers=headers).json()
        if status['status'] != 'preparing':
            break
        time.sleep(.01)
    assert status['status'] == 'ready'
    assert status['progress']['prepared'] == status['progress']['total'] == 5
    assert status['progress']['subjects'][0]['subject'] == subject
    assert 'session_code' not in status
    data = status['quiz']
    assert client.post('/api/teacher/session/close', headers=teacher_headers).status_code == 200
    assert client.get('/api/quiz/jobs/' + job_id, headers=headers).status_code == 403
    # A quiz already delivered can still finish after the session is closed.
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


def test_session_rotation_and_live_progress(monkeypatch):
    code = client.post('/api/register', json={'name': 'Progress Student', 'access_code': 'class-test'}).json()['code']
    student_headers = {'X-Student-Code': code}
    teacher_headers = {'X-Teacher-Password': 'teacher-test'}
    week = client.get('/api/config').json()['weeks'][0]
    subjects = [k for k, v in week['subjects'].items() if v is not None][:2]
    current = client.post('/api/teacher/session/open', headers=teacher_headers).json()['code']
    entered, release = threading.Event(), threading.Event()
    def build(store, week, subjects, count, on_progress=None):
        on_progress(subjects[0], count)
        on_progress(subjects[1], 2)
        entered.set()
        assert release.wait(5)
        on_progress(subjects[1], count)
        return [{'subject': s, 'topic': '', 'question': 'Q?', 'options': ['A', 'B', 'C', 'D'], 'answer': 0, 'explanation': 'A'} for s in subjects for _ in range(count)]
    monkeypatch.setattr(server.quiz, 'build_quiz', build)
    job = client.post('/api/quiz', json={'week': week['label'], 'subjects': subjects, 'count': 5, 'session_code': current}, headers=student_headers).json()['job_id']
    try:
        assert entered.wait(3)
        progress = client.get('/api/quiz/jobs/' + job, headers=student_headers).json()['progress']
        assert progress['prepared'] == 7 and progress['total'] == 10
        assert [s['prepared'] for s in progress['subjects']] == [5, 2]
        assert progress['current_subject'] == subjects[1]
        next_code = client.post('/api/teacher/session/open', headers=teacher_headers).json()['code']
        assert next_code != current
        assert client.get('/api/quiz/jobs/' + job, headers=student_headers).status_code == 403
        assert client.post('/api/quiz', json={'week': week['label'], 'subjects': subjects, 'count': 5, 'session_code': current}, headers=student_headers).status_code == 403
    finally:
        release.set()
    assert client.post('/api/teacher/session/close', headers=teacher_headers).status_code == 200


def test_engine_reports_cached_and_batch_progress(monkeypatch):
    store = server.quiz.Store()
    week = {'label': 'W', 'subjects': {'Maths': ['Number bases']}}
    def extend(store, key, week, subject, topics):
        store.pools[key].extend({'subject': subject, 'question': str(i), 'topic': topics[0], '_topic_guard': 'weekly-review-v2'} for i in range(5))
    monkeypatch.setattr(server.quiz, 'extend_pool', extend)
    updates = []
    questions = server.quiz.build_quiz(store, week, ['Maths'], 5, on_progress=lambda subject, n: updates.append((subject, n)))
    assert len(questions) == 5
    assert updates[0] == ('Maths', 0) and updates[-1] == ('Maths', 5)
    updates.clear()
    server.quiz.build_quiz(store, week, ['Maths'], 5, on_progress=lambda subject, n: updates.append((subject, n)))
    assert updates[-1] == ('Maths', 5)


def test_early_submission_counts_remaining_questions_as_unanswered(monkeypatch):
    code = client.post('/api/register', json={'name': 'Early Student', 'access_code': 'class-test'}).json()['code']
    headers = {'X-Student-Code': code}
    teacher_headers = {'X-Teacher-Password': 'teacher-test'}
    session = client.post('/api/teacher/session/open', headers=teacher_headers).json()['code']
    week = client.get('/api/config').json()['weeks'][0]
    subject = next(k for k, v in week['subjects'].items() if v is not None)
    question = {'subject': subject, 'topic': '', 'question': 'Q?', 'options': ['A', 'B', 'C', 'D'], 'answer': 1, 'explanation': 'B'}
    def build(*args, on_progress=None):
        on_progress(subject, 5)
        return [question] * 5
    monkeypatch.setattr(server.quiz, 'build_quiz', build)
    job = client.post('/api/quiz', json={'week': week['label'], 'subjects': [subject], 'count': 5, 'session_code': session}, headers=headers).json()['job_id']
    for _ in range(100):
        result = client.get('/api/quiz/jobs/' + job, headers=headers).json()
        if result['status'] == 'ready':
            break
        time.sleep(.01)
    result = client.post('/api/quiz/' + result['quiz']['id'] + '/submit', json={'answers': [1, None, None, None, None]}, headers=headers)
    assert result.status_code == 200
    assert result.json()['subjects'][subject] == [1, 5]
    assert [entry['selected'] for entry in result.json()['review']] == [1, None, None, None, None]



def test_missing_topics_fail_closed_on_api(monkeypatch, tmp_path):
    monkeypatch.setattr(server.quiz, 'TOPICS_FILE', str(tmp_path / 'missing.json'))
    response = client.get('/api/config')
    assert response.status_code == 503
    assert 'topics' in response.json()['detail'].lower()


def test_week_topics_changed_during_preparation(monkeypatch):
    code = client.post('/api/register', json={'name': 'Topic Change Student', 'access_code': 'class-test'}).json()['code']
    student_headers = {'X-Student-Code': code}
    teacher_headers = {'X-Teacher-Password': 'teacher-test'}
    session = client.post('/api/teacher/session/open', headers=teacher_headers).json()['code']
    entered, release = threading.Event(), threading.Event()
    current = [{'label': 'W', 'start': '2026-01-01', 'subjects': {'Mathematics': ['Number bases']}}]
    monkeypatch.setattr(server.quiz, 'load_weeks', lambda: current)
    def build(store, week, subjects, count, on_progress=None):
        entered.set()
        assert release.wait(5)
        return [{'subject': 'Mathematics', 'topic': 'Number bases', 'question': 'Q', 'options': ['A','B','C','D'], 'answer': 0, 'explanation': 'A'}] * count
    monkeypatch.setattr(server.quiz, 'build_quiz', build)
    job = client.post('/api/quiz', json={'week': 'W', 'subjects': ['Mathematics'], 'count': 5, 'session_code': session}, headers=student_headers).json()['job_id']
    try:
        assert entered.wait(3)
        current[0] = {'label': 'W', 'start': '2026-01-01', 'subjects': {'Mathematics': ['Sets']}}
        assert client.get('/api/quiz/jobs/' + job, headers=student_headers).status_code == 409
    finally:
        release.set()


def test_student_quiz_automatically_tops_up_after_separate_ai_review(monkeypatch):
    from types import SimpleNamespace
    teacher_headers = {'X-Teacher-Password': 'teacher-test'}
    student_code = client.post('/api/register', json={'name': 'AI Review Student', 'access_code': 'class-test'}).json()['code']
    headers = {'X-Student-Code': student_code}
    session = client.post('/api/teacher/session/open', headers=teacher_headers).json()['code']
    week = client.get('/api/config').json()['weeks'][0]
    subject = next(s for s, topics in week['subjects'].items() if topics)
    topic = week['subjects'][subject][0]
    calls, batches = [], [0]
    def create(**kwargs):
        calls.append(kwargs['model'])
        if kwargs['model'] == server.quiz.MODEL:
            batches[0] += 1
            payload = {'questions': [{'question': f'Batch {batches[0]} item {i}', 'topic': topic,
                                      'options': ['A','B','C','D'], 'correct_index': 0, 'explanation': 'A is correct.'} for i in range(3)]}
        else:
            assert kwargs['model'] == server.quiz.TOPIC_REVIEW_MODEL != server.quiz.MODEL
            candidates = __import__('json').loads(kwargs['messages'][1]['content'])['questions']
            payload = {'reviews': [{'id': q['id'], 'topic': topic if q['id'] < 2 else '', 'in_scope': q['id'] < 2} for q in candidates]}
        return SimpleNamespace(usage=SimpleNamespace(total_tokens=100), choices=[SimpleNamespace(message=SimpleNamespace(content=__import__('json').dumps(payload)))])
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(server.quiz, 'Groq', lambda **kwargs: fake_client)
    monkeypatch.setattr(server.quiz, 'BATCH_SIZE', 3)
    monkeypatch.setattr(server.quiz, 'MAX_PREPARATION_BATCHES', 3)
    monkeypatch.setattr(server, 'store', server.quiz.Store())
    job = client.post('/api/quiz', json={'week':week['label'],'subjects':[subject],'count':5,'session_code':session}, headers=headers).json()['job_id']
    for _ in range(200):
        result = client.get('/api/quiz/jobs/' + job, headers=headers).json()
        if result['status'] != 'preparing':
            break
        time.sleep(.01)
    assert result['status'] == 'ready' and result['progress']['prepared'] == 5
    assert len(result['quiz']['questions']) == 5
    assert batches[0] == 3 and len(calls) == 6
    assert all(not q['question'].endswith('item 2') for q in result['quiz']['questions'])


def test_same_writer_and_reviewer_models_block_quiz(monkeypatch):
    teacher_headers = {'X-Teacher-Password': 'teacher-test'}
    code = client.post('/api/register', json={'name': 'Review Config Student', 'access_code': 'class-test'}).json()['code']
    session = client.post('/api/teacher/session/open', headers=teacher_headers).json()['code']
    week = client.get('/api/config').json()['weeks'][0]
    subject = next(s for s, topics in week['subjects'].items() if topics)
    monkeypatch.setattr(server.quiz, 'TOPIC_REVIEW_MODEL', server.quiz.MODEL)
    response = client.post('/api/quiz', json={'week':week['label'],'subjects':[subject],'count':5,'session_code':session}, headers={'X-Student-Code':code})
    assert response.status_code == 503 and 'different models' in response.json()['detail']
