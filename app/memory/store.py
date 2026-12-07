"""记忆版本和索引任务在同一事务中提交。"""

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.memory.models import Memory, MemoryEvent, MemoryIndex
from app.world.actions import lock_save
from app.world.models import get_engine


def queue_index(session: Session, memory_id: int) -> None:
    session.add(MemoryIndex(
        memory_id=memory_id, state="pending", available_at=datetime.now(timezone.utc).replace(tzinfo=None),
    ))


def add_memory(
    session: Session, *, user_id: str, kind: str, key: str, content_raw: str,
    importance: int = 5, source_turn: int = 0, entities: list[str] | None = None,
) -> Memory:
    memory = Memory(user_id=user_id, kind=kind, key=key, content_raw=content_raw,
                    importance=importance, source_turn=source_turn, entities=list(entities or []))
    try:
        session.add(memory)
        session.flush()
        queue_index(session, memory.id)
        session.commit()
    except Exception:
        session.rollback()
        raise
    return memory


def find_active(session: Session, *, user_id: str, key: str) -> Memory | None:
    return session.scalar(select(Memory).where(
        Memory.user_id == user_id, Memory.key == key, Memory.is_active.is_(True),
    ).order_by(Memory.id.desc()).limit(1))


def list_active(session: Session, user_id: str) -> list[Memory]:
    return list(session.scalars(select(Memory).where(
        Memory.user_id == user_id, Memory.is_active.is_(True),
    )))


def _retire(session: Session, memory: Memory) -> None:
    memory.is_active = False
    job = session.get(MemoryIndex, memory.id, with_for_update=True)
    if job is not None:
        job.state = "obsolete"
        job.lease_token = None
        job.embedding = None


def _replace(session: Session, *, user_id: str, key: str, content_raw: str,
             kind: str = "episodic", importance: int = 5, source_turn: int = 0,
             entities: list[str] | None = None, source_event_id: int | None = None,
             source_quote: str | None = None, summary_sources: list[dict] | None = None) -> Memory:
    records = select(Memory).where(Memory.user_id == user_id, Memory.key == key)
    if source_event_id is not None:
        recorded = session.scalar(records.where(Memory.source_event_id == source_event_id))
        if recorded is not None:
            return recorded
    old = session.scalar(records.order_by(Memory.id.desc()).limit(1))
    if old is not None and old.is_active:
        if kind != "summary" and old.content_raw == content_raw and old.kind == kind:
            return old
        if source_event_id and old.source_event_id and old.source_event_id > source_event_id:
            return old
    new = Memory(
        user_id=user_id, key=key, content_raw=content_raw, kind=kind, importance=importance,
        source_turn=source_turn, entities=list(entities or []), version=old.version + 1 if old else 1,
        source_event_id=source_event_id, source_quote=source_quote, summary_sources=summary_sources,
    )
    session.add(new)
    session.flush()
    if kind != "summary":
        queue_index(session, new.id)
    if old is not None:
        _retire(session, old)
        old.superseded_by = new.id
        if kind != "summary":
            summary = find_active(session, user_id=user_id, key="summary")
            if summary is not None and summary.summary_sources is None:
                _retire(session, summary)
    return new


def supersede(session: Session, *, user_id: str, key: str, content_raw: str,
              kind: str = "episodic", importance: int = 5, source_turn: int = 0,
              entities: list[str] | None = None) -> Memory:
    """提交一次记忆更新，保留调用方独立使用存储层的入口。"""
    try:
        result = _replace(session, user_id=user_id, key=key, content_raw=content_raw, kind=kind,
                          importance=importance, source_turn=source_turn, entities=entities)
        session.commit()
        return result
    except Exception:
        session.rollback()
        raise


def save_facts(save_id: int, source_event_id: int | None, facts: list[dict]) -> None:
    if source_event_id is None or not facts:
        return
    with Session(get_engine()) as session, session.begin():
        if not lock_save(session, save_id):
            return
        event = session.get(MemoryEvent, source_event_id)
        if event is None or event.save_id != save_id or event.kind != "player_turn":
            return
        write_source_facts(session, event, facts)


def write_source_facts(session: Session, event: MemoryEvent, facts: list[dict]) -> None:
    """Write facts in the transaction that already holds the save lock."""
    for fact in facts:
        quote = fact.get("source_quote")
        if fact["kind"] != "summary" and (not quote or quote not in event.text):
            continue
        _replace(session, user_id=str(event.save_id), source_event_id=event.id,
                 source_turn=event.round_no or 0, **fact)
