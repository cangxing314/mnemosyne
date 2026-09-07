"""Agent 状态图（D5-2 —— 你亲手写版）。

任务：把 5 个节点填成真实代码（D5-2a 先做 perceive，其余逐步来）。
     这是你简历第一行"基于 LangGraph 搭建状态机"的代码本体。

图的形状（v3.1 方案 4.2）：
    START → perceive → decide ──调工具──▶ act ──结果回灌──▶ decide
                          └─直接回复─▶ respond ─▶ reflect → END
    注意 act → decide 这条回环是 ReAct 核心；必须加循环上限防死循环。

perceive 节点干的事（装配）：
    把该给 LLM 看的东西凑齐——人设 prompt + 世界快照 + 玩家记忆 + 本轮相关 lore，
    存进 state，decide 节点直接用。
"""

from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from app.agent.prompts import GOAL_PROMPT, SYSTEM_PROMPT, TOOL_RULES
from app.memory.vectorstore import search_lore
from app.world.state import get_world_state
# 记忆面查需要 session——在 perceive 里自己开会话（工具同款：独立事务）
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.memory.models import Memory
from app.world.models import get_engine


class GraphState(TypedDict):
    """图的共享状态——节点间传递的"包"（运行时是 dict，这里声明它的形状）。

    perceive 填：world_snapshot / memories_text / lore_text
    decide 填：tool_call（LLM 选的工具）
    act 填：tool_result（工具执行结果）
    respond 填：npc_reply（老陈的最终回复）
    turn 用于 ReAct 防循环。
    """
    player_id: int
    user_message: str
    turn: int
    world_snapshot: dict
    memories_text: str
    lore_text: str
    tool_call: dict | None
    tool_result: str
    npc_reply: str


def perceive(state: GraphState) -> dict:
    """装配节点：把该给 LLM 看的东西凑齐，存进 state（decide 直接用）。

    三个来源：世界快照（结构化）、玩家生效记忆（面查+is_active 过滤=沉底机制兑现）、
    本轮话题相关的 lore（语义检索）。记忆和 lore 都转成文本行——LLM 只吃文本，
    且这是无损格式化（逐字段拼行），不是摘要压缩。
    return 的 dict 会被 LangGraph 合并进 state（只更新列出的字段）。
    """
    world_snapshot = get_world_state(state["player_id"])
    with Session(get_engine()) as session:
        memories = session.execute(
            select(Memory).where(
                Memory.user_id == str(state["player_id"]),
                Memory.is_active == True)
        ).scalars().all()
    memories_text = "\n".join(f"· {m.key}：{m.content_raw}" for m in memories)
    lore_hits = search_lore(state["user_message"], k=3)
    lore_text = "\n".join(x["text"] for x in lore_hits)
    return {
        "world_snapshot": world_snapshot,
        "memories_text": memories_text,
        "lore_text": lore_text,
    }


# TODO 2: decide 节点（D5-2b 再填，先留占位）
#   def decide(state: GraphState) -> dict:
#       """LLM 决策：调工具还是直接回复。"""
#       raise NotImplementedError("D5-2b 实现")


# TODO 3: act 节点（D5-2b 再填，先留占位）
#   def act(state: GraphState) -> dict:
#       """执行 LLM 选中的工具。"""
#       raise NotImplementedError("D5-2b 实现")


# TODO 4: respond 节点（D5-2b 再填，先留占位）
#   def respond(state: GraphState) -> dict:
#       """按人设生成老陈的回复。"""
#       raise NotImplementedError("D5-2b 实现")


# TODO 5: reflect 节点（D6 再填，先留占位）
#   def reflect(state: GraphState) -> dict:
#       """对话后反思：抽取新记忆写入记忆库。"""
#       raise NotImplementedError("D6 实现")


# 验证命令（项目根目录）：
#   .venv\Scripts\python.exe -c "from app.agent.graph import GraphState, perceive; print('graph OK')"
