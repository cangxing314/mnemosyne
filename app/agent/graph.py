"""Agent 状态图：perceive -> decide -> (act -> decide)* -> respond -> reflect。

act -> decide 是 ReAct 回环，靠 turn 计数收口（见 route_after_decide）。
"""
import sqlite3
import json
import logging
import os
import re
import time
from functools import cache
from typing import TypedDict
from uuid import uuid4

from pydantic import ValidationError
from langgraph.checkpoint.sqlite import SqliteSaver
from dotenv import load_dotenv
from langgraph.graph import END, START, StateGraph
from langgraph.types import StreamWriter
from openai import OpenAI, OpenAIError
from sqlalchemy.orm import Session
from langgraph.config import get_stream_writer
from langchain_openai import ChatOpenAI
from langchain_core.utils.json_schema import dereference_refs
from app.agent.action_reply import UNCONFIRMED_REPLY, checked_receipt, checked_tool_result, guard_action_sentence
from app.agent.config import turn_config
from app.agent.context_budget import assemble_sections, build_sections
from app.agent.investigation_reply import grounded_reply, guided_intent
from app.agent.prompts import (GOAL_PROMPT, NO_TOOL_RULE, REFLECT_PROMPT,
                               SUMMARIZE_PROMPT, SYSTEM_PROMPT, TOOL_RULES, VOICE_REPLY_RULE)
from app.agent.rules import CLUE_TRUST, judge_relationship_change
from app.agent.tools import make_tools
from app.agent.trace import log_turn
from app.memory.reflection_retry import defer_reflection
from app.memory.sources import recent_world_events, record_player_turn
from app.memory.store import find_active, list_active, save_facts
from app.memory.summary import MAX_SUMMARY_CHARS, SUMMARY_KEY, save_summary, summary_candidates, summary_text
from app.memory import vectorstore
from app.memory.vectorstore import retrieve, search_lore
from app.world.commission import ACTION as COMMISSION_ACTION
from app.world.commission import REPLIES, offer_commission, process_commission
from app.world.investigation import introduce_apprentice, verify_letter
from app.world.models import get_engine
from app.world.state import get_world_state, update_relationship

load_dotenv(override=True)

logger = logging.getLogger(__name__)


MODEL_NAME = os.getenv("MNEMOSYNE_MODEL", "deepseek-flash")
MODEL_BASE_URL = os.getenv("MNEMOSYNE_BASE_URL", "https://api.deepseek.com")
MODEL_API_KEY = os.getenv("MNEMOSYNE_API_KEY") or os.getenv("DEEPSEEK_API_KEY", "")


MODEL_TIMEOUT = float(os.getenv("MNEMOSYNE_TIMEOUT", "120"))   # 单次请求读超时（秒）
MODEL_RETRIES = int(os.getenv("MNEMOSYNE_RETRIES", "2"))       # 失败自动重试次数

client = OpenAI(base_url=MODEL_BASE_URL, api_key=MODEL_API_KEY,
                timeout=MODEL_TIMEOUT, max_retries=MODEL_RETRIES)

# 摘要层：每 5 轮把旧摘要和新对话合并重压，同 key 覆盖、旧版自动沉底。
# 评测场景最长 3 轮，够不到阈值，300 runs 矩阵的数字不受影响。
SUMMARY_EVERY_TURNS = 5


class GraphState(TypedDict):
    """节点之间传的状态包。

    turn 是本次请求内调了几次工具（每轮归零，防 ReAct 死循环），round_no 是玩家
    第几轮对话——两者混用会让工具提前被禁（CLI 踩过）。llm_ms / llm_tokens 累计
    本轮所有 LLM 调用，由 reflect 写进 turn_log，报告的 P50/P95 取的就是它。
    """
    player_id: int
    user_message: str
    voice_input: bool
    request_id: str
    conversation_key: str | None
    source_event_id: int | None
    commission_result: dict | None
    guided_intent: str | None
    guided_facts: list[dict]
    memory_evidence: list[dict]
    tool_steps: list[dict]
    decision_outcome: str
    blocked_claims: list[str]
    turn: int
    round_no: int
    history: str
    world_snapshot: dict
    memories_text: str
    summary_text: str
    world_events: list[str]
    memory_status: str
    lore_text: str
    used_tools: list[str]
    ablation: dict
    tool_call: dict | None
    tool_result: str
    npc_reply: str
    direct_voice_reply: str
    llm_ms: int
    llm_tokens: int


def new_turn_state(player_id: int, user_message: str, round_no: int,
                   history: list[str], ablation: dict | None = None,
                   *, request_id: str | None = None, conversation_key: str | None = None,
                   voice_input: bool = False) -> dict:
    """组装传入状态图的本轮输入。"""
    return {
        "player_id": player_id,
        "user_message": user_message,
        "voice_input": voice_input,
        "request_id": request_id or uuid4().hex,
        "conversation_key": conversation_key,
        "turn": 0,
        "round_no": round_no,
        "history": "\n".join(history[-8:]),
        "used_tools": [],
        "memory_evidence": [],
        "tool_steps": [],
        "decision_outcome": "",
        "blocked_claims": [],
        "memory_status": "skipped",
        "ablation": turn_config(ablation),
    }


def commission(state: GraphState) -> dict:
    request_id = state.get("request_id") or uuid4().hex
    source_event_id = record_player_turn(
        state["player_id"], request_id, state["user_message"], state.get("round_no", 0),
        state.get("conversation_key"),
    )
    result = process_commission(state["player_id"], request_id, state["user_message"], state.get("history", ""))
    if result is not None:
        result = checked_receipt(state["player_id"], f"{request_id}:commission", COMMISSION_ACTION, result)
    return {"request_id": request_id, "source_event_id": source_event_id, "commission_result": result,
            "guided_intent": guided_intent(state["user_message"]), "guided_facts": []}


def respond_commission(state: GraphState) -> dict:
    result = state["commission_result"]
    assert result is not None
    reply = REPLIES.get(result["code"], UNCONFIRMED_REPLY)
    writer = get_stream_writer()
    writer({"reply_done": reply})
    return {
        "npc_reply": reply, "decision_outcome": result["code"],
        "used_tools": ["afu_commission"], "llm_ms": 0, "llm_tokens": 0,
    }


def respond_guided(state: GraphState) -> dict:
    """把场景互动落到世界记录和本轮对话，再通过相同的回复流送给玩家。"""
    intent = state["guided_intent"]
    save_id = state["player_id"]
    facts = []
    steps = []
    outcome = intent
    if intent == "apprentice_intro":
        introduce_apprentice(save_id)
        reply = "那副我留着。是我徒弟阿福的。他出去送货，三个月没回来了。"
    elif intent == "promise_letter":
        facts = [{"key": "promise", "kind": "commitment", "content_raw": "玩家答应给孙六送信",
                  "source_quote": state["user_message"].strip()}]
        save_facts(save_id, state["source_event_id"], facts)
        reply = "拿上这封信，去街口找货郎孙六。他常走那条路，兴许知道阿福的下落。"
    else:
        result = verify_letter(save_id, f"{state['request_id']}:tool:verify_letter")
        result = checked_tool_result(save_id, state["request_id"], "tool_verify_letter", result)
        steps = [{"tool": "tool_verify_letter", "result": result}]
        if result["ok"] and result["stage"] == 2:
            offer = offer_commission(save_id, f"{state['request_id']}:tool:offer_commission")
            offer = checked_tool_result(save_id, state["request_id"], "tool_offer_commission", offer)
            steps.append({"tool": "tool_offer_commission", "result": offer})
        reply, outcome = grounded_reply({"tool_steps": steps}) or (REPLIES["save_not_found"], result["code"])
    get_stream_writer()({"reply_done": reply})
    return {"npc_reply": reply, "decision_outcome": outcome, "guided_facts": facts,
            "tool_steps": steps, "used_tools": [step["tool"] for step in steps],
            "llm_ms": 0, "llm_tokens": 0}


def _evidence_conversation(state: GraphState) -> str | None:
    if state.get("ablation", {}).get("cross_session_memory", True):
        return None
    return state.get("conversation_key") or ""


def _turn_world_state(state: GraphState) -> dict:
    return get_world_state(state["player_id"], evidence_conversation=_evidence_conversation(state),
                           current_event_id=state.get("source_event_id"))


def perceive(state: GraphState) -> dict:
    """装配节点：世界快照 + 生效记忆 + 本轮 lore，都转成文本行存进 state。

    summary 虽然也在记忆表里，但要单独拎出来——它是压缩过的背景，混进逐条原文
    里会被模型当成原话引用。
    """
    world_snapshot = _turn_world_state(state)
    ablation = turn_config(state.get("ablation"))
    user_id = str(state["player_id"])
    # 玩家记忆和镇上知识对同一句话使用同一个向量。
    embed = cache(vectorstore.get_embedding)
    if ablation["architecture"] == "naive" or not ablation["cross_session_memory"]:
        memories = []
    elif ablation["memory_source"] == "retrieve":
        memories = retrieve(
            state["user_message"], user_id, k=ablation["memory_limit"],
            time_decay=ablation["time_decay"], importance=ablation["importance"], embed=embed,
        )
    else:
        with Session(get_engine()) as session:
            memories = list_active(session, user_id)
    summary = ""
    world_events = []
    if ablation["architecture"] != "naive" and ablation["cross_session_memory"]:
        with Session(get_engine()) as session:
            summary = summary_text(session, state["player_id"], find_active(session, user_id=user_id, key=SUMMARY_KEY))
            world_events = recent_world_events(session, state["player_id"], state.get("round_no", 0))
    memories = [memory for memory in memories if memory.kind != "summary"]
    memories_text = "\n".join(f"· {memory.key}：{memory.content_raw}" for memory in memories)
    lore_hits = search_lore(state["user_message"], k=3, embed=embed)
    lore_text = "\n".join(x["text"] for x in lore_hits)
    return {
        "ablation": ablation,
        "world_snapshot": world_snapshot,
        "memories_text": memories_text,
        "memory_evidence": [
            {"id": m.id, "key": m.key, "kind": m.kind, "version": m.version,
             "source_event_id": m.source_event_id}
            for m in memories
        ],
        "summary_text": summary,
        "world_events": world_events,
        "lore_text": lore_text,
        # 清空上一轮结果和用量，避免 checkpoint 带入旧值。
        "tool_result": "",
        "tool_call": None,
        "npc_reply": "",
        "direct_voice_reply": "",
        "llm_ms": 0,
        "llm_tokens": 0,
    }


def build_context(state: GraphState) -> str:
    """把 perceive 取到的几源拼成给 LLM 的文本，并按预算裁剪可选段落。"""
    return assemble_sections(build_sections(state))


def langchain_to_openai(t) -> dict:
    """LangChain 工具对象 -> OpenAI tools 参数格式。

    LangChain 给无参数工具生成的 schema 是 type:null，OpenAI 要求必须是 object；
    而 t.args 只是 properties 映射、没有 type 键（真 schema 在 t.tool_call_schema），
    照它判断会恒真、把真参数换成空对象，LLM 只能瞎猜参数名。C2/D2/D3/D4/D6 都栽在这。
    """
    schema = dereference_refs(t.tool_call_schema.model_json_schema())
    # 只留 OpenAI 认的三个键，schema 里的 title/description 不用下发
    params = {k: schema[k] for k in ("type", "properties", "required") if k in schema}
    if params.get("type") != "object":
        params = {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": t.name,
            "description": t.description,
            "parameters": params,
        },
    }


def _turn_tools(state: GraphState):
    return make_tools(
        state["player_id"], state.get("ablation"), request_id=state.get("request_id"),
        source_event_id=state.get("source_event_id"),
        memory_ids={memory["id"] for memory in state.get("memory_evidence", [])},
        evidence_conversation=_evidence_conversation(state),
        clue_ids={clue["id"] for clue in state.get("world_snapshot", {}).get("evidence", [])},
    )


def decide(state: GraphState) -> dict:
    """调工具还是直接回复。有 tool_calls 就存进 state，没有就留 None 走 respond。"""
    if "tool_quote_forge_order" in state.get("used_tools", []):
        return {"tool_call": None}
    tools_openai = [
        langchain_to_openai(tool)
        for tool in _turn_tools(state)
    ]
    system = SYSTEM_PROMPT + "\n\n" + GOAL_PROMPT + "\n\n" + TOOL_RULES
    if state.get("voice_input") and not state.get("turn"):
        system += "\n\n需要工具时先调用工具。能直接回答时，按以下格式给出完整台词。\n" + VOICE_REPLY_RULE
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": build_context(state) + "\n\n【玩家本轮的话】\n" + state["user_message"]},
    ]
    # decide 在回环里会跑多次，这里的耗时和 token 是累加到 state 上的，不是覆盖
    start = time.perf_counter()
    resp = client.chat.completions.create(model=MODEL_NAME,
                                          messages=messages, tools=tools_openai)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    used_tokens = resp.usage.total_tokens if resp.usage else 0
    choice = resp.choices[0]
    tc = choice.message.tool_calls
    direct_reply = ""
    if tc:
        try:
            args = json.loads(tc[0].function.arguments)
        except (TypeError, ValueError):
            args = None
        tool_call = {"name": tc[0].function.name, "args": args}
    else:
        tool_call = None
        if state.get("voice_input") and not state.get("turn") and choice.finish_reason == "stop":
            direct_reply = (choice.message.content or "").strip()
    return {"tool_call": tool_call, "direct_voice_reply": direct_reply,
            "llm_ms": state.get("llm_ms", 0) + elapsed_ms,
            "llm_tokens": state.get("llm_tokens", 0) + used_tokens}


def act(state: GraphState) -> dict:
    """执行 LLM 选中的工具，结果回灌 state，turn 加一。

    两处参数兜底：模型习惯把参数名填成 query（我们叫 user_text），偶尔干脆不填。
    检索输入本来就该是玩家本轮原话，都在代码层补上，不让一个参数失误炸掉整批。
    """
    tools = {tool.name: tool for tool in _turn_tools(state)}
    tool_call = state["tool_call"]
    name = tool_call["name"]
    args = tool_call["args"]
    if not isinstance(args, dict):
        result = {"ok": False, "code": "invalid_tool_arguments"}
        return _tool_update(state, name, result)
    # 模型习惯把参数名填成 query，我们这边叫 user_text，这里翻译一下
    if "query" in args and "user_text" not in args:
        args = {"user_text": args["query"]}
    # 空参数兜底：不填就用玩家本轮原话。缺了会导致 pydantic 抛 required，
    # 整批评测跑挂（C2 踩过）
    if tool_call["name"] in ("tool_recall_memory", "tool_search_lore") and not args.get("user_text"):
        args = {"user_text": state["user_message"]}
    tool = tools.get(tool_call["name"])
    try:
        result = tool.invoke(args) if tool is not None else '{"ok": false, "code": "unknown_tool"}'
    except ValidationError:
        result = '{"ok": false, "code": "invalid_tool_arguments"}'
    payload = json.loads(result)
    if isinstance(payload, dict) and payload.get("code") not in {"invalid_tool_arguments", "unknown_tool"}:
        payload = checked_tool_result(state["player_id"], state["request_id"], name, payload)
    return _tool_update(state, name, payload)


def _tool_update(state: GraphState, name: str, payload) -> dict:
    result = payload if isinstance(payload, dict) else {"ok": True, "items": payload}
    update = {
        "tool_result": json.dumps(result, ensure_ascii=False),
        "tool_steps": [*state.get("tool_steps", []), {"tool": name, "result": result}],
        "turn": state["turn"] + 1,
        "used_tools": [*state.get("used_tools", []), name],
    }
    if name in {"tool_update_quest", "tool_interpret_clues", "tool_verify_letter", "tool_offer_commission",
                "tool_transfer_item", "tool_update_relationship"} and result.get("ok"):
        update["world_snapshot"] = _turn_world_state(state)
    if name == "tool_recall_memory" and isinstance(payload, list):
        known = {entry["id"]: entry for entry in state.get("memory_evidence", [])}
        known.update({entry["id"]: entry for entry in payload})
        update["memory_evidence"] = list(known.values())
    return update


# 混进台词的工具调用文本长这样，只匹配这些形状，避免误伤正常台词。
_TOOL_TAG = (r"(?:tool_call|invoke|parameter|tool_\w+|update_quest|update_relationship"
             r"|transfer_item|get_world_state|search_lore|recall_memory)")
_TOOL_TEXT_PATTERNS = [
    # 成对标签，以及模型拿工具名直接当标签用的情况
    re.compile(rf"<({_TOOL_TAG})[\s\S]*?</\1>", re.I),
    # 只有一半的孤立标签
    re.compile(rf"</?{_TOOL_TAG}[^>]*>", re.I),
    # 裸 JSON
    re.compile(r'\{\s*"name"\s*:\s*"[^"]*"\s*,\s*"arguments"\s*:[\s\S]*?\}\s*\}?', re.I),
]


def _strip_tool_text(text: str) -> str:
    """删掉混进台词的工具调用文本。

    respond 不给 tools，模型想调工具就只能打字，台词里会混进 <tool_call>…，
    玩家看得见。NO_TOOL_RULE 是主防线，这里兜底。
    """
    for p in _TOOL_TEXT_PATTERNS:
        text = p.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        print("respond 输出全是工具文本，清洗后为空")
    return text


def respond(state: GraphState) -> dict:
    """生成老陈的最终回复，不给工具。

    tool_result 用 get 取——没调工具时这个键从没被填过，直接下标会 KeyError。
    """
    grounded = grounded_reply(state)
    if grounded:
        reply, outcome = grounded
        get_stream_writer()({"reply_done": reply})
        return {"npc_reply": reply, "decision_outcome": outcome}

    writer = get_stream_writer()
    parts = []
    blocked_claims = []
    pending = ""

    def release(text):
        if not text.strip():
            parts.append(text)
            return
        clean = _strip_tool_text(text)
        if not clean:
            return
        safe, blocked = guard_action_sentence(clean, state.get("player_id"), lambda: _turn_world_state(state))
        if blocked:
            blocked_claims.append(blocked)
            if clean.startswith(("“", '"', "「", "『")):
                safe = clean[0] + safe
            if clean.endswith(("”", '"', "」", "』")):
                safe += clean[-1]
        else:
            safe = text if clean == text.strip() else clean
        parts.append(safe)
        return safe

    def publish_sentences(text, *, stream):
        # 可能是模型输出的工具标签或 JSON，保留到清洗完成后再按句发送。
        boundary = re.search(r"[<{]", text) if stream else None
        ready = text[:boundary.start()] if boundary else text
        start = 0
        for end in re.finditer(r'[。！？!?]+[”"」』）]*', ready):
            line = release(text[start:end.end()])
            if line and stream:
                writer({"token": line})
            start = end.end()
        return text[start:]

    investigation_question = any(topic in state.get("user_message", "") for topic in (
        "阿福", "铜牌", "孙六", "回信", "黑斗篷", "信物", "牌子",
    ))
    direct_reply = state.get("direct_voice_reply", "")
    if (direct_reply and not state.get("tool_steps") and not investigation_question
            and re.fullmatch(r'“[^“”<>\n]{1,72}”(?:\s*（[^（）“”<>\n]{1,24}）)?', direct_reply)
            and _strip_tool_text(direct_reply) == direct_reply):
        release(publish_sentences(direct_reply, stream=False))
        reply = "".join(parts).strip()
        writer({"reply_done": reply})
        return {"npc_reply": reply, "decision_outcome": "dialogue", "blocked_claims": blocked_claims}

    context = build_context(state)
    user_content = context + "\n\n【玩家本轮的话】\n" + state["user_message"]
    system = SYSTEM_PROMPT + "\n\n" + GOAL_PROMPT + "\n\n" + NO_TOOL_RULE
    if state.get("voice_input"):
        system += "\n\n" + VOICE_REPLY_RULE
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]

    # 句子校验后再广播，跨分片的动作声称不会提前发送。
    used_tokens = 0
    llm = ChatOpenAI(
        model=MODEL_NAME,
        base_url=MODEL_BASE_URL,
        api_key=MODEL_API_KEY,
        stream_usage=True,
        timeout=MODEL_TIMEOUT,          # 流式最容易挂住不回，超时必须给
        max_retries=MODEL_RETRIES,
    )
    start = time.perf_counter()
    for chunk in llm.stream(messages):
        token = chunk.content or ""
        if token:
            pending = publish_sentences(pending + token, stream=True)
        if getattr(chunk, "usage_metadata", None):
            used_tokens = chunk.usage_metadata.get("total_tokens", 0)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    if pending:
        clean_tail = _strip_tool_text(pending)
        if clean_tail:
            leading = pending[:len(pending) - len(pending.lstrip())]
            release(publish_sentences(leading + clean_tail, stream=False))
    reply = "".join(parts).strip()
    writer({"reply_done": reply})
    return {"npc_reply": reply, "decision_outcome": "dialogue", "blocked_claims": blocked_claims,
            "llm_ms": state.get("llm_ms", 0) + elapsed_ms,
            "llm_tokens": state.get("llm_tokens", 0) + used_tokens}


def _maybe_summarize(round_no: int, player_id: int, source_event_id: int | None, acc: dict) -> None:
    if source_event_id is None or (round_no + 1) % SUMMARY_EVERY_TURNS != 0:
        return
    candidates = summary_candidates(player_id, source_event_id)
    if not candidates:
        return

    prompt = SUMMARIZE_PROMPT.replace("{candidates}", json.dumps(candidates, ensure_ascii=False))
    start = time.perf_counter()
    try:
        resp = client.chat.completions.create(model=MODEL_NAME, messages=[{"role": "system", "content": prompt}])
        acc["llm_tokens"] += resp.usage.total_tokens if resp.usage else 0
        content = (resp.choices[0].message.content or "") if resp.choices else ""
        selection = _parse_json_array(content)
    except (OpenAIError, ValueError) as exc:
        logger.warning("摘要请求或选择失败，保留已有摘要（player=%s, round=%s, error=%s）",
                       player_id, round_no, type(exc).__name__)
        return
    finally:
        acc["llm_ms"] += int((time.perf_counter() - start) * 1000)

    allowed = {entry["event_id"]: entry["quote"] for entry in candidates}
    entries = []
    length = 0
    for item in selection:
        if not isinstance(item, dict) or type(item.get("event_id")) is not int or not isinstance(item.get("quote"), str):
            continue
        event_id, quote = item["event_id"], item["quote"].strip()
        if not quote or quote not in allowed.get(event_id, "") or length + len(quote) + bool(entries) > MAX_SUMMARY_CHARS:
            continue
        entries.append({"event_id": event_id, "quote": quote})
        allowed.pop(event_id)
        length += len(quote) + (len(entries) > 1)
        if len(entries) == 5:
            break
    if entries or not selection:
        save_summary(player_id, source_event_id, entries)
    else:
        logger.warning("摘要没有可验证的原话，保留已有摘要（player=%s, round=%s）", player_id, round_no)


def _parse_json_array(text: str) -> list:
    try:
        items = json.loads(text)
    except json.JSONDecodeError:
        lo, hi = text.find("["), text.rfind("]")
        if lo == -1 or hi <= lo:
            raise
        items = json.loads(text[lo:hi + 1])
    if not isinstance(items, list):
        raise ValueError("模型结果必须是 JSON 数组")
    return items


def _parse_reflection_facts(text: str, user_message: str) -> list[dict[str, str]]:
    """解析事实数组；单条格式错误只跳过该条。"""
    items = _parse_json_array(text)

    facts = {}
    fields = ("key", "kind", "content_raw", "source_quote")
    kinds = ("episodic", "preference", "semantic", "commitment")
    promise_cues = ("答应", "说好", "约定", "改帮", "改给", "给你带", "替你", "帮你", "捎", "送信")
    for i, item in enumerate(items):
        if not isinstance(item, dict) or not all(
            isinstance(item.get(field), str) and item[field].strip() for field in fields
        ):
            logger.warning("跳过第 %s 条反思事实：字段缺失或类型错误", i + 1)
            continue
        fact = {field: item[field].strip() for field in fields}
        if fact["kind"] not in kinds or len(fact["key"]) > 128 or fact["key"] == SUMMARY_KEY:
            logger.warning("跳过第 %s 条反思事实：类型或主题键不合法", i + 1)
            continue
        if fact["source_quote"] not in user_message:
            logger.warning("跳过第 %s 条反思事实：引用不在玩家原话中", i + 1)
            continue
        if fact["kind"] == "commitment" or fact["key"].startswith("promise"):
            # 一个人只保留一份当前约定；模型偶尔把 promise_ore / promise_letter 当成新 key。
            fact["key"] = "promise"
        if fact["key"] == "promise" and not any(cue in fact["source_quote"] for cue in promise_cues):
            # 工单暂停、修刀、交付不是承诺；没有承诺原话就不许覆盖已有 promise。
            logger.warning("跳过第 %s 条反思事实：promise 缺少承诺原话", i + 1)
            continue
        facts[fact["key"]] = fact
    return list(facts.values())


def extract_reflection(prompt: str, user_message: str, semantic: bool, acc: dict) -> list[dict]:
    start = time.perf_counter()
    try:
        resp = client.chat.completions.create(model=MODEL_NAME, messages=[{"role": "system", "content": prompt}])
        acc["llm_tokens"] += resp.usage.total_tokens if resp.usage else 0
    finally:
        acc["llm_ms"] += int((time.perf_counter() - start) * 1000)
    text = (resp.choices[0].message.content or "") if resp.choices else ""
    return [fact for fact in _parse_reflection_facts(text.strip(), user_message)
            if not semantic or fact["key"] != "clue_afu"]


def reflect(state: GraphState, *, writer: StreamWriter = lambda _: None) -> dict:
    """从本轮对话里抽值得长期记住的事实，写进记忆库。

    事实、版本和待索引任务一起提交。
    """
    skip_reflect = (state.get("ablation", {}).get("reflection") is False
                    or state.get("commission_result") is not None or state.get("guided_intent") is not None)
    facts = state.get("guided_facts", [])
    semantic = state.get("ablation", {}).get("investigation") == "semantic"
    memory_status = "saved" if facts else "skipped"
    # 先垫上 decide/respond 的累计，reflect 自己那份在下面加；不能放进 if，末尾要用
    acc = {"llm_ms": state.get("llm_ms", 0), "llm_tokens": state.get("llm_tokens", 0)}
    if not skip_reflect:
        source_event_id = state.get("source_event_id")
        if source_event_id is None:
            source_event_id = record_player_turn(
                state["player_id"], state.get("request_id") or uuid4().hex,
                state["user_message"], state.get("round_no", 0), state.get("conversation_key"),
            )
        with Session(get_engine()) as session:
            promise = find_active(session, user_id=str(state["player_id"]), key="promise")
            promise_text = promise.content_raw if promise else "无"
        dialogue = "玩家:" + state["user_message"] + "\n老陈:" + state.get("npc_reply", "")
        filled_prompt = (REFLECT_PROMPT.replace("{current_promise}", promise_text)
                         .replace("{dialogue}", dialogue))
        try:
            facts = extract_reflection(filled_prompt, state["user_message"], semantic, acc)
        except (OpenAIError, ValueError) as exc:
            memory_status = defer_reflection(state["player_id"], source_event_id, filled_prompt, semantic, type(exc).__name__)
            logger.warning("反思未完成（player=%s, round=%s, status=%s, error=%s）",
                           state["player_id"], state.get("round_no", 0), memory_status, type(exc).__name__)
        else:
            save_facts(state["player_id"], source_event_id, facts)
            memory_status = "saved" if facts else "no_facts"

        _maybe_summarize(state.get("round_no", 0), state["player_id"], source_event_id, acc)

    # 有效线索按回执加信任，其他日常互动沿用关系规则。
    delta, reason = judge_relationship_change(state["user_message"], keyword_clues=not semantic)
    if semantic and any(step["tool"] == "tool_interpret_clues" and step["result"].get("recorded_kinds")
                        for step in state.get("tool_steps", [])):
        delta, reason = CLUE_TRUST
    if delta != 0:
        request_id = state.get("request_id")
        action_id = f"{request_id}:rule:trust" if request_id else None
        update_relationship(state["player_id"], delta, reason, action_id=action_id)

    # 只记录，不改业务；评测报告全靠这张表
    log_turn(
        player_id=state["player_id"],
        turn=state.get("round_no", 0),
        user_message=state["user_message"],
        npc_reply=state.get("npc_reply", ""),
        # 记全部工具不是最后一个：一轮内可能先记线索再给信物，只留最后一个会失真
        tool_name=",".join(state.get("used_tools", [])) or None,
        facts=facts,
        trust_delta=delta,
        reason=reason if delta != 0 else None,
        model=MODEL_NAME,
        latency_ms=acc["llm_ms"],
        tokens=acc["llm_tokens"],
        request_id=state.get("request_id"),
        decision=_decision_trace(state),
    )

    writer({"memory_status": memory_status})
    return {**acc, "memory_status": memory_status}


def _decision_trace(state: GraphState) -> dict:
    fields = ("ok", "code", "action_id", "memory_id", "memory_version", "memory_source_event_id",
              "id", "source_event_id", "correction_event_id", "clue_ids", "stage", "holder", "item_key",
              "letter_status", "retracted_clue_ids", "recorded_kinds", "quote_id", "price", "delivery_day", "receipt_verified")
    steps = [
        {"tool": step["tool"], **{key: step["result"][key] for key in fields if key in step["result"]}}
        for step in state.get("tool_steps", [])
    ]
    if state.get("commission_result"):
        receipt = state["commission_result"]
        steps.insert(0, {"tool": "afu_commission", **{key: receipt[key] for key in fields if key in receipt}})
    return {
        "source_event_id": state.get("source_event_id"),
        "memory_candidates": state.get("memory_evidence", []),
        "steps": steps,
        "outcome": state.get("decision_outcome") or "dialogue",
        "blocked_claims": state.get("blocked_claims", []),
    }


def route_after_decide(state: GraphState) -> str:
    """decide 之后的路口：还有工具可用就去 act，否则去 respond。

    turn < 3 是防死循环上限；另外挡一层同工具不重复——模型会把同一件事拆成两次
    调用，update_quest 的幂等挡不住，stage 会连涨两格。
    """
    tc = state["tool_call"]
    if tc and state["turn"] < 3 and tc["name"] not in state.get("used_tools", []):
        return "act"
    else:
        return "respond"


def _route_after_commission(state: GraphState) -> str:
    if (state["commission_result"] or {}).get("code") not in (None, "no_direction", "no_offer", "status"):
        return "receipt"
    return "guided" if state["guided_intent"] else "talk"


def build_graph(use_checkpoint: bool = True):
    """组装状态图。act -> decide 那条回环边就是 ReAct。

    use_checkpoint=False 给 SSE 用——SqliteSaver 不支持异步 astream，而流式那条路
    的 reflect 照常写库，历史恢复不依赖 checkpoint。
    """
    graph = StateGraph(GraphState)
    graph.add_node("commission", commission)
    graph.add_node("respond_commission", respond_commission)
    graph.add_node("respond_guided", respond_guided)
    graph.add_node("perceive", perceive)
    graph.add_node("decide", decide)
    graph.add_node("act", act)
    graph.add_node("respond", respond)
    graph.add_node("reflect", reflect)
    graph.add_edge(START, "commission")
    graph.add_conditional_edges(
        "commission", _route_after_commission,
        {"receipt": "respond_commission", "guided": "respond_guided", "talk": "perceive"},
    )
    graph.add_edge("respond_commission", "reflect")
    graph.add_edge("respond_guided", "reflect")
    graph.add_edge("perceive", "decide")
    graph.add_conditional_edges("decide", route_after_decide,
                                {"act": "act", "respond": "respond"})
    graph.add_edge("act", "decide")
    graph.add_edge("respond", "reflect")
    graph.add_edge("reflect", END)
    if use_checkpoint:
        conn = sqlite3.connect("data/checkpoints.db", check_same_thread=False)
        saver = SqliteSaver(conn)
        return graph.compile(checkpointer=saver)
    return graph.compile()
