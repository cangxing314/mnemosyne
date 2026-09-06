"""记忆存储：写入与查询。

三个函数都接收 session（依赖注入，与 seed 同款约定）：
评测跑批（D8 沙盒 DB）时传临时库的 session，同一套函数两处可用。

函数与下游模块的关系：
  add_memory   —— D6 reflect 节点每轮对话结束写入
  find_active  —— D3d 消解逻辑查"同 key 有没有旧记忆"（点查）
  list_active  —— D5 perceive 节点装配上下文（面查，捞全部生效记忆）
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.memory.models import Memory


def add_memory(
    session: Session,
    *,
    user_id: str,
    kind: str,
    key: str,
    content_raw: str,
    importance: int = 5,
    source_turn: int = 0,
    entities: list[str] | None = None,
) -> Memory:
    """插入一条新记忆并返回。

    `*` 之后必须用关键字传参：一长串字符串参数靠位置传极易串位，
    强制带名字，写错参数名会当场报错而不是静默错乱。
    version / is_active / superseded_by 不收参数——它们由消解逻辑内部维护，
    调用方无权指定（新记忆永远是 v1、active、无取代者）。
    """
    memory = Memory(
        user_id=user_id,
        kind=kind,
        key=key,
        content_raw=content_raw,
        importance=importance,
        source_turn=source_turn,
        entities=entities if entities is not None else [],
    )
    session.add(memory)
    session.commit()
    session.refresh(memory)
    return memory


def find_active(session: Session, *, user_id: str, key: str) -> Memory | None:
    """查某玩家某 key 的当前生效记忆（没有则 None）。

    服务 D3d 消解：新记忆写入前，用它判断"同主题是否有旧版需要沉底"。
    """
    return session.execute(
        select(Memory).where(
            Memory.user_id == user_id,
            Memory.key == key,
            Memory.is_active == True,  # noqa: E712 —— SQLAlchemy 查询写法
        )
    ).scalar_one_or_none()


def list_active(session: Session, user_id: str) -> list[Memory]:
    """查某玩家的全部生效记忆。

    服务 D5 perceive：每轮装配 prompt 时，把该玩家的记忆全部捞出。
    """
    return session.execute(
        select(Memory).where(
            Memory.user_id == user_id,
            Memory.is_active == True,  # noqa: E712
        )
    ).scalars().all()


def supersede(session: Session, *, user_id: str, key: str,
              content_raw: str, kind: str = "episodic",
              importance: int = 5, source_turn: int = 0) -> Memory:
    """版本沉底的核心函数：插入同 key 的新事实，旧记忆自动沉底。

    流程：查旧的（find_active）→ 插新的（add_memory）→
          旧.is_active=False + 旧.superseded_by=新.id + 新.version=旧.version+1 → commit。
    版本递增靠最后一行：新建时 version 是模型默认 1，覆盖发生时改成旧版+1。
    """
    old = find_active(session, user_id=user_id, key=key)
    new = add_memory(session, user_id=user_id, kind=kind, key=key,
                     content_raw=content_raw, importance=importance,
                     source_turn=source_turn)
    if old is not None:
        old.is_active = False
        old.superseded_by = new.id
        new.version = old.version + 1
    session.commit()
    return new


