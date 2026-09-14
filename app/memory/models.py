"""长期记忆数据模型——三层记忆的"事实层"。

核心机制（版本沉底）：
  玩家说"我住北京" → 记一条 key=residence 的记忆 →
  30 轮后说"我搬杭州了" → 新记忆写入，旧记忆 is_active=False（沉底），
  只召回新版本。这是记忆系统与 RAG 的分界线：RAG 只增不判，记忆会作废旧值。

三个字段合作完成沉底：
  key            触发器（同 key 新记忆 → 触发覆盖）
  is_active      开关（置 False = 沉底，检索只取 active）
  superseded_by  线索（被哪条新记忆取代，版本链可追溯）
"""

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

# 复用 world 的 Base 与 get_engine：世界状态 + 记忆同库（data/world.db），一张库全包
from app.world.models import Base


class Memory(Base):
    """一条关于玩家的长期记忆（保原文，晚过滤）。

    字段速查（忘了就来看）：
      id            主键（数据库自增编号，永不改的锚）
      user_id       记忆属于哪个玩家（检索时按它隔离，防止记忆串号）
      kind          记忆类别：episodic 事件 / semantic 语义 / preference 偏好 / relationship 关系
                    / summary 摘要（有损压缩的背景，key 固定 "summary"，永远只有一条生效）
      key           归一化主题键（如 residence 住处）：同 key 新记忆触发旧记忆沉底
      content_raw   记忆原文（不存摘要——论文实证原文版全指标胜出）
      entities      关联实体列表（如 ["陈默", "铁匕首"]）
      importance    重要度 1-10（检索排序的加权项）
      source_turn   产生于第几轮对话（时间衰减的依据）
      created_at    写入时间
      version       同 key 的第几版（每次覆盖 +1）
      is_active     是否生效（False = 已沉底，检索只取 True）
      superseded_by 被哪条新记忆取代（版本链线索，未取代为 None）
    """

    __tablename__ = "memories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # 记忆五分类：episodic 事件 / semantic 语义 / preference 偏好 / relationship 关系 / summary 摘要
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    # 归一化键：同 key 的新记忆会触发旧记忆沉底
    key: Mapped[str] = mapped_column(String(128), nullable=False)
    # 事实层保原文不压缩（论文实证：原文版全指标胜出）；
    # 摘要层（kind="summary"）存压缩后的背景，这里放摘要正文。
    content_raw: Mapped[str] = mapped_column(Text, nullable=False)
    entities: Mapped[list[str]] = mapped_column(JSON, default=list)
    importance: Mapped[int] = mapped_column(Integer, default=5)
    source_turn: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    version: Mapped[int] = mapped_column(Integer, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    superseded_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
