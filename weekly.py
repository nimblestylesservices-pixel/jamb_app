"""Persistent, separate weekly practice and test question pools.

Times in the database are naive UTC; weeks end at midnight Monday in Lagos.
"""
import hashlib
import json
import os
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import Column, DateTime, Integer, String, Table, Text, UniqueConstraint, delete, insert, select, update

import db
import quiz_engine as quiz

LAGOS = ZoneInfo('Africa/Lagos')
DEFAULT_TARGET = 100
DEFAULT_TEST = 20
WEEKLY_BATCH_LIMIT = max(1, min(40, int(os.getenv('WEEKLY_BATCH_LIMIT', '20'))))
AUTO_GENERATE = os.getenv('WEEKLY_AUTO_GENERATE', '1').lower() not in ('0', 'false', 'no')

settings = Table('weekly_settings', db.metadata,
    Column('id', Integer, primary_key=True),
    Column('anchor_start', String(10), nullable=False),
    Column('anchor_week', String(60), nullable=False))
cycles = Table('weekly_cycles', db.metadata,
    Column('start', String(10), primary_key=True),
    Column('week_label', String(60), nullable=False),
    Column('revision', String(36), nullable=False),
    Column('expires_at', DateTime, nullable=False))
batches = Table('weekly_batches', db.metadata,
    Column('cycle_start', String(10), primary_key=True),
    Column('subject', String(80), primary_key=True),
    Column('revision', String(36), nullable=False),
    Column('target', Integer, nullable=False),
    Column('reserved', Integer, nullable=False),
    Column('status', String(20), nullable=False),
    Column('message', Text, nullable=True),
    Column('updated_at', DateTime, nullable=False))
questions = Table('weekly_questions', db.metadata,
    Column('id', String(36), primary_key=True),
    Column('cycle_start', String(10), nullable=False, index=True),
    Column('revision', String(36), nullable=False),
    Column('subject', String(80), nullable=False),
    Column('topic', Text, nullable=False),
    Column('scope', String(12), nullable=False),
    Column('fingerprint', String(64), nullable=False),
    Column('content', Text, nullable=False),
    UniqueConstraint('cycle_start', 'fingerprint', name='uq_weekly_question'))
links = Table('weekly_quiz_links', db.metadata,
    Column('quiz_id', String(36), primary_key=True),
    Column('cycle_start', String(10), nullable=False, index=True),
    Column('revision', String(36), nullable=False),
    Column('mode', String(12), nullable=False),
    Column('expires_at', DateTime, nullable=False))


class WeeklyError(Exception):
    pass


def now_utc():
    return datetime.now(timezone.utc)


def cycle_window(now=None):
    local = (now or now_utc()).astimezone(LAGOS)
    monday = local.date() - timedelta(days=local.weekday())
    next_monday = datetime.combine(monday + timedelta(days=7), datetime.min.time(), tzinfo=LAGOS)
    return monday.isoformat(), next_monday.astimezone(timezone.utc).replace(tzinfo=None)


def utc_naive(now=None):
    return (now or now_utc()).astimezone(timezone.utc).replace(tzinfo=None)


class WeeklyPools:
    def __init__(self, engine, quiz_sessions, class_session, store):
        self.engine, self.quiz_sessions, self.class_session, self.store = engine, quiz_sessions, class_session, store
        self.lock = threading.RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='weekly-generation')
        self.submitted = set()
        self.stop_event = threading.Event()
        self.thread = None
        db.metadata.create_all(engine)

    def _weeks(self):
        return quiz.load_weeks()

    def _mapped_week(self, settings_row, cycle_start):
        weeks = self._weeks()
        labels = [w['label'] for w in weeks]
        if settings_row['anchor_week'] not in labels:
            raise WeeklyError('The selected week is not in topics.json. Ask your teacher to select a week.')
        from datetime import date
        delta = (date.fromisoformat(cycle_start) - date.fromisoformat(settings_row['anchor_start'])).days // 7
        index = labels.index(settings_row['anchor_week']) + delta
        if index < 0 or index >= len(weeks):
            raise WeeklyError('There is no next configured week. Ask your teacher to select a week.')
        return weeks[index]

    def _purge(self, conn, now):
        expired_links = select(links.c.quiz_id).where(links.c.expires_at <= now)
        conn.execute(delete(self.quiz_sessions).where(self.quiz_sessions.c.id.in_(expired_links)))
        conn.execute(delete(links).where(links.c.expires_at <= now))
        expired_cycles = select(cycles.c.start).where(cycles.c.expires_at <= now)
        conn.execute(delete(questions).where(questions.c.cycle_start.in_(expired_cycles)))
        conn.execute(delete(batches).where(batches.c.cycle_start.in_(expired_cycles)))
        conn.execute(delete(cycles).where(cycles.c.expires_at <= now))

    def current(self, now=None):
        start, expires = cycle_window(now)
        with self.lock:
            # Commit deletion independently, even if no next week is configured.
            with self.engine.begin() as conn:
                self._purge(conn, utc_naive(now))
            return self._current_after_purge(start, expires)

    def _current_after_purge(self, start, expires):
        with self.engine.begin() as conn:
            setting = conn.execute(select(settings).where(settings.c.id == 1)).mappings().first()
            if setting is None:
                labels = [w['label'] for w in self._weeks()]
                initial = os.getenv('WEEKLY_START_WEEK', 'Week 3')
                if initial not in labels:
                    raise WeeklyError('WEEKLY_START_WEEK is not in topics.json.')
                conn.execute(insert(settings).values(id=1, anchor_start=start, anchor_week=initial))
                setting = {'anchor_start': start, 'anchor_week': initial}
            row = conn.execute(select(cycles).where(cycles.c.start == start)).mappings().first()
            if row is None:
                week = self._mapped_week(setting, start)
                row = {'start': start, 'week_label': week['label'], 'revision': uuid.uuid4().hex, 'expires_at': expires}
                conn.execute(insert(cycles).values(**row))
                # A new week must have a new teacher session code.
                conn.execute(update(self.class_session).where(self.class_session.c.id == 1).values(code=None))
            return dict(row)

    def syllabus(self, cycle):
        week = next((w for w in self._weeks() if w['label'] == cycle['week_label']), None)
        if not week:
            raise WeeklyError('This week is not in topics.json. Ask your teacher to select another week.')
        return week

    def select_week(self, label, reset=False):
        with self.lock:
            if label not in [w['label'] for w in self._weeks()]:
                raise WeeklyError('Choose a week from topics.json.')
            try:
                cycle = self.current()
            except WeeklyError:
                start, expires = cycle_window()
                with self.engine.begin() as conn:
                    revision = uuid.uuid4().hex
                    row = conn.execute(select(settings).where(settings.c.id == 1)).first()
                    if row:
                        conn.execute(update(settings).where(settings.c.id == 1).values(anchor_start=start, anchor_week=label))
                    else:
                        conn.execute(insert(settings).values(id=1, anchor_start=start, anchor_week=label))
                    conn.execute(insert(cycles).values(start=start, week_label=label, revision=revision, expires_at=expires))
                    conn.execute(update(self.class_session).where(self.class_session.c.id == 1).values(code=None))
                return {'start': start, 'week_label': label, 'revision': revision, 'expires_at': expires}
            if cycle['week_label'] == label and not reset:
                return cycle
            with self.engine.begin() as conn:
                old_ids = select(links.c.quiz_id).where(links.c.cycle_start == cycle['start'])
                conn.execute(delete(self.quiz_sessions).where(self.quiz_sessions.c.id.in_(old_ids)))
                conn.execute(delete(links).where(links.c.cycle_start == cycle['start']))
                conn.execute(delete(questions).where(questions.c.cycle_start == cycle['start']))
                conn.execute(delete(batches).where(batches.c.cycle_start == cycle['start']))
                revision = uuid.uuid4().hex
                conn.execute(update(cycles).where(cycles.c.start == cycle['start']).values(week_label=label, revision=revision))
                conn.execute(update(settings).where(settings.c.id == 1).values(anchor_start=cycle['start'], anchor_week=label))
                conn.execute(update(self.class_session).where(self.class_session.c.id == 1).values(code=None))
            return {**cycle, 'week_label': label, 'revision': revision}

    def status(self):
        cycle = self.current()
        week = self.syllabus(cycle)
        with self.engine.connect() as conn:
            rows = conn.execute(select(batches).where(batches.c.cycle_start == cycle['start'], batches.c.revision == cycle['revision'])).mappings().all()
            counts = conn.execute(select(questions.c.subject, questions.c.scope).where(questions.c.cycle_start == cycle['start'], questions.c.revision == cycle['revision'])).all()
        by_subject = {r['subject']: dict(r) for r in rows}
        output = []
        for subject, topics in week['subjects'].items():
            if not topics:
                continue
            row = by_subject.get(subject)
            numbers = {scope: sum(1 for s, kind in counts if s == subject and kind == scope) for scope in ('draft', 'practice', 'test')}
            output.append({'subject': subject, 'topics': topics, 'status': row['status'] if row else 'not_started',
                           'target': row['target'] if row else DEFAULT_TARGET, 'reserved': row['reserved'] if row else DEFAULT_TEST,
                           'message': row['message'] if row else None, **numbers})
        return {'week': cycle['week_label'], 'cycle_start': cycle['start'], 'expires_at': cycle['expires_at'].isoformat() + 'Z', 'subjects': output, 'automatic': AUTO_GENERATE}

    def request_generation(self, subject, target=DEFAULT_TARGET, reserved=DEFAULT_TEST):
        if not 50 <= target <= 100 or not 10 <= reserved <= target - 10:
            raise WeeklyError('Choose 50–100 questions and reserve at least 10, leaving at least 10 for practice.')
        with self.lock:
            cycle = self.current()
            week = self.syllabus(cycle)
            if not week['subjects'].get(subject):
                raise WeeklyError('This subject has no topics for the current week.')
            with self.engine.begin() as conn:
                row = conn.execute(select(batches).where(batches.c.cycle_start == cycle['start'], batches.c.subject == subject)).mappings().first()
                if row and row['status'] == 'ready':
                    raise WeeklyError('This subject is already ready for the week. Changing the week clears the pools.')
                if row and row['status'] in ('queued', 'generating'):
                    raise WeeklyError('This subject is already being prepared.')
                if row and (row['target'] != target or row['reserved'] != reserved):
                    raise WeeklyError('Resume this subject with its original target and test reservation.')
                values = {'revision': cycle['revision'], 'target': target, 'reserved': reserved, 'status': 'queued', 'message': None, 'updated_at': utc_naive()}
                if row:
                    conn.execute(update(batches).where(batches.c.cycle_start == cycle['start'], batches.c.subject == subject).values(**values))
                else:
                    conn.execute(insert(batches).values(cycle_start=cycle['start'], subject=subject, **values))
            self._submit(cycle, subject)
            return self.status()

    def _submit(self, cycle, subject):
        key = (cycle['start'], cycle['revision'], subject)
        if key not in self.submitted:
            self.submitted.add(key)
            self.executor.submit(self._generate, dict(cycle), subject, key)

    def _valid(self, conn, cycle, subject):
        current_start, _ = cycle_window()
        if current_start != cycle['start']:
            return False
        row = conn.execute(select(cycles).where(cycles.c.start == cycle['start'], cycles.c.revision == cycle['revision'])).mappings().first()
        batch = conn.execute(select(batches).where(batches.c.cycle_start == cycle['start'], batches.c.subject == subject, batches.c.revision == cycle['revision'])).mappings().first()
        return bool(row and batch and batch['status'] in ('queued', 'generating'))

    def _generate(self, cycle, subject, key):
        try:
            with self.lock, self.engine.begin() as conn:
                if not self._valid(conn, cycle, subject):
                    return
                conn.execute(update(batches).where(batches.c.cycle_start == cycle['start'], batches.c.subject == subject).values(status='generating', updated_at=utc_naive()))
            week = self.syllabus(cycle)
            topics = list(week['subjects'][subject])
            for _ in range(WEEKLY_BATCH_LIMIT):
                with self.lock, self.engine.connect() as conn:
                    if not self._valid(conn, cycle, subject):
                        return
                    existing = conn.execute(select(questions.c.fingerprint).where(questions.c.cycle_start == cycle['start'], questions.c.subject == subject)).scalars().all()
                    batch = conn.execute(select(batches).where(batches.c.cycle_start == cycle['start'], batches.c.subject == subject)).mappings().one()
                    target = batch['target']
                if len(existing) >= target:
                    break
                if not quiz.get_api_key():
                    raise WeeklyError('GROQ_API_KEY is not set on the server.')
                generated = quiz.generate_batch(self.store, week, subject, topics)
                with self.lock, self.engine.begin() as conn:
                    if not self._valid(conn, cycle, subject):
                        return
                    if self.syllabus(cycle)['subjects'].get(subject) != topics:
                        raise WeeklyError('Weekly topics changed during preparation. Ask the teacher to select the week again.')
                    seen = set(conn.execute(select(questions.c.fingerprint).where(questions.c.cycle_start == cycle['start'])).scalars())
                    subject_count = len(conn.execute(select(questions.c.id).where(questions.c.cycle_start == cycle['start'], questions.c.subject == subject)).all())
                    for q in generated:
                        if q.get('_topic_guard') != 'weekly-prompt-v3' or q.get('subject') != subject or q.get('topic') not in topics:
                            continue
                        normalized = ' '.join(q['question'].split()).casefold()
                        fingerprint = hashlib.sha256(normalized.encode('utf-8')).hexdigest()
                        if fingerprint in seen:
                            continue
                        clean = {k: v for k, v in q.items() if k != '_topic_guard'}
                        conn.execute(insert(questions).values(id=uuid.uuid4().hex, cycle_start=cycle['start'], revision=cycle['revision'], subject=subject, topic=q['topic'], scope='draft', fingerprint=fingerprint, content=json.dumps(clean, ensure_ascii=False)))
                        seen.add(fingerprint)
                        subject_count += 1
                        if subject_count >= target:
                            break
                    conn.execute(update(batches).where(batches.c.cycle_start == cycle['start'], batches.c.subject == subject).values(updated_at=utc_naive()))
            with self.lock, self.engine.begin() as conn:
                if not self._valid(conn, cycle, subject):
                    return
                if self.syllabus(cycle)['subjects'].get(subject) != topics:
                    raise WeeklyError('Weekly topics changed during preparation. Ask the teacher to select the week again.')
                batch = conn.execute(select(batches).where(batches.c.cycle_start == cycle['start'], batches.c.subject == subject)).mappings().one()
                ids = list(conn.execute(select(questions.c.id).where(questions.c.cycle_start == cycle['start'], questions.c.subject == subject, questions.c.scope == 'draft')).scalars())
                if len(ids) < batch['target']:
                    raise WeeklyError(f'Prepared {len(ids)} of {batch["target"]}; retry to continue.')
                random.SystemRandom().shuffle(ids)
                conn.execute(update(questions).where(questions.c.id.in_(ids[:batch['reserved']])).values(scope='test'))
                conn.execute(update(questions).where(questions.c.id.in_(ids[batch['reserved']:])).values(scope='practice'))
                conn.execute(update(batches).where(batches.c.cycle_start == cycle['start'], batches.c.subject == subject).values(status='ready', message=None, updated_at=utc_naive()))
        except Exception as exc:
            message = str(exc) if isinstance(exc, WeeklyError) else 'Generation stopped. Check Groq availability or limits, then retry; prepared drafts were kept.'
            with self.lock, self.engine.begin() as conn:
                if self._valid(conn, cycle, subject):
                    conn.execute(update(batches).where(batches.c.cycle_start == cycle['start'], batches.c.subject == subject).values(status='failed', message=message, updated_at=utc_naive()))
        finally:
            with self.lock:
                self.submitted.discard(key)

    def select_questions(self, cycle, subject, mode, count):
        week = self.syllabus(cycle)
        if mode not in ('practice', 'test') or not week['subjects'].get(subject):
            raise WeeklyError('Invalid quiz mode or subject.')
        with self.lock, self.engine.connect() as conn:
            batch = conn.execute(select(batches).where(batches.c.cycle_start == cycle['start'], batches.c.revision == cycle['revision'], batches.c.subject == subject, batches.c.status == 'ready')).first()
            if not batch:
                raise WeeklyError(f'{subject} questions are not ready yet. Ask your teacher to prepare them.')
            rows = conn.execute(select(questions.c.content, questions.c.topic).where(questions.c.cycle_start == cycle['start'], questions.c.revision == cycle['revision'], questions.c.subject == subject, questions.c.scope == mode)).all()
        valid = [json.loads(content) for content, topic in rows if topic in week['subjects'][subject]]
        if len(valid) < count:
            raise WeeklyError(f'Only {len(valid)} {mode} questions are available for {subject}; {count} are needed.')
        return random.SystemRandom().sample(valid, count)

    def remove_legacy_sessions(self):
        # Older sessions did not record a creation time or weekly deadline, so
        # there is no safe way to establish whether their content has expired.
        # Official results remain in the separate attempts table.
        with self.lock, self.engine.begin() as conn:
            conn.execute(delete(self.quiz_sessions).where(self.quiz_sessions.c.id.not_in(select(links.c.quiz_id))))

    def recover_and_start(self):
        if self.thread and self.thread.is_alive():
            return
        with self.lock, self.engine.begin() as conn:
            conn.execute(update(batches).where(batches.c.status.in_(['generating', 'queued'])).values(status='failed', message='Preparation was interrupted by a server restart. Retry to resume.', updated_at=utc_naive()))
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, daemon=True, name='weekly-maintenance')
        self.thread.start()

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.current()
                if AUTO_GENERATE:
                    status = self.status()
                    for row in status['subjects']:
                        if row['status'] == 'not_started':
                            self.request_generation(row['subject'])
            except Exception:
                pass  # Startup without DB/Groq should not expose questions; next pass retries.
            self.stop_event.wait(30)

    def shutdown(self):
        self.stop_event.set()
