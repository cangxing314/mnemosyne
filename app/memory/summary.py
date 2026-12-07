"""Version a bounded set of player excerpts and validate their current sources."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.memory.models import Memory, MemoryEvent
from app.memory.store import find_active, write_source_facts
from app.world.actions import lock_save
from app.world.models import QuestClue, get_engine


SUMMARY_KEY = "summary"
MAX_SUMMARY_CHARS = 200
MAX_CANDIDATE_EVENTS = 24


def live_sources(session: Session, save_id: int, entries: list[dict]) -> list[dict]:
    ids = {entry["event_id"] for entry in entries}
    if not ids:
        return []
    replaced = select(Memory.source_event_id).where(
        Memory.user_id == str(save_id), Memory.kind != "summary", Memory.is_active.is_(False),
        Memory.source_event_id.in_(ids),
    )
    withdrawn = select(QuestClue.source_event_id).where(
        QuestClue.save_id == save_id, QuestClue.correction_event_id.is_not(None), QuestClue.source_event_id.in_(ids),
    )
    events = session.scalars(select(MemoryEvent).where(
        MemoryEvent.save_id == save_id, MemoryEvent.kind == "player_turn", MemoryEvent.id.in_(ids),
        ~MemoryEvent.id.in_(replaced), ~MemoryEvent.id.in_(withdrawn),
    ))
    source_texts = {event.id: event.text for event in events}
    return [entry for entry in entries if entry["quote"] in source_texts.get(entry["event_id"], "")]


def summary_text(session: Session, save_id: int, summary: Memory | None) -> str:
    if summary is None or summary.summary_sources is None:
        return ""
    return "\n".join(entry["quote"] for entry in live_sources(session, save_id, summary.summary_sources))


def summary_candidates(save_id: int, through: int) -> list[dict]:
    with Session(get_engine()) as session:
        previous = find_active(session, user_id=str(save_id), key=SUMMARY_KEY)
        prior_entries = previous.summary_sources if previous and previous.summary_sources is not None else None
        query = select(MemoryEvent).where(
            MemoryEvent.save_id == save_id, MemoryEvent.kind == "player_turn", MemoryEvent.id <= through,
        )
        if prior_entries is not None:
            query = query.where(MemoryEvent.id > (previous.source_event_id or 0))
        events = list(session.scalars(query.order_by(MemoryEvent.id.desc()).limit(MAX_CANDIDATE_EVENTS)))
        upcoming = [{"event_id": event.id, "quote": event.text[:MAX_SUMMARY_CHARS]} for event in reversed(events)]
        return live_sources(session, save_id, [*(prior_entries or []), *upcoming])


def save_summary(save_id: int, through: int, entries: list[dict]) -> None:
    with Session(get_engine()) as session, session.begin():
        if not lock_save(session, save_id):
            return
        event = session.get(MemoryEvent, through)
        if event is None or event.save_id != save_id or event.kind != "player_turn":
            return
        entries = live_sources(session, save_id, entries)
        if not entries:
            previous = find_active(session, user_id=str(save_id), key=SUMMARY_KEY)
            if previous and previous.summary_sources:
                entries = live_sources(session, save_id, previous.summary_sources)
        write_source_facts(session, event, [{
            "key": SUMMARY_KEY, "kind": "summary", "importance": 8,
            "content_raw": "\n".join(entry["quote"] for entry in entries), "summary_sources": entries,
        }])
