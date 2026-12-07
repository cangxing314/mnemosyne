"""领取、重试并恢复记忆向量任务。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from math import isfinite
from uuid import uuid4

from openai import OpenAIError
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.memory.models import Memory, MemoryIndex
from app.memory.store import queue_index
from app.world.models import get_engine

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 6
LEASE_SECONDS = 120


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class Job:
    memory_id: int
    content: str
    token: str
    attempts: int


def _begin_write(session: Session) -> None:
    if session.get_bind().dialect.name == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))


def _claim() -> Job | None:
    now = now_utc()
    with Session(get_engine()) as session, session.begin():
        _begin_write(session)
        while True:
            row = session.scalar(select(MemoryIndex).where(
                MemoryIndex.state.in_(("pending", "working")), MemoryIndex.available_at <= now,
            ).order_by(MemoryIndex.available_at, MemoryIndex.memory_id)
                .limit(1).with_for_update(skip_locked=True))
            if row is None:
                return None
            memory = session.get(Memory, row.memory_id)
            if memory is None or not memory.is_active or memory.kind == "summary":
                row.state = "obsolete"
                row.lease_token = None
                continue
            if row.attempts >= MAX_ATTEMPTS:
                row.state = "failed"
                row.last_error = "LeaseExpired"
                row.lease_token = None
                continue
            row.state = "working"
            row.attempts += 1
            row.available_at = now + timedelta(seconds=LEASE_SECONDS)
            row.lease_token = uuid4().hex
            return Job(memory.id, memory.content_raw, row.lease_token, row.attempts)


def _finish(job: Job, vector: list[float] | None = None, error: str | None = None) -> None:
    with Session(get_engine()) as session, session.begin():
        _begin_write(session)
        row = session.get(MemoryIndex, job.memory_id, with_for_update=True)
        if row is None or row.state != "working" or row.lease_token != job.token:
            return
        row.lease_token = None
        row.last_error = error
        if error is None:
            row.state = "ready"
            row.embedding = vector
        elif job.attempts >= MAX_ATTEMPTS:
            row.state = "failed"
        else:
            row.state = "pending"
            row.available_at = now_utc() + timedelta(seconds=min(300, 2 ** job.attempts))


def validate_vector(vector: list[float]) -> list[float]:
    if not vector or not all(type(value) in (int, float) and isfinite(value) for value in vector):
        raise ValueError("embedding is empty or non-finite")
    if get_engine().dialect.name == "postgresql" and len(vector) != 1024:
        raise ValueError("expected a 1024-dimension embedding")
    return vector


def drain_index_jobs(limit: int = 10) -> int:
    from app.memory.vectorstore import get_embedding

    completed = 0
    for _ in range(limit):
        job = _claim()
        if job is None:
            break
        try:
            vector = validate_vector(get_embedding(job.content))
        except (OpenAIError, OSError, ValueError, TypeError) as exc:
            _finish(job, error=type(exc).__name__)
            logger.warning("向量任务将重试或等待重排（memory_id=%s, error=%s）", job.memory_id, type(exc).__name__)
        else:
            _finish(job, vector=vector)
        completed += 1
    return completed


def repair_index(*, retry_failed: bool = False) -> int:
    """补排漏掉的生效记忆，也可以手动重排达到重试上限的任务。"""
    engine = get_engine()
    with Session(engine) as session, session.begin():
        if engine.dialect.name == "postgresql":
            session.execute(text("LOCK TABLE memory_index IN SHARE ROW EXCLUSIVE MODE"))
        else:
            _begin_write(session)
        rows = session.execute(
            select(Memory.id, MemoryIndex).outerjoin(MemoryIndex, MemoryIndex.memory_id == Memory.id)
            .where(Memory.is_active.is_(True), Memory.kind != "summary", (
                (MemoryIndex.memory_id.is_(None)) | (MemoryIndex.state == "failed")
            ))
        ).all()
        changed = 0
        for memory_id, job in rows:
            if job is None:
                queue_index(session, memory_id)
            elif retry_failed:
                job.state, job.attempts, job.last_error = "pending", 0, None
                job.available_at = now_utc()
            else:
                continue
            changed += 1
        return changed
