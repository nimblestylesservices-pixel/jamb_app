import json
from types import SimpleNamespace

import pytest

import quiz_engine as quiz


def item(topic='Number bases', question='What is 10 in base 2?'):
    return {'topic': topic, 'question': question, 'options': ['2', '3', '4', '5'],
            'correct_index': 0, 'explanation': 'Binary 10 equals 2.'}


def client_with(data):
    def create(**kwargs):
        return SimpleNamespace(usage=SimpleNamespace(total_tokens=100),
                               choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(data)))])
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def test_label_and_structure_must_match_exactly():
    candidates = [item(), item('Sets', 'Another question?'), item('', 'Missing topic?'),
                  item('number bases', 'Different case?'), item(' Number bases', 'Whitespace?'),
                  {**item(question='Missing explanation?'), 'explanation': ''},
                  {**item(question='Bad index?'), 'correct_index': True},
                  {**item(question='Bad options?'), 'options': 'ABCD'}, None]
    accepted = quiz.clean_questions(candidates, 'Mathematics', ['Number bases'])
    assert len(accepted) == 1 and accepted[0]['topic'] == 'Number bases'
    assert quiz.clean_questions([item()], 'Mathematics', []) == []


def test_independent_review_rejects_mislabelled_or_uncertain_questions():
    questions = quiz.clean_questions([item(), item(question='Second?'), item(question='Third?')], 'Mathematics', ['Number bases'])
    reviews = {'reviews': [{'id': 0, 'topic': 'Number bases', 'in_scope': True},
                           {'id': 1, 'topic': 'Sets', 'in_scope': True},
                           {'id': 2, 'topic': '', 'in_scope': False}]}
    accepted = quiz.verify_topic_alignment(quiz.Store(), client_with(reviews), 'Mathematics', ['Number bases'], questions)
    assert [q['question'] for q in accepted] == [questions[0]['question']]
    assert accepted[0]['_topic_guard'] == 'weekly-review-v2'


@pytest.mark.parametrize('reviews', [
    {'reviews': []},
    {'reviews': [{'id': 0, 'topic': 'Number bases', 'in_scope': 'true'}]},
    {'reviews': [{'id': 1, 'topic': 'Number bases', 'in_scope': True}]},
    {'reviews': [{'id': 0, 'topic': 'Number bases', 'in_scope': True}, {'id': 0, 'topic': 'Number bases', 'in_scope': True}]},
    {},
])
def test_incomplete_malformed_or_duplicate_review_fails_closed(reviews):
    questions = quiz.clean_questions([item()], 'Mathematics', ['Number bases'])
    assert quiz.verify_topic_alignment(quiz.Store(), client_with(reviews), 'Mathematics', ['Number bases'], questions) == []


def test_model_failure_never_admits_candidates():
    question = quiz.clean_questions([item()], 'Mathematics', ['Number bases'])
    def fail(**kwargs):
        raise ConnectionError('review unavailable')
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fail)))
    with pytest.raises(ConnectionError):
        quiz.verify_topic_alignment(quiz.Store(), client, 'Mathematics', ['Number bases'], question)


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
        quiz.build_quiz(quiz.Store(), {'label': 'Week 1', 'subjects': {'Mathematics': []}}, ['Mathematics'], 5)


def test_unreviewed_pool_entries_cannot_be_drawn(monkeypatch):
    store = quiz.Store()
    week = {'label': 'Week 1', 'subjects': {'Mathematics': ['Number bases']}}
    topics = week['subjects']['Mathematics']
    key = quiz.pool_key(week, 'Mathematics', topics)
    store.pools[key] = [{'question': 'Unreviewed', 'topic': topics[0]}]
    monkeypatch.setattr(quiz, 'extend_pool', lambda *args: None)
    monkeypatch.setattr(quiz.time, 'sleep', lambda *args: None)
    with pytest.raises(RuntimeError):
        quiz.get_questions(store, week, 'Mathematics', topics, 1)
    assert store.pools[key] == []


def test_generation_pipeline_only_pools_reviewed_in_scope_items(monkeypatch):
    calls = []
    def create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            payload = {'questions': [item(question='On topic?'), item(question='Off topic?'), item('Sets', 'Bad label?')]}
        else:
            # Review is independent: the writer's topic labels are not included.
            submitted = json.loads(kwargs['messages'][1]['content'])
            assert all('topic' not in candidate for candidate in submitted['questions'])
            payload = {'reviews': [{'id': 0, 'topic': 'Number bases', 'in_scope': True},
                                   {'id': 1, 'topic': '', 'in_scope': False}]}
        return SimpleNamespace(usage=SimpleNamespace(total_tokens=100), choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(quiz, 'Groq', lambda **kwargs: client)
    monkeypatch.setattr(quiz, 'BATCH_SIZE', 1)
    pool = quiz.generate_batch(quiz.Store(), {'label': 'Week 1'}, 'Mathematics', ['Number bases'])
    assert [q['question'] for q in pool] == ['On topic?']
    assert pool[0]['_topic_guard'] == 'weekly-review-v2'
    assert len(calls) == 2


def test_top_up_until_enough_reviewed_questions(monkeypatch):
    week = {'label': 'Week 1', 'subjects': {'Mathematics': ['Number bases']}}
    store = quiz.Store()
    calls = []
    def batch(store, week, subject, topics):
        calls.append(1)
        # Include duplicates and a wrong-topic item; neither counts towards the target.
        numbers = {1: [1, 2], 2: [2, 3], 3: [4, 5]}[len(calls)]
        good = [{'subject': subject, 'topic': topics[0], 'question': f'Q{i}', '_topic_guard': 'weekly-review-v2'} for i in numbers]
        return good + [{'subject': subject, 'topic': 'Sets', 'question': 'Off topic', '_topic_guard': 'weekly-review-v2'}]
    monkeypatch.setattr(quiz, 'generate_batch', batch)
    progress = []
    questions = quiz.get_questions(store, week, 'Mathematics', ['Number bases'], 5, progress.append)
    assert len(calls) == 3
    assert len(questions) == 5 and len({q['question'] for q in questions}) == 5
    assert all(q['topic'] == 'Number bases' and '_topic_guard' not in q for q in questions)
    assert progress == [0, 2, 3, 5]


def test_shortfall_fails_after_bounded_generation_without_serving_fewer(monkeypatch):
    week = {'label': 'Week 1', 'subjects': {'Mathematics': ['Number bases']}}
    store = quiz.Store()
    calls = []
    def batch(*args):
        calls.append(1)
        return [{'subject': 'Mathematics', 'topic': 'Number bases', 'question': 'Repeated', '_topic_guard': 'weekly-review-v2'}]
    monkeypatch.setattr(quiz, 'MAX_PREPARATION_BATCHES', 3)
    monkeypatch.setattr(quiz, 'generate_batch', batch)
    with pytest.raises(RuntimeError, match='Only 1'):
        quiz.get_questions(store, week, 'Mathematics', ['Number bases'], 5)
    assert len(calls) == 3


def test_review_requires_a_different_model(monkeypatch):
    monkeypatch.setattr(quiz, 'TOPIC_REVIEW_MODEL', quiz.MODEL)
    with pytest.raises(quiz.TopicsConfigurationError, match='different models'):
        quiz.ensure_review_model()
    question = quiz.clean_questions([item()], 'Mathematics', ['Number bases'])
    with pytest.raises(quiz.TopicsConfigurationError):
        quiz.verify_topic_alignment(quiz.Store(), client_with({'reviews': []}), 'Mathematics', ['Number bases'], question)
