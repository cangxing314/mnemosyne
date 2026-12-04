"""按存档和当轮证据装配的角色工具。

make_tools(player_id) 按玩家生成一套工具，player_id 被闭包捕获——LLM 看不到它，
每个玩家的工具只操作自己的数据，天然多用户隔离。

@tool 装饰器把函数名 / docstring / 参数转成"工具说明书"发给 LLM，docstring 就是
说明书正文。底层函数返回 dict，工具层返回 JSON 字符串（LLM 只吃文本）。
"""

import json
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field

from langchain_core.tools import tool

from app.agent.config import turn_config
from app.memory.vectorstore import retrieve, search_lore
from app.world.commission import offer_commission
from app.world.forge import WorkKey, quote_work
from app.world.investigation import (
    ClueReport, ClueWithdrawal, edit_clue, followup_letter, interpret_clues, verify_letter,
)
from app.world.state import (
    get_world_state,
    transfer_item,
    update_relationship,
)


def make_tools(player_id: int, ablation: dict | None = None, *, request_id: str | None = None,
               source_event_id: int | None = None, memory_ids: set[int] | None = None,
               evidence_conversation: str | None = None, clue_ids: set[int] | None = None) -> list:
    """按玩家和本轮证据装配工具。"""
    turn_id = request_id or uuid4().hex
    config = turn_config(ablation)

    def action_id(name: str) -> str:
        return f"{turn_id}:tool:{name}"

    @tool
    def tool_get_world_state() -> str:
        """查询铁匠铺当前的世界状态：与玩家的关系、物品清单、任务进度。"""
        state = get_world_state(player_id, evidence_conversation=evidence_conversation,
                                current_event_id=source_event_id)
        return json.dumps(state, ensure_ascii=False)

    @tool
    def tool_search_lore(user_text: str) -> str:
        """检索铁溪镇的世界观知识（地理、人物、物品、传闻）。"""
        return json.dumps(search_lore(user_text), ensure_ascii=False)

    @tool
    def tool_recall_memory(user_text: str) -> str:
        """检索关于当前玩家的长期记忆（玩家之前说过的话、偏好）。
        user_text 填玩家本轮的完整原话，原样传入。"""
        if config["architecture"] == "naive" or not config["cross_session_memory"]:
            return "[]"
        memories = retrieve(
            user_text, str(player_id), k=config["memory_limit"],
            time_decay=config["time_decay"], importance=config["importance"],
        )
        return json.dumps([
            {"id": m.id, "key": m.key, "kind": m.kind, "content": m.content_raw, "version": m.version,
             "source_event_id": m.source_event_id}
            for m in memories
        ], ensure_ascii=False)

    @tool
    def tool_transfer_item(item_key: str, direction: Literal["give", "take"]) -> str:
        """转移普通物品。物品代号如 iron_dagger。学徒铜牌由委托流程处理。"""
        result = transfer_item(player_id, item_key, direction, action_id=action_id("transfer_item"))
        return json.dumps(result, ensure_ascii=False)

    @tool
    def tool_update_quest(clue: str = "", operation: Literal["record", "retract"] = "record",
                          clue_id: int | None = None) -> str:
        """记录与阿福有关的见闻或撤回旧线索。记录时 clue 必须逐字引用本轮玩家原话。撤回时传入 clue_id。"""
        result = edit_clue(player_id, action_id("update_quest"), source_event_id, operation, clue, clue_id)
        return json.dumps(result, ensure_ascii=False)

    @tool
    def tool_interpret_clues(
        reports: Annotated[list[ClueReport] | None, Field(max_length=4)] = None,
        withdrawals: Annotated[list[ClueWithdrawal] | None, Field(max_length=4)] = None,
    ) -> str:
        """逐条提交阿福调查的见闻和更正。引用本轮原话，分开目击、转述与不确定。"""
        result = interpret_clues(player_id, action_id("interpret_clues"), source_event_id,
                                 reports or [], withdrawals or [], allowed_clue_ids=clue_ids)
        return json.dumps(result, ensure_ascii=False)

    @tool
    def tool_followup_letter(memory_id: int) -> str:
        """用本轮召回的有效送信约定追问进度。memory_id 是记忆编号，工具返回实际送信和回信状态。"""
        return json.dumps(followup_letter(player_id, memory_id, memory_ids or set()), ensure_ascii=False)

    @tool
    def tool_verify_letter() -> str:
        """核对已经取回的孙六回信，成功后记录阿福往王都的方向。"""
        return json.dumps(verify_letter(player_id, action_id("verify_letter")), ensure_ascii=False)

    @tool
    def tool_offer_commission() -> str:
        """已有调查方向且铜牌可用时，正式提出委托。工具只提出委托，玩家之后明确接受才会交付。"""
        return json.dumps(offer_commission(player_id, action_id("offer_commission")), ensure_ascii=False)

    @tool
    def tool_quote_forge_order(
        work_key: WorkKey,
        quote: Annotated[str, Field(min_length=1, max_length=2000, description="本轮完整的工单要求原话")],
        max_copper: Annotated[int | None, Field(ge=0, description="预算上限，单位铜币")] = None,
        due_day: Annotated[Literal[0, 1] | None, Field(description="最晚交货，0 是今日，1 是明日")] = None,
        pause_order_id: Annotated[int | None, Field(ge=1, description="明确要求暂缓的已排期旧单编号")] = None,
    ) -> str:
        """给新打铁匕首或修镰刀报价。旧单和库存只有玩家在工单面板确认后才改变。"""
        result = quote_work(player_id, action_id("quote_forge_order"), source_event_id, work_key=work_key,
                            quote=quote, max_copper=max_copper, due_day=due_day, pause_order_id=pause_order_id)
        return json.dumps(result, ensure_ascii=False)

    @tool
    def tool_update_relationship(delta: Annotated[int, Field(ge=-10, le=10)], reason: str) -> str:
        """调整对玩家的信任值。delta 是变化量（正=更信任，负=更警惕），
        范围 -10 到 10。reason 说明为什么。"""
        result = update_relationship(player_id, delta, reason, action_id=action_id("update_relationship"))
        return json.dumps(result, ensure_ascii=False)

    return [
        tool_get_world_state,
        tool_search_lore,
        tool_recall_memory,
        tool_transfer_item,
        tool_update_quest if config["investigation"] == "keywords" else tool_interpret_clues,
        tool_followup_letter,
        tool_verify_letter,
        tool_offer_commission,
        tool_quote_forge_order,
        tool_update_relationship
    ]
