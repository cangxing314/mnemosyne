import asyncio
import json
import logging
import os
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.agent.graph import build_graph
from app.agent.harness import (BUSY, CANCELLED, OK, QUEUE_TIMEOUT, QueueFull,
                               QueueTimeout, RunRegistry, TurnGate, new_run)
from app.memory.models import Memory
from app.memory.controls import (MemoryControlError, deactivate_memory, edit_memory,
                                 list_memories, reindex_memory)
from app.analytics import session_metrics
from app.world.models import InventoryItem, Relationship, TurnLog, get_engine
from app.world.state import create_player


# 会话映射仍保存在进程内，服务重启后会创建新的玩家。
sessions: dict[str, dict] = {}
active_turns: set[asyncio.Task] = set()
logger = logging.getLogger(__name__)

app = FastAPI(title="老陈铁匠铺")
app.mount("/img", StaticFiles(directory="static/img"), name="img")
app.mount("/static", StaticFiles(directory="static"), name="static")
graph = build_graph()
graph_stream = build_graph(use_checkpoint=False)

# 同会话串行、全局并发封顶；排队超限或等太久直接拒，不重跑整轮
gate = TurnGate.from_env()
runs = RunRegistry.from_env()
# 运行记录接口带 session/player 标识，默认开，部署时可关掉
HARNESS_API = os.getenv("MNEMOSYNE_HARNESS_API", "1") != "0"

BUSY_MESSAGE = "前面还有一轮没说完，等它结束再来。"
TIMEOUT_MESSAGE = "排队太久了，歇一会儿再来。"


class ChatRequest(BaseModel):
    message: str
    session_id: str = "default"


class MemoryEditRequest(BaseModel):
    session_id: str
    text: str


class SessionRequest(BaseModel):
    session_id: str


def _history_context(s: dict) -> str:
    return "\n".join(s["history"][s.get("context_from", 0):][-8:])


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
    current = sessions.get(req.session_id)
    run = new_run(req.session_id, "chat", player_id=current["player_id"] if current else None)
    try:
        async with gate.slot(req.session_id) as slot:
            run.queue_ms = slot.waited_ms
            s = _get_session(req.session_id)
            run.player_id = s["player_id"]
            try:
                result = await run_in_threadpool(graph.invoke, {
                    "player_id": s["player_id"], "user_message": req.message,
                    "turn": 0, "round_no": len(s["history"]) // 2,
                    "ablation": {}, "used_tools": [],
                    "history": _history_context(s),
                }, config={"configurable": {"thread_id": req.session_id},
                           "callbacks": [run.recorder]})
            except Exception as exc:
                run.fail(exc)
                logger.exception("交谈失败（run=%s, player=%s）", run.run_id, s["player_id"])
                raise HTTPException(502, detail={
                    "code": run.status, "run_id": run.run_id,
                    "message": "本轮没有说完，换一句再试。",
                }) from exc

            reply = result.get("npc_reply", "")
            run.mark_reply(reply)
            run.finish(OK)
            s["history"].extend([f"玩家：{req.message}", f"老陈：{reply}"])
            return {"reply": reply, "run_id": run.run_id}
    except QueueFull:
        run.finish(BUSY)
        raise HTTPException(429, detail={
            "code": BUSY, "run_id": run.run_id, "message": BUSY_MESSAGE,
        })
    except QueueTimeout:
        run.finish(QUEUE_TIMEOUT)
        raise HTTPException(503, detail={
            "code": QUEUE_TIMEOUT, "run_id": run.run_id, "message": TIMEOUT_MESSAGE,
        })
    except asyncio.CancelledError:
        run.finish(CANCELLED)
        raise
    finally:
        runs.add(run)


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


@app.get("/session/memories")
def session_memories(session_id: str):
    s = sessions.get(session_id)
    return [] if s is None else list_memories(get_engine(), str(s["player_id"]))


async def _change_memory(session_id: str, memory_id: int, text: str | None, *, reindex: bool = False):
    s = sessions.get(session_id)
    if s is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "这段交谈不存在。"})
    try:
        async with gate.slot(session_id):
            if reindex:
                result = await run_in_threadpool(
                    reindex_memory, get_engine(), str(s["player_id"]), memory_id)
            elif text is None:
                result = await run_in_threadpool(
                    deactivate_memory, get_engine(), str(s["player_id"]), memory_id)
            else:
                result = await run_in_threadpool(
                    edit_memory, get_engine(), str(s["player_id"]), memory_id, text)
            # 展示历史保留，但旧原话不再进入下一轮短期上下文或摘要。
            if not reindex:
                s["context_from"] = len(s["history"])
            return result
    except MemoryControlError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc
    except QueueFull as exc:
        raise HTTPException(429, detail={"code": "busy", "message": BUSY_MESSAGE}) from exc
    except QueueTimeout as exc:
        raise HTTPException(503, detail={"code": "queue_timeout", "message": TIMEOUT_MESSAGE}) from exc


@app.patch("/session/memories/{memory_id}")
async def change_memory(memory_id: int, req: MemoryEditRequest):
    return await _change_memory(req.session_id, memory_id, req.text)


@app.delete("/session/memories/{memory_id}")
async def disable_memory(memory_id: int, session_id: str):
    return await _change_memory(session_id, memory_id, None)


@app.post("/session/memories/{memory_id}/reindex")
async def retry_memory_index(memory_id: int, req: SessionRequest):
    return await _change_memory(req.session_id, memory_id, None, reindex=True)


@app.get("/session/metrics")
def metrics(session_id: str):
    s = sessions.get(session_id)
    if s is None:
        return {"started": False}
    return {"started": True, **session_metrics(get_engine(), s["player_id"], runs.recent(200))}


@app.get("/harness/runs")
def harness_runs(limit: int = 20):
    """最近若干轮的运行记录，按时间倒序；只含耗时和状态，不含对话原文。"""
    if not HARNESS_API:
        raise HTTPException(404, detail={"code": "disabled"})
    return [_public_run(record) for record in runs.recent(limit)]


def _public_run(record: dict) -> dict:
    # session_id 是当前本地演示的会话凭证，不能由全局运行列表公开。
    payload = {key: value for key, value in record.items() if key not in ("session_id", "player_id")}
    if payload.get("error"):
        payload["error"] = payload["error"].split(":", 1)[0]
    return payload


@app.get("/harness/runs/{run_id}")
def harness_run(run_id: str):
    if not HARNESS_API:
        raise HTTPException(404, detail={"code": "disabled"})
    record = runs.get(run_id)
    if record is None:
        raise HTTPException(404, detail={"code": "not_found", "run_id": run_id})
    return _public_run(record)


def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


async def _produce_turn(req: ChatRequest, s: dict, queue: asyncio.Queue, run) -> bool:
    """跑一轮并推事件。成功返回 True；失败时自己推 error 事件并返回 False。"""
    reply = None
    try:
        parts = []
        async for event in graph_stream.astream(
            {"player_id": s["player_id"], "user_message": req.message, "ablation": {},
             "turn": 0, "round_no": len(s["history"]) // 2, "used_tools": [],
             "history": _history_context(s)},
            stream_mode="custom",
            config={"callbacks": [run.recorder]},
        ):
            if not isinstance(event, dict):
                continue
            if event.get("token"):
                run.mark_first_token()
                parts.append(event["token"])
                await queue.put(_sse("token", {"text": event["token"]}))
            if "reply_done" in event:
                reply = event["reply_done"]
                run.mark_reply(reply)
                s["history"].extend([f"玩家：{req.message}", f"老陈：{reply}"])
                await queue.put(_sse("reply_done", {"reply": reply}))
        if reply is None:
            reply = "".join(parts)
            run.mark_reply(reply, timed=False)
            s["history"].extend([f"玩家：{req.message}", f"老陈：{reply}"])
            await queue.put(_sse("reply_done", {"reply": reply}))
        await queue.put("data: [DONE]\n\n")
        return True
    except Exception as exc:
        run.fail(exc)
        logger.exception("流式交谈失败（run=%s, player=%s）", run.run_id, s["player_id"])
        await queue.put(_sse("error", {
            "phase": "saving" if run.reply_delivered else "reply",
            "message": "本轮交谈未能完成，请重新连接后核对记录。",
            "run_id": run.run_id,
        }))
        return False


async def _run_stream_turn(req: ChatRequest, s: dict, queue: asyncio.Queue, run=None) -> None:
    run = run or new_run(req.session_id, "stream", player_id=s.get("player_id"))
    try:
        ahead = gate.pending(req.session_id)
        if ahead:
            await queue.put(_sse("waiting", {"ahead": ahead}))
        # 同一会话按顺序执行，下一轮不会在上一轮记忆写完前开始检索。
        async with gate.slot(req.session_id) as slot:
            run.queue_ms = slot.waited_ms
            if await _produce_turn(req, s, queue, run):
                run.finish(OK)
    except QueueFull:
        run.finish(BUSY)
        await queue.put(_sse("error", {
            "phase": "busy", "message": BUSY_MESSAGE, "run_id": run.run_id,
        }))
    except QueueTimeout:
        run.finish(QUEUE_TIMEOUT)
        await queue.put(_sse("error", {
            "phase": "queue", "message": TIMEOUT_MESSAGE, "run_id": run.run_id,
        }))
    except asyncio.CancelledError:
        # 进程被停（或任务被取消）时，这一轮也会留一条记录
        run.finish(CANCELLED)
        raise
    except Exception as exc:
        # _produce_turn 自己已经处理过业务异常，这里兜住闸门之外的意外
        run.fail(exc)
        logger.exception("流式轮次异常（run=%s）", run.run_id)
        await queue.put(_sse("error", {
            "phase": "reply", "message": "本轮交谈未能完成。", "run_id": run.run_id,
        }))
    finally:
        runs.add(run)
        await queue.put(None)


@app.post("/chat/stream")
async def chat_stream(req: ChatRequest):
    s = _get_session(req.session_id)
    queue = asyncio.Queue()
    run = new_run(req.session_id, "stream", player_id=s["player_id"])
    # 页面刷新只断开事件读取，已经开始的记忆保存会继续完成。
    task = asyncio.create_task(_run_stream_turn(req, s, queue, run))
    active_turns.add(task)
    task.add_done_callback(active_turns.discard)

    async def generator():
        while True:
            event = await queue.get()
            if event is None:
                break
            yield event

    return StreamingResponse(generator(), media_type="text/event-stream",
                             headers={"X-Run-Id": run.run_id, "Cache-Control": "no-store"})


@app.get("/")
def index():
    return FileResponse("static/index.html")
