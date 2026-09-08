"""世界状态数据模型。

四张表：
  players         谁在和 NPC 对话
  relationships   NPC 对每个玩家的态度（信任 / 好感，-10 ~ +10）
  inventory       物品在谁手里（holder: "npc" 或 "player:<id>"）
  quests          NPC 的目标任务进度（stage: 0 无线索 / 1 得到线索 / 2 确认去向）

设计要点：
  · 一个玩家只允许一条态度记录（player_id unique），态度变化用 UPDATE，防脏数据
  · item 三层分工：id = 永不改的锚 / item_key = 代码引用的可读标识 / item_name = 显示文案
  · 刻意用同步版 SQLAlchemy：LangGraph 节点是同步函数，单用户量级下同步更快更稳
"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """所有表模型的基类。继承它的类自动登记进 metadata，供 create_all 建表。"""


class Player(Base):
    """一个和 NPC 对话的玩家。一个会话线程（thread_id）对应一个玩家。"""

    __tablename__ = "players"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class Relationship(Base):
    """NPC 对某个玩家的态度。

    两个改动来源（分工原则的落点）：
      · 被动变化（玩家行为触发）由规则引擎改，可解释可复现
      · 主动表态由 update_relationship 工具改，体现 Agent 自主性
    """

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

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 三层分工：id = 永不改的锚 / key = 代码标识（文案变它不动，换场景才整体重写）/ name = 显示文案
    item_key: Mapped[str] = mapped_column(String(64), nullable=False)
    item_name: Mapped[str] = mapped_column(String(64), nullable=False)
    holder: Mapped[str] = mapped_column(String(64), nullable=False, default="npc")
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class Quest(Base):
    """NPC 的目标任务。stage 是状态机（0/1/2），clues 是追加式 JSON 数组。"""

    __tablename__ = "quests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    quest_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    stage: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    clues: Mapped[list[str]] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class TurnLog(Base):
    __tablename__ = "turn_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    player_id: Mapped[int] = mapped_column(Integer, ForeignKey("players.id"))
    turn: Mapped[int] = mapped_column(Integer, nullable=False)
    user_message: Mapped[str] = mapped_column(String(1024), nullable=False)
    npc_reply: Mapped[str] = mapped_column(String(1024), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(64), nullable=True)
    facts: Mapped[list[dict]] = mapped_column(JSON, default=list)
    trust_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(128), nullable=True)
    # 三列（9/8 外部评审加）：D9 报告的成本/延迟、D11 sweep 跨模型对比的数据来源
    model: Mapped[str] = mapped_column(String(64), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=True)
    tokens: Mapped[int] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


# 数据库文件路径。沙盒评测靠换这个环境变量指向每场景自己的 DB 文件（评审🔴1）。
import os
DB_PATH = os.getenv("MNEMOSYNE_DB", "data/world.db")


def get_engine():
    """拿到数据库引擎。表不存在会自动建（幂等，重复跑无害）。"""
    engine = create_engine(f"sqlite:///{DB_PATH}")
    Base.metadata.create_all(engine)
    return engine
