"""玩家查看、修正和停用记忆；历史版本与原始对话仍保留。"""

import logging
from collections.abc import Callable

from sqlalchemy import Engine, or_, select
from sqlalchemy.orm import Session

from app.memory.models import Memory
from app.memory.store import supersede

logger = logging.getLogger(__name__)
MAX_MEMORY_CONTENT = 2000


class MemoryControlError(ValueError):
    """可以直接向界面解释的记忆操作错误。"""

    def __init__(self, message: str, *, status_code: int, code: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _serialize(memory: Memory) -> dict:
    return {
        "id": memory.id,
        "key": memory.key,
        "kind": memory.kind,
        "text": memory.content_raw,
        "version": memory.version,
    }


def list_memories(engine: Engine, user_id: str) -> list[dict]:
    """只列出当前玩家可操作的生效事实，不把自动摘要当成可编辑事实。"""
    with Session(engine) as session:
        memories = session.scalars(
            select(Memory).where(
                Memory.user_id == str(user_id),
                Memory.is_active.is_(True),
                Memory.kind != "summary",
                Memory.key != "summary",
            ).order_by(Memory.id.desc())
        ).all()
        return [_serialize(memory) for memory in memories]


def _editable(session: Session, user_id: str, memory_id: int) -> Memory:
    memory = session.scalar(select(Memory).where(
        Memory.id == memory_id, Memory.user_id == str(user_id),
    ))
    if memory is None:
        raise MemoryControlError("这条记忆不存在。", status_code=404, code="not_found")
    if not memory.is_active:
        raise MemoryControlError(
            "这条记忆已更新或停用，请刷新后重试。",
            status_code=409, code="inactive_version",
        )
    if memory.kind == "summary" or memory.key == "summary":
        raise MemoryControlError(
            "自动摘要不能在这里修改或停用。", status_code=400, code="summary",
        )
    return memory


def _invalidate_summaries(session: Session, user_id: str) -> int:
    """旧摘要可能引用被修正的事实，和事实修正一起停用。"""
    summaries = session.scalars(select(Memory).where(
        Memory.user_id == str(user_id), Memory.is_active.is_(True),
        or_(Memory.kind == "summary", Memory.key == "summary"),
    )).all()
    for summary in summaries:
        summary.is_active = False
    return len(summaries)


def _index_result(memory: Memory, indexer: Callable[[Memory], None] | None) -> str:
    try:
        if indexer is None:
            from app.memory.vectorstore import index_memory
            indexer = index_memory
        indexer(memory)
    except Exception as exc:
        logger.warning("记忆已保存，向量索引待补（memory_id=%s, error=%s）",
                       memory.id, type(exc).__name__)
        return "pending"
    return "indexed"


def edit_memory(
    engine: Engine, user_id: str, memory_id: int, content: str,
    indexer: Callable[[Memory], None] | None = None,
) -> dict:
    """保存原文修正并生成新版本；索引失败时返回 pending，不回滚已保存的事实。

    pending 只是本次写入回执，当前没有自动重试或持久化索引队列。
    """
    if not isinstance(content, str) or not content.strip():
        raise MemoryControlError("记忆内容不能为空。", status_code=400, code="empty_content")
    content = content.strip()
    if len(content) > MAX_MEMORY_CONTENT:
        raise MemoryControlError(
            f"记忆内容不能超过 {MAX_MEMORY_CONTENT} 个字。",
            status_code=400, code="content_too_long",
        )
    with Session(engine) as session:
        old = _editable(session, user_id, memory_id)
        summary_count = _invalidate_summaries(session, old.user_id)
        new = supersede(
            session, user_id=old.user_id, key=old.key, kind=old.kind,
            content_raw=content, importance=old.importance,
            source_turn=old.source_turn, entities=old.entities,
        )
        result = _serialize(new)
        result["summary_invalidated"] = summary_count
        result["index_status"] = _index_result(new, indexer)
        return result


def deactivate_memory(engine: Engine, user_id: str, memory_id: int) -> dict:
    """停止让事实参与后续记忆读取；不删除历史版本、摘要或原始对话。"""
    with Session(engine) as session:
        memory = _editable(session, user_id, memory_id)
        result = _serialize(memory)
        summary_count = _invalidate_summaries(session, memory.user_id)
        memory.is_active = False
        session.commit()
        return {**result, "is_active": False, "index_status": "inactive",
                "summary_invalidated": summary_count}


def reindex_memory(
    engine: Engine, user_id: str, memory_id: int,
    indexer: Callable[[Memory], None] | None = None,
) -> dict:
    """显式重试一条生效事实的索引；不自动重试，不修改事实或历史。"""
    with Session(engine) as session:
        memory = _editable(session, user_id, memory_id)
        return {**_serialize(memory), "index_status": _index_result(memory, indexer)}
