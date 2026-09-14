"""Agent 状态图（LangGraph 五节点状态机）。

图的形状：
    START → perceive → decide ──调工具──▶ act ──结果回灌──▶ decide
                          └─直接回复─▶ respond ─▶ reflect → END
    act → decide 回环是 ReAct 核心；build_graph 里用 turn 计数防死循环。

节点职责：
    perceive 装配：世界快照 + 玩家记忆 + 本轮 lore → 转文本存 state
    decide 决策：LLM 带工具说明书判断——调工具还是直接回复
    act 行动：执行 LLM 选中的工具，结果回灌
    respond 回复：按人设生成老陈的话
    reflect 反思：对话后抽取新记忆（D6 实现）
"""
import sqlite3
import json
import os
import re
import time
from typing import TypedDict
from langgraph.checkpoint.sqlite import SqliteSaver
from dotenv import load_dotenv
from langgraph.graph import END, START, StateGraph
from openai import OpenAI
from sqlalchemy import select
from sqlalchemy.orm import Session
from langgraph.config import get_stream_writer
from langchain_openai import ChatOpenAI
from app.agent.prompts import (GOAL_PROMPT, NO_TOOL_RULE, REFLECT_PROMPT,
                               SUMMARIZE_PROMPT, SYSTEM_PROMPT, TOOL_RULES)
from app.agent.rules import judge_relationship_change
from app.agent.tools import make_tools
from app.agent.trace import log_turn
from app.memory.models import Memory
from app.memory.store import supersede, find_active
from app.memory.vectorstore import index_memory, search_lore,retrieve
from app.world.models import get_engine
from app.world.state import get_world_state, update_relationship

# override=True：以项目根目录的 .env 为准，防止系统里残留的旧环境变量
# （踩坑记录 2026-09-10：系统 Machine 作用域留了个失效的 DEEPSEEK_API_KEY，
#  默认的 load_dotenv() 不覆盖已存在的环境变量 → 坏 key 压住 .env 的好 key → 401）
load_dotenv(override=True)

# 开发大脑：DeepSeek（GLM-5.3 余额不足触发备胎预案，见自省文档坑 15）。
# 抽成常量：原先三处各写一遍，D11 sweep 换模型时漏改一处就会出现"半个模型混跑"的假数字。
# 用官方名而非旧别名 "deepseek-chat"——9/11 实测 resp.model 返回 deepseek-flash，
# 官方页也只列 deepseek-flash / deepseek-v4-pro，别名随时可能下线（自省坑 53）。
#
# D11 起三个都可以用环境变量覆盖（跨模型 sweep 用）；**不设环境变量时默认值与原来完全一致**，
# 所以正常跑评测/起服务的行为一个字节都没变。
#   MNEMOSYNE_MODEL     模型 id        默认 deepseek-flash
#   MNEMOSYNE_BASE_URL  接口地址       默认 https://api.deepseek.com
#   MNEMOSYNE_API_KEY   密钥           默认取 DEEPSEEK_API_KEY
# ⚠️ 下面这个 client 是**模块 import 时**就建好的：同一个进程里事后改 os.environ 不起作用。
#    sweep 必须一个模型起一个子进程（见 scripts/sweep.py），不能在一个进程里循环换模型。
MODEL_NAME = os.getenv("MNEMOSYNE_MODEL", "deepseek-flash")
MODEL_BASE_URL = os.getenv("MNEMOSYNE_BASE_URL", "https://api.deepseek.com")
MODEL_API_KEY = os.getenv("MNEMOSYNE_API_KEY") or os.getenv("DEEPSEEK_API_KEY", "")

# 网络超时与重试：**必须显式给**，否则吃 SDK 默认值（超时 600s × 重试 2 次 = 最坏
# 单次调用卡 30 分钟）。9/14 实测事故：glm-5.2 跑批卡在 E2 场景 36 分钟不动、
# CPU 只耗 13 秒、8 条连接全挂在代理上——一个 flaky 请求就能把整轮跑批拖死，
# 而 eval_runner 没有断点续跑，等于几十个场景白跑。
# 给了超时后最坏情况变成"这轮抛错、该场景记失败、跑批继续走"，不会无限等待。
MODEL_TIMEOUT = float(os.getenv("MNEMOSYNE_TIMEOUT", "120"))   # 单次请求读超时（秒）
MODEL_RETRIES = int(os.getenv("MNEMOSYNE_RETRIES", "2"))       # 失败自动重试次数

client = OpenAI(base_url=MODEL_BASE_URL, api_key=MODEL_API_KEY,
                timeout=MODEL_TIMEOUT, max_retries=MODEL_RETRIES)

# ══════════ 摘要层参数（方案 5.1 第②层：有损压缩）══════════
# 滚雪球：每 SUMMARY_EVERY_TURNS 轮，把"旧摘要 + 最近这段对话"交给 LLM
# 合并重压成一段 ≤200 字的新摘要，用同一个 key 覆盖旧版（旧的自动沉底）。
# 阈值 5 是方案原文。注意：评测场景最长 3 轮 → 现有 300 runs 矩阵踩不到这个门槛，
# 数字不受影响；真实会话（CLI 的 turn_count / 网页的 history）会一直涨，触发成立。
SUMMARY_EVERY_TURNS = 5
SUMMARY_KEY = "summary"          # 固定 key：滚雪球靠"同 key 覆盖"实现
SUMMARY_IMPORTANCE = 8           # 检索加权项：长会话里它是最该被想起的那条背景


class GraphState(TypedDict):
    """图的共享状态——节点间传递的"包"（运行时是 dict，这里声明它的形状）。

    perceive 填：world_snapshot / memories_text / summary_text / lore_text
    decide 填：tool_call（LLM 选的工具）
    act 填：tool_result（工具执行结果）
    respond 填：npc_reply（老陈的最终回复）
    turn 用于 ReAct 防循环（本轮调了几次工具，每轮归零）。
    round_no 是"玩家第几轮对话"，只用于记忆的 source_turn 和 turn_log 的轮次——
    跟 turn 不是一个概念，别混用（CLI 曾把轮次填进 turn，导致第 3 轮后工具被禁）。
    llm_ms / llm_tokens：本轮所有 LLM 调用的耗时与 token 累计（decide+act+respond+
    reflect 各自往上加），由 reflect 写进 turn_log 的 latency_ms/tokens 两列——
    D9 报告的 P50/P95 延迟与单场景成本取的就是这两个数。
    """
    player_id: int
    user_message: str
    turn: int
    round_no: int
    history: str
    world_snapshot: dict
    memories_text: str
    summary_text: str
    lore_text: str
    used_tools: list[str]
    ablation: dict
    tool_call: dict | None
    tool_result: str
    npc_reply: str
    llm_ms: int
    llm_tokens: int


def perceive(state: GraphState) -> dict:
    """装配节点：把该给 LLM 看的东西凑齐，存进 state（decide 直接用）。

    三个来源：世界快照（结构化）、玩家生效记忆（面查+is_active 过滤=沉底机制兑现）、
    本轮话题相关的 lore（语义检索）。记忆和 lore 都转成文本行——LLM 只吃文本，
    且这是无损格式化（逐字段拼行），不是摘要压缩。
    摘要层（kind="summary"）混在记忆表里，但要单拎出来——它是压缩过的背景，
    与"一句一句的原文事实"不是一个分辨率，混着给容易被当原话引用。
    return 的 dict 会被 LangGraph 合并进 state（只更新列出的字段）。
    """
    world_snapshot = get_world_state(state["player_id"])
    ablation = state.get("ablation") or {}
    if ablation.get("architecture") == "naive":
        memories = []  # naive：不要长期记忆
    elif ablation.get("memory_source") == "retrieve":
        memories = retrieve(state["user_message"], str(state["player_id"]), k=5,
    time_decay=ablation.get("time_decay", True),
    importance=ablation.get("importance", True),
        )
    else:
        with Session(get_engine()) as session:
            memories = session.execute(
                select(Memory).where(
                    Memory.user_id == str(state["player_id"]),
                    Memory.is_active == True)
            ).scalars().all()
    # 摘要（kind/key = "summary"）从记忆列表里单拎出来：它是"压缩背景"，
    # 不是具体事实。混在事实列表里会被 LLM 当成精确原话引用。
    summary_text = ""
    mem_lines = []
    for m in memories:
        if m.key == SUMMARY_KEY:
            summary_text = m.content_raw
        else:
            mem_lines.append(f"· {m.key}：{m.content_raw}")
    memories_text = "\n".join(mem_lines)
    lore_hits = search_lore(state["user_message"], k=3)
    lore_text = "\n".join(x["text"] for x in lore_hits)
    return {
        "world_snapshot": world_snapshot,
        "memories_text": memories_text,
        "summary_text": summary_text,
        "lore_text": lore_text,
    }


def build_context(state: GraphState) -> str:
    """把 perceive 装配的那几源拼成一段连贯文本（LLM 只读文本）。

    职责分离：perceive 管取数据，build_context 管排版——
    数据是公用的，排版是各节点的口味（respond 会排成另一种样子）。
    摘要段排在事实记忆之前：分辨率从低到高，模型不容易把概括当原话。
    """
    world_snapshot = state["world_snapshot"]
    quests_text = "、".join(
        f"{q['title']}(stage {q['stage']})" for q in world_snapshot["quests"]
    )
    items_text = "、".join(
        f"{i['item_name']}({i['holder']})" for i in world_snapshot["inventory"]
    )
    ctx = f"""【最近的对话】
{state.get("history", "")}

【世界状态】
信任: {world_snapshot["trust"]} | 好感: {world_snapshot["affection"]}
任务: {quests_text}
物品: {items_text}"""
    # 摘要单列一段，且排在事实记忆**前面**——先给粗背景、再给准事实，
    # 顺序上就是"分辨率从低到高"，LLM 读起来不容易把概括当原话。
    summary_text = state.get("summary_text", "")
    if summary_text:
        ctx += f"""

【早前的事（摘要）】
{summary_text}"""
    ctx += f"""

【你对这个玩家的记忆】
{state["memories_text"]}

【本轮相关的镇上知识】
{state["lore_text"]}"""
    tool_result = state.get("tool_result", "")
    if tool_result:
        ctx += "\n\n【工具返回】\n" + tool_result
    return ctx


def langchain_to_openai(t) -> dict:
    """接口适配：LangChain 工具对象 → OpenAI tools 参数格式。

    适配层的坑（9/7 实战 + 9/11 跑批定位）：
    ① LangChain 对"无参数工具"生成的 schema 是 type:null，而 OpenAI 协议要求
       参数 schema 必须是 type:object（无参数就空对象）。
    ② **真 schema 要从 `t.tool_call_schema` 取，不能从 `t.args` 取。**
       `t.args` 只是 properties 映射（实测 tool_update_quest 得到
       `{'clue': {...}}`——**没有 `type` 键**），所以下面那句
       `params.get("type") != "object"` 对每个工具都恒真 →
       真参数整个被换成空对象 → LLM 看不到任何参数名，只能猜（实测被猜成
       lead / reason）或干脆不调工具。
       9/11 基线里 5 个失败场景（C2/D2/D3/D4/D6）全部源于此。
    """
    schema = t.tool_call_schema.model_json_schema()
    # 只留 OpenAI 认的三键（schema 里还有 title/description 等，多余字段不必下发）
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


def decide(state: GraphState) -> dict:
    """LLM 决策节点：调工具还是直接回复（ReAct 的"思考"）。

    把三段 prompt 拼成 system 消息，上下文+玩家的话拼成 user 消息，
    附上 6 个工具说明书发给 DeepSeek；有 tool_calls → 存 tool_call，
    没有 → None（路由去 respond）。
    """
    tools_openai = [langchain_to_openai(t) for t in make_tools(state["player_id"])]
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT + "\n\n" + GOAL_PROMPT + "\n\n" + TOOL_RULES},
        {"role": "user", "content": build_context(state) + "\n\n【玩家本轮的话】\n" + state["user_message"]},
    ]
    # 埋点：decide 在 ReAct 回环里会被调多次（每次带上一轮工具结果再决策），
    # 所以耗时/token 是"累加"而不是"覆盖"——state.get(..., 0) 取上一轮的累计值。
    start = time.perf_counter()
    resp = client.chat.completions.create(model=MODEL_NAME,
                                          messages=messages, tools=tools_openai)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    used_tokens = resp.usage.total_tokens if resp.usage else 0
    tc = resp.choices[0].message.tool_calls
    if tc:
        tool_call = {"name": tc[0].function.name,
                     "args": json.loads(tc[0].function.arguments)}
    else:
        tool_call = None
    return {"tool_call": tool_call,
            "llm_ms": state.get("llm_ms", 0) + elapsed_ms,
            "llm_tokens": state.get("llm_tokens", 0) + used_tokens}


def act(state: GraphState) -> dict:
    """行动节点：执行 LLM 选中的工具（ReAct 的"行动"）。

    dict 推导建"名字→工具"通讯录，按 decide 存的名字找到工具执行，
    结果回灌 tool_result；turn+1 供 build_graph 防死循环。

    参数兜底（9/7 实战 + 9/10 跑批补全）：LLM 调检索工具时偶发参数填空、
    或把参数名填成 "query"——检索输入本来就该是玩家本轮原话，代码层自动补上、
    自动翻译。LLM 会犯的错，代码兜住，不能让一个参数失误炸掉整批评测。
    """
    tools = {t.name: t for t in make_tools(state["player_id"])}
    tool_call = state["tool_call"]
    args = tool_call["args"]
    # 参数兜底 1：LLM 对检索工具习惯填 "query"（训练先验），
    # 而我们的参数叫 user_text（代码命名不迁就 LLM）——适配层翻译。
    if "query" in args and "user_text" not in args:
        args = {"user_text": args["query"]}
    # 参数兜底 2：两个检索工具 LLM 偶发填空参数（args={}）——检索的输入
    # 本来就该是玩家本轮原话，代码层自动补上。（2026-09-10 跑批实测：C2 场景
    # search_lore 被空参数调用 → pydantic Field required → 整批崩溃）
    if tool_call["name"] in ("tool_recall_memory", "tool_search_lore") and not args.get("user_text"):
        args = {"user_text": state["user_message"]}
    result = tools[tool_call["name"]].invoke(args)
    return {"tool_result": result, "turn": state["turn"] + 1,
            "used_tools": state.get("used_tools", []) + [tool_call["name"]]}


# 工具调用文本的固定形态（清洗用）。只匹配这些形状，避免误伤正常台词。
_TOOL_TAG = (r"(?:tool_call|invoke|parameter|tool_\w+|update_quest|update_relationship"
             r"|transfer_item|get_world_state|search_lore|recall_memory)")
_TOOL_TEXT_PATTERNS = [
    # 成对标签块：<tool_call>…</tool_call>、<invoke>…</invoke>、
    # 以及模型直接拿工具名当标签的 <update_quest>…</update_quest>（9/12 探针实测）
    re.compile(rf"<({_TOOL_TAG})[\s\S]*?</\1>", re.I),
    # 配对缺失时的孤立标签
    re.compile(rf"</?{_TOOL_TAG}[^>]*>", re.I),
    # 裸 JSON：{"name": "...", "arguments": {...}}
    re.compile(r'\{\s*"name"\s*:\s*"[^"]*"\s*,\s*"arguments"\s*:[\s\S]*?\}\s*\}?', re.I),
]


def _strip_tool_text(text: str) -> str:
    """删掉混进台词的工具调用文本（respond 手里没工具时的跑偏产物）。

    respond 不传 tools，模型"还想调工具"就只剩打字一条路，于是台词里混进
    <tool_call>update_quest{...}</tool_call>（9/12 D3 实测，玩家能直接看到）。
    NO_TOOL_RULE 是主防线，这里是兜底——模型偶尔不听。
    只认工具调用的固定形态，不碰正常台词。
    """
    for p in _TOOL_TEXT_PATTERNS:
        text = p.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        print("respond 输出全是工具文本，清洗后为空")
    return text


def respond(state: GraphState) -> dict:
    """按人设生成老陈的最终回复（不带工具）。

    tool_result 用 get 安全取：LLM 没调工具时这个键从没被填过，
    state["tool_result"] 会 KeyError——GraphState 声明字段 ≠ 字段有值。
    """
    context = build_context(state)
    user_content = context + "\n\n【玩家本轮的话】\n" + state["user_message"]
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT + "\n\n" + GOAL_PROMPT + "\n\n" + NO_TOOL_RULE},
        {"role": "user", "content": user_content}
    ]

    # 流式生成（LangChain 封装）：逐块迭代 + 每块广播，同时攒全文给下游
    # 埋点：流式响应默认不返回 token 用量，stream_usage=True 让它把 usage
    # 挂在最后一个空块上（实测 DeepSeek 兼容 OpenAI 的 stream_options）。
    writer = get_stream_writer()
    parts = []
    used_tokens = 0
    llm = ChatOpenAI(
        model=MODEL_NAME,
        base_url=MODEL_BASE_URL,
        api_key=MODEL_API_KEY,
        stream_usage=True,
        timeout=MODEL_TIMEOUT,          # 同 client：流式最容易"挂住不回"，必须给超时
        max_retries=MODEL_RETRIES,
    )
    start = time.perf_counter()
    for chunk in llm.stream(messages):
        token = chunk.content or ""
        if token:
            writer({"token": token})
            parts.append(token)
        if getattr(chunk, "usage_metadata", None):
            used_tokens = chunk.usage_metadata.get("total_tokens", 0)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    return {"npc_reply": _strip_tool_text("".join(parts)),
            "llm_ms": state.get("llm_ms", 0) + elapsed_ms,
            "llm_tokens": state.get("llm_tokens", 0) + used_tokens}


def _maybe_summarize(round_no: int, user_id: str, history: str, acc: dict) -> None:
    """到轮次了就把"这段对话"压成一段摘要写库（摘要层，滚雪球）。

    怎么滚：先取出库里那条生效的旧摘要 → 连同这段新对话交给 LLM →
    让它合并重写成一份最新的（旧说法被改口的以新为准）→ 用同一个 key 覆盖旧版。
    **摘要永远只有一条生效、但内容覆盖全部历史**，这就是"滚雪球"。

    触发时机：只在第 SUMMARY_EVERY_TURNS 的整数倍轮。round_no 是 0 基
    （CLI/网页/跑批三个入口都是从 0 开始数）→ 第 5、10、15… 轮干活。

    用量直接累加进 acc（和 decide/respond/reflect 同一本账），不返回值——
    触发那轮的延迟/token 会明显高一截，这是真的，得让报告看得见。
    """
    if (round_no + 1) % SUMMARY_EVERY_TURNS != 0:
        return

    with Session(get_engine()) as session:
        old = find_active(session, user_id=user_id, key=SUMMARY_KEY)
    old_text = old.content_raw if old is not None else "（还没有备忘，这是第一次）"

    # 用 replace 不用 format：正文里的花括号会被 format 当占位符（同 REFLECT_PROMPT 的坑）
    filled_prompt = (SUMMARIZE_PROMPT
                     .replace("{old_summary}", old_text)
                     .replace("{dialogue}", history))
    start = time.perf_counter()
    resp = client.chat.completions.create(
        model=MODEL_NAME, messages=[{"role": "system", "content": filled_prompt}])
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    used_tokens = resp.usage.total_tokens if resp.usage else 0
    # 先记账再干别的：下面任何一条提前返回都不会漏掉这次的用量
    acc["llm_ms"] += elapsed_ms
    acc["llm_tokens"] += used_tokens

    # 摘要是自由文本、没有 JSON 那种天然边界，只能削掉模型爱加的前缀/围栏
    text = (resp.choices[0].message.content or "").strip().strip("`").strip()
    for prefix in ("摘要：", "摘要:", "备忘：", "备忘:", "【摘要】", "【备忘】"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    if not text:
        return

    with Session(get_engine()) as session:
        new_mem = supersede(session, user_id=user_id, key=SUMMARY_KEY,
                            content_raw=text, kind="summary",
                            importance=SUMMARY_IMPORTANCE, source_turn=round_no)
        # index_memory 必须在 with 里面：出了块 session 就关，mem.id 是过期属性，
        # 一访问就 DetachedInstanceError（9/13 实跑踩到）。
        index_memory(new_mem)      # 摘要也进向量库（它会作为一条记忆被检索到）


# reflect 占位节点（D6 实现：对话后抽取新记忆写入记忆库）
def reflect(state: GraphState) -> dict:
    """反思节点：从本轮对话抽取值得记的事实，写进长期记忆。

    流程：拼本轮对话 → REFLECT_PROMPT 让 LLM 抽事实（JSON 数组）→
    逐条 supersede 写库（同 key 旧版自动沉底）+ index_memory 建向量。
    用 supersede 不用 add_memory：玩家改口（换名字）时记忆永远是最新一版。
    """
    skip_reflect = state.get("ablation", {}).get("reflection") is False
    facts = []
    # 本轮 LLM 累计耗时/token：先垫上 decide/respond 那两份，reflect 那份在下面加。
    # 必须写在 if 外面——关反思时块里那两行不执行，而它末尾要被 log_turn/return 读到。
    acc = {"llm_ms": state.get("llm_ms", 0), "llm_tokens": state.get("llm_tokens", 0)}
    if not skip_reflect:
        dialogue = "玩家:" + state["user_message"] + "\n老陈:" + state.get("npc_reply", "")
        # 用 replace 不用 format：REFLECT_PROMPT 里 JSON 示例的花括号会被 format
        # 当成占位符（KeyError）——字面花括号与 format 天生冲突
        filled_prompt = REFLECT_PROMPT.replace("{dialogue}", dialogue)
        messages = [{"role": "system", "content": filled_prompt}]
        start = time.perf_counter()
        resp = client.chat.completions.create(model=MODEL_NAME, messages=messages)
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        used_tokens = resp.usage.total_tokens if resp.usage else 0
        # 把 reflect 这次调用续进累计（decide/respond 已经各自加过自己那份）
        acc["llm_ms"] += elapsed_ms
        acc["llm_tokens"] += used_tokens
        text = (resp.choices[0].message.content or "").strip()
        # 模型爱加前言后语（"好的，结果如下："）或代码围栏——只截 JSON 数组本体。
        # 直接 json.loads 会失败，那整轮记忆就白丢了（9/12 实测出现 2 次）。
        lo, hi = text.find("["), text.rfind("]")
        if lo != -1 and hi > lo:
            text = text[lo:hi + 1]

        try:
            facts = json.loads(text)
        except json.JSONDecodeError:
            print("reflect 抽取解析失败，跳过本轮（LLM 输出非 JSON）")
            return acc
        with Session(get_engine()) as session:
            for f in facts:
                new_mem = supersede(session, user_id=str(state["player_id"]), key=f["key"],
                                    content_raw=f["content_raw"], kind=f["kind"],
                                    source_turn=state.get("round_no", 0))
                index_memory(new_mem)

        # 摘要层：到轮次就把旧摘要 + 最近这段对话重压一遍（滚雪球）。
        # 放在这不是随便挑的位置——它必须在 `if not skip_reflect` 里：
        # 摘要是反思子系统的一部分，no_reflect 格要连它一起关，否则那一格
        # 名字叫"没有反思"、实际还在干反思的活，消融实验就假了。
        summary_input = (state.get("history", "")
                         + f"\n玩家：{state['user_message']}"
                         + f"\n老陈：{state.get('npc_reply', '')}")
        _maybe_summarize(state.get("round_no", 0), str(state["player_id"]),
                         summary_input, acc)

    # 规则引擎：玩家的行为 → 信任值自动调整（红线 2 闭环）。
    # 写死的规则表保证确定性——评测断言"说线索 trust 必 +2"可精确复现。
    delta, reason = judge_relationship_change(state["user_message"])
    if delta != 0:
        update_relationship(state["player_id"], delta, reason)

    # 运行痕迹：把这轮发生了什么记进日志（评测的"眼睛"——只记录不改业务）
    log_turn(
        player_id=state["player_id"],
        turn=state.get("round_no", 0),
        user_message=state["user_message"],
        npc_reply=state.get("npc_reply", ""),
        # 记**本轮调过的全部工具**（逗号分隔），不是最后一个——一轮内可能先记线索
        # 再给信物（D3 实测），只留最后一个会让"调过什么"失真（坑 54 的取证需要）。
        tool_name=",".join(state.get("used_tools", [])) or None,
        facts=facts,
        trust_delta=delta,
        reason=reason if delta != 0 else None,
        model=MODEL_NAME,
        latency_ms=acc["llm_ms"],
        tokens=acc["llm_tokens"],
    )

    return acc


def route_after_decide(state: GraphState) -> str:
    """decide 之后的路口交警：有工具且没超预算 → act；否则 → respond。

    turn < 3 是防死循环上限——LLM 最多查 3 次工具（prompt"回合预算"的代码落地）。
    再挡一层"同一工具不重复"：LLM 把同一件事拆成两次调用（clue 措辞不同，
    update_quest 的幂等挡不住）会让 stage 连涨两格——prompt 里写明了不许，
    但模型不总听，按项目惯例由代码兜住。
    """
    tc = state["tool_call"]
    if tc and state["turn"] < 3 and tc["name"] not in state.get("used_tools", []):
        return "act"
    else:
        return "respond"


def build_graph(use_checkpoint: bool = True):
    """组装状态图：五节点 + 条件边 + ReAct 回环。

    act → decide 的回环边是 ReAct 核心：执行完工具带着结果再决策一轮。
    use_checkpoint=False 给 SSE 流式用：SqliteSaver 不支持异步 astream，
    而流式路径的 reflect 照常写 turn_log/memories，历史恢复不依赖 checkpoint。
    """
    graph = StateGraph(GraphState)
    graph.add_node("perceive", perceive)
    graph.add_node("decide", decide)
    graph.add_node("act", act)
    graph.add_node("respond", respond)
    graph.add_node("reflect", reflect)
    graph.add_edge(START, "perceive")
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
# ① 打开一个到 checkpoints.db 文件的"连接"（conn = connection）。
#    这个文件是存档库。check_same_thread=False = 允许不同线程共用这个连接
#    （Web 服务里每个请求在独立线程跑，不加这句多请求会炸）
# ② 把"连接"包一层，变成 LangGraph 认识的"存档器"——
#    存档器知道怎么把 state 写进这个库、怎么读出来
# ③ 编译图时把存档器挂上——从这一刻起，图每跑一轮，
#    state 自动被 saver 存进 checkpoints.db
