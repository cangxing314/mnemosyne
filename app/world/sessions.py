"""持久化浏览器和存档的关联，以及玩家已收到的对话。"""

from hashlib import sha256
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.world.actions import ActionConflict, execute_action
from app.world.forge import ForgePreset, seed_forge_demo
from app.world.models import BrowserSession, ChatTurn, get_engine
from app.world.seed import create_player_save


CHAT_REQUEST = "chat_request"


def conversation_key(session_id: str) -> str:
    return sha256(session_id.encode("utf-8")).hexdigest()


def find_save_id(session: Session, session_id: str) -> int | None:
    browser = session.get(BrowserSession, conversation_key(session_id))
    return browser.save_id if browser else None


def open_save(session_id: str, *, forge_preset: ForgePreset | None = None) -> int:
    """根据浏览器标识读取存档，或在一个事务中创建完整存档。"""
    with Session(get_engine()) as session:
        save_id = find_save_id(session, session_id)
        if save_id is not None:
            return save_id
        try:
            save_id = create_player_save(session, f"访客-{uuid4().hex[:8]}")
            if forge_preset is not None:
                seed_forge_demo(session, save_id, forge_preset)
            session.add(BrowserSession(token_hash=conversation_key(session_id), save_id=save_id))
            session.commit()
            return save_id
        except IntegrityError:
            session.rollback()
            save_id = find_save_id(session, session_id)
            if save_id is None:
                raise
            return save_id


def open_followup(session_id: str) -> str | None:
    """为已有存档开启独立对话。"""
    with Session(get_engine()) as session, session.begin():
        save_id = find_save_id(session, session_id)
        if save_id is None:
            return None
        token = uuid4().hex
        session.add(BrowserSession(token_hash=conversation_key(token), save_id=save_id))
        return token


def get_turn_context(save_id: int, key: str | None = None) -> tuple[int, list[str]]:
    """最近四轮只从当前对话取，轮次号在同一存档内递增。"""
    with Session(get_engine()) as session:
        latest = session.scalar(select(func.max(ChatTurn.round_no)).where(ChatTurn.save_id == save_id))
        recent = session.scalars(
            select(ChatTurn).where(ChatTurn.save_id == save_id, ChatTurn.conversation_key == key)
            .order_by(ChatTurn.round_no.desc()).limit(4)
        ).all()
        history = [
            message
            for turn in reversed(recent)
            for message in (f"玩家：{turn.user_message}", f"老陈：{turn.npc_reply}")
        ]
        return latest + 1 if latest is not None else 0, history


def _find_reply(save_id: int, request_id: str, message: str) -> str | None:
    with Session(get_engine()) as session:
        turn = session.scalar(select(ChatTurn).where(
            ChatTurn.save_id == save_id, ChatTurn.request_id == request_id,
        ))
        if turn is None:
            return None
        if turn.user_message != message:
            raise ActionConflict("此请求标识已用于另一条消息。")
        return turn.npc_reply


def prepare_turn(save_id: int, request_id: str, message: str) -> str | None:
    """恢复已完成的回复，或在执行任何工具前将该请求绑定到原消息。"""
    reply = _find_reply(save_id, request_id, message)
    if reply is not None:
        return reply
    execute_action(
        save_id, f"{request_id}:request", CHAT_REQUEST, {"message": message},
        lambda _session: {"ok": True},
    )
    return None


def save_reply(save_id: int, round_no: int, run_id: str, message: str, reply: str,
               request_id: str | None = None, key: str | None = None) -> None:
    """保存完整对话后，接口才发出回复完成事件。"""
    with Session(get_engine()) as session:
        session.add(ChatTurn(
            run_id=run_id, save_id=save_id, round_no=round_no,
            user_message=message, npc_reply=reply, request_id=request_id, conversation_key=key,
        ))
        session.commit()
