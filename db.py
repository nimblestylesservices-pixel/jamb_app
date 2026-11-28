"""Small database layer for the JAMB quiz.

- With no DATABASE_URL it uses a local SQLite file (good for testing on your computer).
- With DATABASE_URL set (e.g. a free Neon Postgres) it uses that instead, so scores
  survive Render restarts. The code is the same either way.
"""

import os
import secrets
import uuid
from datetime import datetime, timezone

import pandas as pd
from sqlalchemy import (
    Column, DateTime, ForeignKey, Integer, MetaData, String, Table,
    create_engine, delete, insert, select, update,
)
from sqlalchemy.exc import IntegrityError

CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/I to avoid mix-ups
CODE_LENGTH = 6

metadata = MetaData()

students = Table(
    "students", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(120), nullable=False),
    Column("name_key", String(120), nullable=False, unique=True),
    Column("code", String(12), nullable=False, unique=True),
    Column("created_at", DateTime, nullable=False),
)

attempts = Table(
    "attempts", metadata,
    Column("id", Integer, primary_key=True),
    Column("attempt_uid", String(36), nullable=False, index=True),
    Column("student_id", Integer, ForeignKey("students.id"), nullable=False, index=True),
    Column("week_label", String(60), nullable=False),
    Column("subject", String(80), nullable=False),
    Column("correct", Integer, nullable=False),
    Column("total", Integer, nullable=False),
    Column("taken_at", DateTime, nullable=False),
)


class NameTaken(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def using_sqlite() -> bool:
    url = os.getenv("DATABASE_URL", "").strip()
    return not url or url.startswith("sqlite")


def make_engine():
    url = os.getenv("DATABASE_URL", "").strip() or "sqlite:///jamb_quiz.db"
    # Always use the psycopg 3 driver for Postgres, whatever prefix the host gives us.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            url = "postgresql+psycopg://" + url[len(prefix):]
            break
    kwargs: dict = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs["pool_recycle"] = 300  # hosted DBs close idle connections
    engine = create_engine(url, **kwargs)
    metadata.create_all(engine)
    return engine


# ----------------------------- Students ------------------------------------
def new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def clean_code(code: str) -> str:
    return str(code).strip().upper().replace(" ", "").replace("-", "")


def find_student(engine, code: str) -> dict | None:
    code = clean_code(code)
    if not code:
        return None
    with engine.connect() as conn:
        row = conn.execute(select(students).where(students.c.code == code)).mappings().first()
    return dict(row) if row else None


def register_student(engine, name: str) -> dict:
    clean = " ".join(str(name).split())
    if len(clean) < 2:
        raise ValueError("Please enter your full name.")
    if len(clean) > 100:
        raise ValueError("That name is too long.")
    key = clean.lower()
    for _ in range(12):
        code = new_code()
        try:
            with engine.begin() as conn:
                conn.execute(insert(students).values(
                    name=clean, name_key=key, code=code, created_at=_now()))
            return find_student(engine, code)
        except IntegrityError:
            with engine.connect() as conn:
                taken = conn.execute(
                    select(students.c.id).where(students.c.name_key == key)).first()
            if taken:
                raise NameTaken(clean)
            # otherwise the code collided; try another one
    raise RuntimeError("Could not generate a unique code. Please try again.")


def reset_code(engine, student_id: int) -> str:
    for _ in range(12):
        code = new_code()
        try:
            with engine.begin() as conn:
                conn.execute(update(students).where(students.c.id == student_id).values(code=code))
            return code
        except IntegrityError:
            continue
    raise RuntimeError("Could not generate a unique code. Please try again.")


def delete_student(engine, student_id: int):
    with engine.begin() as conn:
        conn.execute(delete(attempts).where(attempts.c.student_id == student_id))
        conn.execute(delete(students).where(students.c.id == student_id))


def clear_scores(engine) -> int:
    """Delete every saved score but keep the students and their codes."""
    with engine.begin() as conn:
        return conn.execute(delete(attempts)).rowcount


def clear_everything(engine) -> tuple[int, int]:
    """Delete all scores AND all students. Returns (students_removed, score_rows_removed)."""
    with engine.begin() as conn:
        n_attempts = conn.execute(delete(attempts)).rowcount
        n_students = conn.execute(delete(students)).rowcount
    return n_students, n_attempts


# ----------------------------- Attempts ------------------------------------
def save_attempt(engine, student_id: int, week_label: str, per_subject: dict):
    """per_subject = {"Physics": (correct, total), ...}. One row per subject, one shared attempt id."""
    uid = uuid.uuid4().hex
    now = _now()
    rows = [
        {"attempt_uid": uid, "student_id": student_id, "week_label": week_label,
         "subject": subject, "correct": int(c), "total": int(t), "taken_at": now}
        for subject, (c, t) in per_subject.items()
    ]
    if rows:
        with engine.begin() as conn:
            conn.execute(insert(attempts), rows)


def _frame(conn, stmt) -> pd.DataFrame:
    res = conn.execute(stmt)
    return pd.DataFrame(res.fetchall(), columns=list(res.keys()))


def load_students(engine) -> pd.DataFrame:
    with engine.connect() as conn:
        return _frame(conn, select(students).order_by(students.c.name))


def load_attempts(engine, student_id: int | None = None) -> pd.DataFrame:
    stmt = select(attempts)
    if student_id is not None:
        stmt = stmt.where(attempts.c.student_id == student_id)
    with engine.connect() as conn:
        df = _frame(conn, stmt)
    if not df.empty:
        df["taken_at"] = pd.to_datetime(df["taken_at"])
    return df


# ----------------------------- Aggregation ---------------------------------
WEEKLY_COLS = ["student_id", "week_label", "week_no", "attempts", "correct", "total",
               "pct", "cum_correct", "cum_total", "cum_pct"]


def to_lagos(series: pd.Series) -> pd.Series:
    s = pd.to_datetime(series)
    return s.dt.tz_localize("UTC").dt.tz_convert("Africa/Lagos").dt.strftime("%d %b %Y %H:%M").fillna("-")


def attempt_table(df: pd.DataFrame) -> pd.DataFrame:
    """One row per quiz attempt (all its subjects added together)."""
    t = df.groupby(["student_id", "week_label", "attempt_uid"], as_index=False).agg(
        correct=("correct", "sum"), total=("total", "sum"), taken_at=("taken_at", "max"))
    t["pct"] = (100 * t["correct"] / t["total"]).round(1)
    return t


def weekly_table(df: pd.DataFrame, week_order: dict, mode: str = "best") -> pd.DataFrame:
    """One row per student per week, with running (cumulative) totals.

    mode: which attempt counts as the week's score when a student took several:
    'best' (highest %), 'latest' or 'first'.
    """
    if df.empty:
        return pd.DataFrame(columns=WEEKLY_COLS)
    t = attempt_table(df)
    keys = ["student_id", "week_label"]
    counts = t.groupby(keys).size().rename("attempts").reset_index()
    if mode == "latest":
        t = t.sort_values("taken_at").groupby(keys).tail(1)
    elif mode == "first":
        t = t.sort_values("taken_at").groupby(keys).head(1)
    else:
        t = t.sort_values(["pct", "taken_at"], ascending=[False, True]).groupby(keys).head(1)
    t = t.merge(counts, on=keys)
    t["week_no"] = t["week_label"].map(week_order).fillna(999).astype(int)
    t = t.sort_values(["student_id", "week_no"]).reset_index(drop=True)
    t["cum_correct"] = t.groupby("student_id")["correct"].cumsum()
    t["cum_total"] = t.groupby("student_id")["total"].cumsum()
    t["cum_pct"] = (100 * t["cum_correct"] / t["cum_total"]).round(1)
    return t[WEEKLY_COLS]


def subject_table(df: pd.DataFrame) -> pd.DataFrame:
    g = df.groupby("subject", as_index=False).agg(correct=("correct", "sum"), total=("total", "sum"))
    g["Percent"] = (100 * g["correct"] / g["total"]).round(1)
    g["Score"] = g["correct"].astype(str) + " / " + g["total"].astype(str)
    return g.rename(columns={"subject": "Subject"})[["Subject", "Score", "Percent"]]


def attempt_log(df: pd.DataFrame) -> pd.DataFrame:
    """Readable list of every quiz taken, newest first."""
    cols = ["When", "Week", "Subjects", "Score", "Percent"]
    if df.empty:
        return pd.DataFrame(columns=cols)
    rows = []
    for _, g in df.groupby("attempt_uid"):
        c, t = int(g["correct"].sum()), int(g["total"].sum())
        rows.append({
            "_when": g["taken_at"].max(),
            "Week": g["week_label"].iloc[0],
            "Subjects": "; ".join(f"{r.subject} {r.correct}/{r.total}" for r in g.itertuples()),
            "Score": f"{c} / {t}",
            "Percent": round(100 * c / t, 1) if t else 0.0,
        })
    out = pd.DataFrame(rows).sort_values("_when", ascending=False).reset_index(drop=True)
    out["When"] = to_lagos(out["_when"])
    return out[cols]


def class_summary(students_df: pd.DataFrame, attempts_df: pd.DataFrame, weekly: pd.DataFrame) -> pd.DataFrame:
    """One row per student for the teacher's overview."""
    out = students_df.rename(columns={"id": "student_id"})[["student_id", "name", "code"]].copy()
    out["quizzes"] = 0
    out["weeks_done"] = 0
    out["cum_correct"] = 0
    out["cum_total"] = 0
    out["cum_pct"] = float("nan")
    out["last_active"] = "-"
    if weekly.empty or attempts_df.empty:
        return out
    last = weekly.groupby("student_id").tail(1).set_index("student_id")
    weeks_done = weekly.groupby("student_id")["week_label"].count()
    quizzes = attempts_df.groupby("student_id")["attempt_uid"].nunique()
    active = attempts_df.groupby("student_id")["taken_at"].max()
    sid = out["student_id"]
    out["quizzes"] = sid.map(quizzes).fillna(0).astype(int)
    out["weeks_done"] = sid.map(weeks_done).fillna(0).astype(int)
    out["cum_correct"] = sid.map(last["cum_correct"]).fillna(0).astype(int)
    out["cum_total"] = sid.map(last["cum_total"]).fillna(0).astype(int)
    out["cum_pct"] = sid.map(last["cum_pct"])
    out["last_active"] = to_lagos(sid.map(active))
    return out
