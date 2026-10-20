import asyncio
import json
import logging
from collections import defaultdict
from uuid import uuid4

from fastapi import FastAPI
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.agent.graph import build_graph
from app.memory.models import Memory
from app.world.models import InventoryItem, Relationship, TurnLog, get_engine
from app.world.state import create_player


# 会话映射仍保存在进程内，服务重启后会创建新的玩家。
sessions: dict[str, dict] = {}
session_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
active_turns: set[asyncio.Task] = set()
logger = logging.getLogger(__name__)

app = FastAPI(title="老陈铁匠铺")
app.mount("/img", StaticFiles(directory="static/img"), name="img")
app.mount("/static", StaticFiles(directory="static"), name="static")
graph = build_graph()
graph_stream = build_graph(use_checkpoint=False)


class ChatRequest(BaseModel):
    message: str
    session_id: str = "default"


def _new_visitor_name() -> str:
    """名字不重复，避免服务重启后把新会话认成旧玩家。"""
    return f"访客-{uuid4().hex[:8]}"


def _get_session(session_id: str) -> dict:
    s = sessions.get(session_id)
    if s is None:
        s = sessions[session_id] = {"history": [], "player_id": create_player(_new_visitor_name())}
    return s


@app.post("/chat")
async def chat(req: ChatRequest):
    async with session_locks[req.session_id]:
        s = _get_session(req.session_id)
        result = await run_in_threadpool(graph.invoke, {
            "player_id": s["player_id"], "user_message": req.message,
            "turn": 0, "round_no": len(s["history"]) // 2,
            "ablation": {}, "used_tools": [],
            "history": "\n".join(s["history"][-8:]),
        }, config={"configurable": {"thread_id": req.session_id}})
        reply = result.get("npc_reply", "")
        s["history"].extend([f"玩家：{req.message}", f"老陈：{reply}"])
        return {"reply": reply}


@app.get("/history")
def history(session_id: str = "default"):
    s = sessions.get(session_id)
    if s is None:
        return []
    # 回复完成就加入会话历史；反思尚未结束时刷新，也能恢复刚才的交谈。
    return [{"who": "user" if i % 2 == 0 else "npc", "text": text.split("：", 1)[1]}
            for i, text in enumerate(s["history"])]


@app.get("/session/state")
def session_state(session_id: str):
    s = sessions.get(session_id)
    if s is None:
        return {"started": False, "turns": 0, "trust": 0, "memories": [], "items": []}
    player_id = s["player_id"]
    with Session(get_engine()) as session:
        trust = session.scalar(select(Relationship.trust).where(Relationship.player_id == player_id))
        memories = session.scalars(select(Memory).where(
            Memory.user_id == str(player_id), Memory.is_active.is_(True),
            Memory.kind != "summary",
        ).order_by(Memory.id.desc())).all()
        items = session.scalars(select(InventoryItem).where(
            InventoryItem.holder == f"player:{player_id}", InventoryItem.quantity > 0,
        )).all()
        return {
            "started": True,
            "turns": session.query(TurnLog).filter(TurnLog.player_id == player_id).count(),
            "trust": trust if trust is not None else 0,
            "memories": [{"key": m.key, "kind": m.kind, "text": m.content_raw} for m in memories],
            "items": [{"name": i.item_name, "quantity": i.quantity} for i in items],
        }


def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


async def _produce_turn(req: ChatRequest, s: dict, queue: asyncio.Queue) -> None:
    reply = None
    try:
        parts = []
        async for event in graph_stream.astream(
            {"player_id": s["player_id"], "user_message": req.message, "ablation": {},
             "turn": 0, "round_no": len(s["history"]) // 2, "used_tools": [],
             "history": "\n".join(s["history"][-8:])},
            stream_mode="custom",
        ):
            if not isinstance(event, dict):
                continue
            if event.get("token"):
                parts.append(event["token"])
                await queue.put(_sse("token", {"text": event["token"]}))
            if "reply_done" in event:
                reply = event["reply_done"]
                s["history"].extend([f"玩家：{req.message}", f"老陈：{reply}"])
                await queue.put(_sse("reply_done", {"reply": reply}))
        if reply is None:
            reply = "".join(parts)
            s["history"].extend([f"玩家：{req.message}", f"老陈：{reply}"])
            await queue.put(_sse("reply_done", {"reply": reply}))
        await queue.put("data: [DONE]\n\n")
    except Exception:
        logger.exception("流式交谈失败（player=%s）", s["player_id"])
        await queue.put(_sse("error", {
            "phase": "saving" if reply is not None else "reply",
            "message": "本轮交谈未能完成，请重新连接后核对记录。",
        }))


async def _run_stream_turn(req: ChatRequest, s: dict, queue: asyncio.Queue) -> None:
    try:
        lock = session_locks[req.session_id]
        if lock.locked():
            await queue.put(_sse("waiting", {}))
        # 同一会话按顺序执行，下一轮不会在上一轮记忆写完前开始检索。
        async with lock:
            await _produce_turn(req, s, queue)
    finally:
        await queue.put(None)


@app.post("/chat/stream")
async def chat_stream(req: ChatRequest):
    s = _get_session(req.session_id)
    queue = asyncio.Queue()
    # 页面刷新只断开事件读取，已经开始的记忆保存会继续完成。
    task = asyncio.create_task(_run_stream_turn(req, s, queue))
    active_turns.add(task)
    task.add_done_callback(active_turns.discard)

    async def generator():
        while True:
            event = await queue.get()
            if event is None:
                break
            yield event

    return StreamingResponse(generator(), media_type="text/event-stream")


@app.get("/")
def index():
    return FileResponse("static/index.html")
