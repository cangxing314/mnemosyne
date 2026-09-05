"""世界状态数据模型（D2a —— 角色无关）。

四张表各司其职：

  players         谁在和 NPC 对话
  relationships   NPC 对每个玩家的态度（信任 / 好感）
  inventory       物品在谁手里
  quests          NPC 的目标任务进行到哪一步

角色设定（NPC 是谁、世界观是什么）没定也不影响这套 schema——
表结构跟"铁匠"还是"酒馆老板"无关，D2b 只需换种子数据的内容。

为什么用同步版 SQLAlchemy 而不是 async？
  黑马课你学的是 async 版，这里刻意选同步：
  LangGraph 的节点函数是同步的（D1 的 hello_graph 里那两个函数就是），
  在同步节点里塞 async 引擎要写事件循环桥接，复杂度上去收益为零。
  单用户 + SQLite 的量级，同步 Session 又快又稳。这个取舍面试可以讲。
"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """所有表模型的基类。"""


class Player(Base):
    """一个和 NPC 对话的玩家。一个会话线程（thread_id）对应一个玩家。"""

    __tablename__ = "players"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class Relationship(Base):
    """NPC 对某个玩家的态度。

    trust / affection 取值 -10 ~ +10。

    两种改动来源（面试重点：分工原则的落点）：
      · 被动变化（玩家行为触发，如辱骂 → trust-2）由【规则引擎】改，可解释可复现
      · 主动表态（NPC 主动觉得这人值得信任）由【update_relationship 工具】改，体现 Agent 自主性
    """

    __tablename__ = "relationships"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"), unique=True)
    trust: Mapped[int] = mapped_column(Integer, default=0)
    affection: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class InventoryItem(Base):
    """一件物品，以及它当前在谁手里。

    holder 的取值约定：
      "npc"          在 NPC 手里
      "player:<id>"  在某个玩家手里（transfer_item 工具改的就是这个字段）
    """

    __tablename__ = "inventory"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_key: Mapped[str] = mapped_column(String(64), nullable=False)  # 代号：iron_dagger
    item_name: Mapped[str] = mapped_column(String(64), nullable=False)  # 显示名：铁匕首
    holder: Mapped[str] = mapped_column(String(64), nullable=False, default="npc")
    qty: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class Quest(Base):
    """NPC 的目标任务。

    stage 约定（v3 方案第 2 节）：
      0 = 无线索
      1 = 得到线索
      2 = 确认去向
    clues 是 JSON 数组，记录玩家提供的线索原文（update_quest 工具往里追加）。
    """

    __tablename__ = "quests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    quest_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    stage: Mapped[int] = mapped_column(Integer, default=0)
    clues: Mapped[list] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


# 数据库文件位置。data/ 已被 .gitignore 忽略，不会进 git。
DB_PATH = "data/world.db"


def get_engine():
    """拿到数据库引擎。表不存在会自动建（幂等，重复跑无害）。"""
    engine = create_engine(f"sqlite:///{DB_PATH}")
    Base.metadata.create_all(engine)
    return engine
