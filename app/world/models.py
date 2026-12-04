"""世界状态数据模型：players / relationships / inventory / quests / turn_log。

一个玩家只允许一条态度记录（player_id unique），态度变化走 UPDATE 不走 INSERT。
用同步版 SQLAlchemy——LangGraph 节点是同步函数，这个量级下同步更省事。
"""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import os

from functools import lru_cache

from sqlalchemy import (
    JSON, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, create_engine, event,
)
from sqlalchemy.engine import Engine, URL, make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """表模型基类，继承它的类会自动登记进 metadata，供 create_all 建表。"""


class Player(Base):
    """玩家身份。每位玩家拥有一份独立存档。"""

    __tablename__ = "players"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class Save(Base):
    """存档 ID 采用玩家 ID，关系、记忆和世界状态共用这一归属。"""

    __tablename__ = "saves"

    id: Mapped[int] = mapped_column(ForeignKey("players.id"), primary_key=True, autoincrement=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class BrowserSession(Base):
    """浏览器凭会话标识恢复存档。数据库保存标识的摘要。"""

    __tablename__ = "browser_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    save_id: Mapped[int] = mapped_column(ForeignKey("saves.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class ChatTurn(Base):
    """已发给玩家的完整回复，供刷新和进程重启后恢复聊天。"""

    __tablename__ = "chat_turns"
    __table_args__ = (
        UniqueConstraint("save_id", "round_no"),
        UniqueConstraint("save_id", "request_id", name="uq_chat_turn_request"),
    )

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    save_id: Mapped[int] = mapped_column(ForeignKey("saves.id"))
    round_no: Mapped[int] = mapped_column(Integer)
    request_id: Mapped[str | None] = mapped_column(String(64))
    conversation_key: Mapped[str | None] = mapped_column(String(64))
    user_message: Mapped[str] = mapped_column(Text)
    npc_reply: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class ActionReceipt(Base):
    """同一份存档里，一个动作 ID 对应一组参数和一个执行结果。"""

    __tablename__ = "action_receipts"

    save_id: Mapped[int] = mapped_column(ForeignKey("saves.id"), primary_key=True)
    action_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    args_digest: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class Relationship(Base):
    """NPC 对某个玩家的态度。两个改动来源：规则引擎（确定、可复现）和
    update_relationship 工具（Agent 主动表态）。"""

    __tablename__ = "relationships"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    player_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("players.id"), unique=True
    )
    trust: Mapped[int] = mapped_column(Integer, default=0)
    affection: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class InventoryItem(Base):
    """一件物品，以及它当前在谁手里。"""

    __tablename__ = "inventory"
    __table_args__ = (UniqueConstraint("save_id", "item_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    save_id: Mapped[int] = mapped_column(ForeignKey("saves.id"))
    # id 是锚；item_key 给代码引用，文案变了它不动；item_name 是显示文案
    item_key: Mapped[str] = mapped_column(String(64), nullable=False)
    item_name: Mapped[str] = mapped_column(String(64), nullable=False)
    holder: Mapped[str] = mapped_column(String(64), nullable=False, default="npc")
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class Quest(Base):
    """NPC 的目标任务和当前委托状态。"""

    __tablename__ = "quests"
    __table_args__ = (UniqueConstraint("save_id", "quest_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    save_id: Mapped[int] = mapped_column(ForeignKey("saves.id"))
    quest_key: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    stage: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    commission_status: Mapped[str] = mapped_column(String(16), default="unoffered", server_default="unoffered")
    letter_status: Mapped[str] = mapped_column(String(16), default="not_sent", server_default="not_sent")
    clues: Mapped[list[str]] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class QuestClue(Base):
    """线索来源、可信类型和纠正事件。"""

    __tablename__ = "quest_clues"
    __table_args__ = (UniqueConstraint("save_id", "fingerprint", name="uq_quest_clue_fingerprint"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    save_id: Mapped[int] = mapped_column(ForeignKey("saves.id"))
    fingerprint: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))
    subject: Mapped[str] = mapped_column(String(32))
    direction: Mapped[str | None] = mapped_column(String(32))
    quote: Mapped[str] = mapped_column(Text)
    source_event_id: Mapped[int] = mapped_column(ForeignKey("memory_events.id"))
    correction_event_id: Mapped[int | None] = mapped_column(ForeignKey("memory_events.id"))
    supports_direction: Mapped[bool] = mapped_column(default=False)


class ForgeStock(Base):
    """存档里的可用铁料、预留铁料和唯一一份待确认报价。"""

    __tablename__ = "forge_stock"

    save_id: Mapped[int] = mapped_column(ForeignKey("saves.id"), primary_key=True, autoincrement=False)
    available_iron: Mapped[int] = mapped_column(Integer)
    reserved_iron: Mapped[int] = mapped_column(Integer)
    pending_quote_id: Mapped[str | None] = mapped_column(String(128))


class ForgeOrder(Base):
    """已排期的工单，可通过报价回执追查玩家原话。"""

    __tablename__ = "forge_orders"
    __table_args__ = (UniqueConstraint("save_id", "quote_id", name="uq_forge_order_quote"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    save_id: Mapped[int] = mapped_column(ForeignKey("saves.id"), index=True)
    work_key: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))
    delivery_day: Mapped[int] = mapped_column(Integer)
    price: Mapped[int] = mapped_column(Integer)
    quote_id: Mapped[str | None] = mapped_column(String(128))


class TurnLog(Base):
    __tablename__ = "turn_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    player_id: Mapped[int] = mapped_column(Integer, ForeignKey("players.id"))
    turn: Mapped[int] = mapped_column(Integer, nullable=False)
    user_message: Mapped[str] = mapped_column(Text)
    npc_reply: Mapped[str] = mapped_column(Text)
    tool_name: Mapped[str | None] = mapped_column(Text)
    facts: Mapped[list[dict]] = mapped_column(JSON, default=list)
    trust_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(128), nullable=True)
    # 成本与延迟，跨模型对比要用
    model: Mapped[str] = mapped_column(String(64), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=True)
    tokens: Mapped[int] = mapped_column(Integer, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64))
    decision: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


_world_engine: ContextVar[Engine | None] = ContextVar("world_engine", default=None)


@contextmanager
def use_world_engine(engine: Engine):
    """在当前调用链中使用指定的世界数据库。"""
    token = _world_engine.set(engine)
    try:
        yield
    finally:
        _world_engine.reset(token)


def database_url() -> URL:
    raw_url = os.getenv("MNEMOSYNE_DATABASE_URL")
    if raw_url:
        return make_url(raw_url)
    return URL.create("sqlite", database=os.getenv("MNEMOSYNE_DB", "data/world-v2.db"))


@lru_cache(maxsize=4)
def _database_engine(url: URL) -> Engine:
    engine = create_engine(url, pool_pre_ping=True)
    if url.get_backend_name() == "sqlite":
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys = ON")
    return engine


def get_engine() -> Engine:
    """取得当前沙盒或应用数据库的引擎。"""
    engine = _world_engine.get()
    if engine is not None:
        return engine
    return _database_engine(database_url())
