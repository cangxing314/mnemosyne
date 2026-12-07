"""长期记忆的事实层。

版本沉底：同 key 的新记忆写入时旧那条 is_active 置 False，检索只出生效版本。
key 触发覆盖、is_active 当开关、superseded_by 串版本链。跟 RAG 的分界就在这。
"""

from datetime import datetime
import json

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, cast
from sqlalchemy.types import UserDefinedType
from sqlalchemy.orm import Mapped, mapped_column

# 记忆和世界状态使用同一个业务数据库。
from app.world.models import Base


class Vector1024(UserDefinedType):
    """pgvector 的文本绑定用于 psycopg，SQLite 使用 JSON 变体。"""

    cache_ok = True

    def get_col_spec(self, **_kwargs):
        return "vector(1024)"

    def bind_processor(self, dialect):
        return lambda value: None if value is None else json.dumps(value, separators=(",", ":"))

    def bind_expression(self, value):
        return cast(value, self)

    def result_processor(self, dialect, coltype):
        return lambda value: json.loads(value) if isinstance(value, str) else value


class MemoryEvent(Base):
    """由服务端记录的原话、来访与交付事件。"""

    __tablename__ = "memory_events"
    __table_args__ = (UniqueConstraint("save_id", "kind", "request_key", name="uq_memory_event_request"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    save_id: Mapped[int] = mapped_column(ForeignKey("saves.id"), index=True)
    kind: Mapped[str] = mapped_column(String(24))
    request_key: Mapped[str] = mapped_column(String(128))
    text: Mapped[str] = mapped_column(Text)
    round_no: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class Memory(Base):
    """一条关于玩家的长期记忆，存原文不存摘要。"""

    __tablename__ = "memories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # episodic / semantic / preference / relationship / summary
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    # 归一化主题键，同 key 的新记忆会触发旧记忆沉底
    key: Mapped[str] = mapped_column(String(128), nullable=False)
    # 事实层保原文不压缩；kind="summary" 的摘要正文也放这
    content_raw: Mapped[str] = mapped_column(Text, nullable=False)
    entities: Mapped[list[str]] = mapped_column(JSON, default=list)
    importance: Mapped[int] = mapped_column(Integer, default=5)
    source_turn: Mapped[int] = mapped_column(Integer, default=0)
    source_event_id: Mapped[int | None] = mapped_column(ForeignKey("memory_events.id", name="fk_memories_source_event"))
    source_quote: Mapped[str | None] = mapped_column(Text)
    summary_sources: Mapped[list[dict] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    version: Mapped[int] = mapped_column(Integer, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    superseded_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)


class MemoryIndex(Base):
    """一条记忆对应一份可重试的索引任务和派生向量。"""

    __tablename__ = "memory_index"
    __table_args__ = (Index("ix_memory_index_due", "state", "available_at"),)

    memory_id: Mapped[int] = mapped_column(ForeignKey("memories.id"), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime)
    lease_token: Mapped[str | None] = mapped_column(String(32))
    last_error: Mapped[str | None] = mapped_column(String(128))
    embedding: Mapped[list[float] | None] = mapped_column(
        JSON(none_as_null=True).with_variant(Vector1024(), "postgresql"), nullable=True,
    )


class ReflectionRetry(Base):
    """Failed extraction can be replayed against the original player event."""

    __tablename__ = "reflection_retries"
    __table_args__ = (Index("ix_reflection_retries_due", "state", "available_at"),)

    source_event_id: Mapped[int] = mapped_column(ForeignKey("memory_events.id"), primary_key=True)
    prompt: Mapped[str] = mapped_column(Text)
    semantic_investigation: Mapped[bool] = mapped_column(Boolean)
    state: Mapped[str] = mapped_column(String(16))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime)
    lease_token: Mapped[str | None] = mapped_column(String(32))
    last_error: Mapped[str | None] = mapped_column(String(128))
