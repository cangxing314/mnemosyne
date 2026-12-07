"""把事实来源固定到可回查的游戏事件。"""

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.memory.models import MemoryEvent
from app.world.actions import lock_save
from app.world.models import get_engine


def _event(session: Session, save_id: int, kind: str, request_key: str,
           text: str, round_no: int | None = None) -> MemoryEvent:
    found = session.scalar(select(MemoryEvent).where(
        MemoryEvent.save_id == save_id, MemoryEvent.kind == kind, MemoryEvent.request_key == request_key,
    ))
    if found is None:
        found = MemoryEvent(save_id=save_id, kind=kind, request_key=request_key, text=text, round_no=round_no)
        session.add(found)
        session.flush()
    return found


def record_player_turn(save_id: int, request_id: str, message: str, round_no: int,
                       conversation_key: str | None) -> int | None:
    with Session(get_engine()) as session, session.begin():
        if not lock_save(session, save_id):
            return None
        if conversation_key:
            _event(session, save_id, "visit", conversation_key, "玩家来到铁匠铺", round_no)
        return _event(session, save_id, "player_turn", request_id, message, round_no).id


def record_world_event(session: Session, save_id: int, kind: str,
                       action_id: str, text: str) -> MemoryEvent:
    return _event(session, save_id, kind, action_id, text)


def record_delivery(session: Session, save_id: int, action_id: str) -> None:
    _event(session, save_id, "delivery", action_id, "老陈已将学徒铜牌交给玩家")


def recent_world_events(session: Session, save_id: int, round_no: int) -> list[str]:
    events = session.scalars(select(MemoryEvent).where(
        MemoryEvent.save_id == save_id,
        or_(and_(MemoryEvent.kind == "visit", MemoryEvent.round_no < round_no), MemoryEvent.kind == "delivery"),
    ).order_by(MemoryEvent.id.desc()).limit(4))
    rows = []
    for event in events:
        when = f"{event.created_at:%Y-%m-%d}"
        if event.round_no is not None:
            when += f"（第 {event.round_no + 1} 轮）"
        text = "玩家此前来过铁匠铺" if event.kind == "visit" else event.text
        rows.append(f"{when}{text}")
    return rows
