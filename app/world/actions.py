"""在存档事务内执行动作并保存回执。"""

from collections.abc import Callable
from hashlib import sha256
import json

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.world.models import ActionReceipt, Save, get_engine


class ActionConflict(ValueError):
    """同一个请求或动作标识被用于不同的内容。"""


def _digest(args: dict) -> str:
    payload = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(payload.encode("utf-8")).hexdigest()


def _match(receipt: ActionReceipt, name: str, digest: str) -> dict:
    if receipt.name != name or receipt.args_digest != digest:
        raise ActionConflict("此请求标识已用于另一项操作。")
    return receipt.result


def find_action(save_id: int, action_id: str, name: str, args: dict) -> dict | None:
    with Session(get_engine()) as session:
        receipt = session.get(ActionReceipt, (save_id, action_id))
        return _match(receipt, name, _digest(args)) if receipt else None


def lock_save(session: Session, save_id: int) -> bool:
    if session.get_bind().dialect.name == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))
    return session.scalar(select(Save.id).where(Save.id == save_id).with_for_update()) is not None


def execute_action(save_id: int, action_id: str, name: str, args: dict,
                   apply: Callable[[Session], dict | None]) -> dict | None:
    """串行处理同一存档的状态改动，同键同参直接返回首次回执。"""
    digest = _digest(args)
    with Session(get_engine()) as session, session.begin():
        if not lock_save(session, save_id):
            return {"ok": False, "code": "save_not_found"}
        receipt = session.get(ActionReceipt, (save_id, action_id))
        if receipt is not None:
            return _match(receipt, name, digest)

        result = apply(session)
        if result is None:
            return None
        result = {**result, "action_id": action_id}
        session.add(ActionReceipt(
            save_id=save_id, action_id=action_id, name=name, args_digest=digest, result=result,
        ))
        return result
