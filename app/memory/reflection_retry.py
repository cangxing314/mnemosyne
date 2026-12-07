"""Retry extraction for one player event without replaying the conversation."""

from datetime import timedelta
import logging
from uuid import uuid4

from openai import OpenAIError
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from app.memory.index_worker import now_utc
from app.memory.models import MemoryEvent, ReflectionRetry
from app.memory.store import write_source_facts
from app.world.actions import lock_save
from app.world.models import get_engine


logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
LEASE_SECONDS = 600


def defer_reflection(save_id: int, event_id: int | None, prompt: str, semantic: bool, error: str) -> str:
    with Session(get_engine()) as session, session.begin():
        if event_id is None or not lock_save(session, save_id):
            return "failed"
        event = session.get(MemoryEvent, event_id)
        if event is None or event.save_id != save_id or event.kind != "player_turn":
            return "failed"
        job = session.get(ReflectionRetry, event_id)
        if job is None:
            session.add(ReflectionRetry(source_event_id=event_id, prompt=prompt, semantic_investigation=semantic,
                                        state="pending", available_at=now_utc() + timedelta(seconds=2), last_error=error))
            return "pending_retry"
        return {"pending": "pending_retry", "working": "retrying", "done": "recovered", "failed": "failed"}[job.state]


def _claim():
    now = now_utc()
    with Session(get_engine(), expire_on_commit=False) as session, session.begin():
        if session.get_bind().dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        due = (ReflectionRetry.state.in_(("pending", "working")), ReflectionRetry.available_at <= now)
        session.execute(update(ReflectionRetry).where(*due, ReflectionRetry.attempts >= MAX_ATTEMPTS).values(
            state="failed", lease_token=None, last_error="LeaseExpired",
        ))
        result = session.execute(select(ReflectionRetry, MemoryEvent).join(
            MemoryEvent, MemoryEvent.id == ReflectionRetry.source_event_id,
        ).where(*due).order_by(ReflectionRetry.available_at, ReflectionRetry.source_event_id)
         .limit(1).with_for_update(of=ReflectionRetry, skip_locked=True)).first()
        if result is None:
            return None
        job, event = result
        job.state = "working"
        job.attempts += 1
        job.available_at = now + timedelta(seconds=LEASE_SECONDS)
        job.lease_token = uuid4().hex
        return job, event


def _finish(job, event, facts, error=None):
    with Session(get_engine()) as session, session.begin():
        if not lock_save(session, event.save_id):
            return
        row = session.get(ReflectionRetry, event.id, with_for_update=True)
        if row is None or row.state != "working" or row.lease_token != job.lease_token:
            return
        row.lease_token = None
        row.last_error = error
        if error is None:
            write_source_facts(session, event, facts)
            row.state, row.prompt = "done", ""
        elif row.attempts >= MAX_ATTEMPTS:
            row.state = "failed"
        else:
            row.state = "pending"
            row.available_at = now_utc() + timedelta(seconds=2 ** row.attempts)


def drain_reflection_retries(limit: int = 1) -> int:
    count = 0
    for _ in range(limit):
        work = _claim()
        if work is None:
            break
        from app.agent.graph import extract_reflection

        job, event = work
        try:
            facts = extract_reflection(job.prompt, event.text, job.semantic_investigation,
                                       {"llm_ms": 0, "llm_tokens": 0})
        except (OpenAIError, ValueError) as exc:
            _finish(job, event, [], type(exc).__name__)
            logger.warning("反思重试未完成（event=%s, error=%s）", event.id, type(exc).__name__)
        else:
            _finish(job, event, facts)
        count += 1
    return count


def requeue_failed_reflections() -> None:
    with Session(get_engine()) as session, session.begin():
        session.execute(update(ReflectionRetry).where(ReflectionRetry.state == "failed").values(
            state="pending", attempts=0, lease_token=None, available_at=now_utc(), last_error=None,
        ))
