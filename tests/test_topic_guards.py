import json
from types import SimpleNamespace
import pytest
import quiz_engine as quiz


def item(topic='Number bases', question='What is 10 in base 2?'):
    return {'topic': topic, 'question': question, 'options': ['2', '3', '4', '5'],
            'correct_index': 0, 'explanation': 'Binary 10 equals 2.'}


def test_only_assigned_topic_labels_and_valid_structure_are_accepted():
    candidates = [item(), item('Sets', 'Another question?'), item('', 'Missing topic?'),
                  item('number bases', 'Different case?'), item(' Number bases ', 'Whitespace?'),
                  {**item(question='Missing explanation?'), 'explanation': ''},
                  {**item(question='Bad index?'), 'correct_index': True},
                  {**item(question='Bad options?'), 'options': 'ABCD'}, None]
    accepted = quiz.clean_questions(candidates, 'Mathematics', ['Number bases'])
    assert len(accepted) == 3
    assert all(q['topic'] == 'Number bases' for q in accepted)
    assert quiz.clean_questions([item()], 'Mathematics', []) == []


def test_empty_or_unreadable_syllabus_never_falls_back_to_full_syllabus(monkeypatch, tmp_path):
    path = tmp_path / 'topics.json'
    monkeypatch.setattr(quiz, 'TOPICS_FILE', str(path))
    with pytest.raises(quiz.TopicsConfigurationError):
        quiz.load_weeks()
    path.write_text('{broken')
    with pytest.raises(quiz.TopicsConfigurationError):
        quiz.load_weeks()
    path.write_text('{"weeks": []}')
    with pytest.raises(quiz.TopicsConfigurationError):
        quiz.load_weeks()
    with pytest.raises(quiz.TopicsConfigurationError):
        quiz.build_quiz(quiz.Store(), {'label':'Week 1','subjects':{'Mathematics':[]}}, ['Mathematics'], 5)


def test_old_pool_entries_cannot_be_drawn(monkeypatch):
    store = quiz.Store()
    week = {'label':'Week 1', 'subjects':{'Mathematics':['Number bases']}}
    topics = week['subjects']['Mathematics']
    key = quiz.pool_key(week, 'Mathematics', topics)
    store.pools[key] = [{'question':'Old entry','topic':topics[0]}]
    monkeypatch.setattr(quiz, 'extend_pool', lambda *args: None)
    with pytest.raises(quiz.QuestionPreparationError):
        quiz.get_questions(store, week, 'Mathematics', topics, 1)
    assert store.pools[key] == []


def test_strict_prompt_and_single_generation_call(monkeypatch):
    calls = []
    def create(**kwargs):
        calls.append(kwargs)
        payload = {'questions':[item(question='Correct topic?'), item('Sets', 'Wrong topic?')]}
        return SimpleNamespace(usage=SimpleNamespace(total_tokens=100), choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(quiz, 'Groq', lambda **kwargs: client)
    questions = quiz.generate_batch(quiz.Store(), {'label':'Week 1'}, 'Mathematics', ['Number bases'])
    assert len(calls) == 1
    assert 'STRICT boundary' in calls[0]['messages'][0]['content']
    assert 'Number bases' in calls[0]['messages'][1]['content']
    assert [q['question'] for q in questions] == ['Correct topic?']
    assert questions[0]['_topic_guard'] == 'weekly-prompt-v3'


def test_top_up_until_enough_distinct_questions(monkeypatch):
    week = {'label':'Week 1', 'subjects':{'Mathematics':['Number bases']}}
    store = quiz.Store()
    calls = []
    def batch(store, week, subject, topics):
        calls.append(1)
        numbers = {1:[1,2], 2:[2,3], 3:[4,5]}[len(calls)]
        good = [{'subject':subject,'topic':topics[0],'question':f'Q{i}','_topic_guard':'weekly-prompt-v3'} for i in numbers]
        return good + [{'subject':subject,'topic':'Sets','question':'Off topic','_topic_guard':'weekly-prompt-v3'}]
    monkeypatch.setattr(quiz, 'generate_batch', batch)
    progress = []
    questions = quiz.get_questions(store, week, 'Mathematics', ['Number bases'], 5, progress.append)
    assert len(calls) == 3
    assert len(questions) == 5 and len({q['question'] for q in questions}) == 5
    assert all(q['topic'] == 'Number bases' and '_topic_guard' not in q for q in questions)
    assert progress == [0,2,3,5]


def test_shortfall_or_budget_exhaustion_fails_without_serving_fewer(monkeypatch):
    week = {'label':'Week 1', 'subjects':{'Mathematics':['Number bases']}}
    store = quiz.Store()
    calls = []
    def batch(*args):
        calls.append(1)
        return [{'subject':'Mathematics','topic':'Number bases','question':'Repeated','_topic_guard':'weekly-prompt-v3'}]
    monkeypatch.setattr(quiz, 'MAX_PREPARATION_BATCHES', 3)
    monkeypatch.setattr(quiz, 'generate_batch', batch)
    with pytest.raises(quiz.QuestionPreparationError, match='Only 1'):
        quiz.get_questions(store, week, 'Mathematics', ['Number bases'], 5)
    assert len(calls) == 3
    def budget(*args):
        raise quiz.BudgetExceeded()
    monkeypatch.setattr(quiz, 'generate_batch', budget)
    with pytest.raises(quiz.QuestionPreparationError, match='allowance'):
        quiz.get_questions(quiz.Store(), week, 'Mathematics', ['Number bases'], 5)


def test_rate_limit_retry_wait_is_bounded():
    error = Exception('rate limited')
    error.status_code = 429
    error.response = SimpleNamespace(headers={'retry-after':'30'})
    assert quiz.retry_delay(error) == 30
    error.response.headers['retry-after'] = '9999'
    assert quiz.retry_delay(error) == 60
    error.response.headers['retry-after'] = 'invalid'
    assert quiz.retry_delay(error) == 10
    assert quiz.retry_delay(ConnectionError()) == 2
