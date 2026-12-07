import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.agent.action_reply import checked_receipt
from app.agent.graph import build_graph, new_turn_state
from app.agent.harness import (BUSY, CANCELLED, OK, QUEUE_TIMEOUT, QueueFull,
                               QueueTimeout, RunRegistry, TurnGate, new_run)
from app.memory.index_worker import drain_index_jobs, repair_index
from app.memory.models import Memory, MemoryEvent, MemoryIndex, ReflectionRetry
from app.memory.reflection_retry import drain_reflection_retries
from app.memory.summary import summary_text
from app.memory.store import find_active
from app.world.actions import ActionConflict
from app.voice import router as voice_router
from app.world.commission import PENDANT, is_voice_withdrawal, mark_voice_withdrawal, voice_accepts_commission
from app.world.forge import CONFIRM_ACTION, ForgePreset, confirm_work, forge_view
from app.world.investigation import (
    apprentice_introduced, clue_view, clues_for, courier_action, is_letter_promise, quest_for,
)
from app.world.models import ActionReceipt, ChatTurn, InventoryItem, Quest, Relationship, TurnLog, get_engine
from app.world.sessions import (
    CHAT_REQUEST, conversation_key, find_save_id, get_turn_context, open_followup,
    open_save, prepare_turn, save_reply,
)


active_turns: set[asyncio.Task] = set()
voice_acceptances: dict[tuple[int, str], asyncio.Event] = {}
logger = logging.getLogger(__name__)

async def _work_memory_index():
    try:
        await asyncio.to_thread(repair_index)
    except SQLAlchemyError:
        logger.exception("检查漏排索引任务失败")
    while True:
        try:
            count = await asyncio.to_thread(drain_index_jobs, 1)
            count += await asyncio.to_thread(drain_reflection_retries)
        except SQLAlchemyError:
            logger.exception("记忆任务数据库操作失败")
            count = 0
        if not count:
            await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(_app):
    task = None
    if os.getenv("MNEMOSYNE_INDEX_WORKER") == "embedded":
        task = asyncio.create_task(_work_memory_index())
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


app = FastAPI(title="老陈铁匠铺", lifespan=lifespan)
app.include_router(voice_router)
app.mount("/img", StaticFiles(directory="static/img"), name="img")
app.mount("/static", StaticFiles(directory="static"), name="static")
graph = build_graph(use_checkpoint=False)
graph_stream = graph

# 同存档串行、全局并发封顶。
gate = TurnGate.from_env()
runs = RunRegistry.from_env()
# 部署时可关闭运行查询接口。
HARNESS_API = os.getenv("MNEMOSYNE_HARNESS_API", "1") != "0"

BUSY_MESSAGE = "前面还有一轮没说完，等它结束再来。"
TIMEOUT_MESSAGE = "排队太久了，歇一会儿再来。"


class SessionRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)


class VoiceWithdrawalRequest(SessionRequest):
    target_request_id: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=2000)


class CourierRequest(SessionRequest):
    operation: Literal["deliver", "bring_back"]
    request_id: str = Field(default_factory=lambda: uuid4().hex, min_length=1, max_length=64)


class ForgeConfirmRequest(SessionRequest):
    quote_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(default_factory=lambda: uuid4().hex, min_length=1, max_length=64)


class ForgeDemoRequest(SessionRequest):
    preset: ForgePreset


class ChatRequest(SessionRequest):
    message: str
    request_id: str = Field(default_factory=lambda: uuid4().hex, min_length=1, max_length=64)
    voice: bool = False


@app.post("/chat")
async def chat(req: ChatRequest):
    run = new_run(req.session_id, "chat")
    try:
        save_id = await run_in_threadpool(open_save, req.session_id)
        run.player_id = save_id
        key = conversation_key(req.session_id)
        async with gate.slot(str(save_id)) as slot:
            run.queue_ms = slot.waited_ms
            try:
                reply = await run_in_threadpool(prepare_turn, save_id, req.request_id, req.message)
                if reply is None:
                    round_no, history = await run_in_threadpool(get_turn_context, save_id, key)
                    result = await run_in_threadpool(
                        graph.invoke,
                        new_turn_state(save_id, req.message, round_no, history,
                                       request_id=req.request_id, conversation_key=key),
                        config={"callbacks": [run.recorder]},
                    )
                    reply = result.get("npc_reply", "")
                    run.memory_status = result.get("memory_status")
                    await run_in_threadpool(save_reply, save_id, round_no, run.run_id,
                                            req.message, reply, req.request_id, key)
            except ActionConflict as exc:
                run.fail(exc)
                raise HTTPException(409, detail={"code": "request_conflict", "message": str(exc)}) from exc
            except Exception as exc:
                run.fail(exc)
                logger.exception("交谈失败（run=%s, player=%s）", run.run_id, run.player_id)
                raise HTTPException(502, detail={
                    "code": run.status, "run_id": run.run_id,
                    "message": "本轮没有说完，换一句再试。",
                }) from exc

            run.mark_reply(reply)
            run.finish(OK)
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


@app.post("/session/followup")
def session_followup(req: SessionRequest):
    token = open_followup(req.session_id)
    if token is None:
        raise HTTPException(404, detail={"code": "save_not_found"})
    return {"session_id": token}


@app.get("/session/forge")
def session_forge(session_id: str = Query(min_length=1, max_length=128)):
    with Session(get_engine()) as session:
        return forge_view(session, find_save_id(session, session_id))


@app.post("/session/forge-demo")
def session_forge_demo(req: ForgeDemoRequest):
    open_save(req.session_id, forge_preset=req.preset)
    return {"session_id": req.session_id}


@app.post("/session/forge-confirm")
def session_forge_confirm(req: ForgeConfirmRequest):
    with Session(get_engine()) as session:
        save_id = find_save_id(session, req.session_id)
    if save_id is None:
        raise HTTPException(404, detail={"code": "save_not_found"})
    try:
        action_id = f"{req.request_id}:forge"
        result = confirm_work(save_id, action_id, req.quote_id)
        result = checked_receipt(save_id, action_id, CONFIRM_ACTION, result)
        result.pop("receipt_verified", None)
        return result
    except ActionConflict as exc:
        raise HTTPException(409, detail={"code": "request_conflict", "message": str(exc)}) from exc


@app.get("/history")
def history(session_id: str = Query(min_length=1, max_length=128)):
    with Session(get_engine()) as session:
        save_id = find_save_id(session, session_id)
        if save_id is None:
            return []
        turns = session.scalars(
            select(ChatTurn).where(ChatTurn.save_id == save_id, ChatTurn.conversation_key == conversation_key(session_id))
            .order_by(ChatTurn.round_no)
        )
        return [
            {"who": speaker, "text": text}
            for turn in turns
            for speaker, text in (("user", turn.user_message), ("npc", turn.npc_reply))
        ]


@app.get("/session/state")
def session_state(session_id: str = Query(min_length=1, max_length=128)):
    with Session(get_engine()) as session:
        save_id = find_save_id(session, session_id)
        if save_id is None:
            return {"started": False, "turns": 0, "trust": 0, "memories": [], "items": [], "quests": []}
        trust = session.scalar(select(Relationship.trust).where(Relationship.player_id == save_id))
        memories = session.scalars(select(Memory).where(
            Memory.user_id == str(save_id), Memory.is_active.is_(True), Memory.kind != "summary",
        ).order_by(Memory.id.desc())).all()
        items = session.scalars(select(InventoryItem).where(
            InventoryItem.save_id == save_id, InventoryItem.holder == f"player:{save_id}",
            InventoryItem.quantity > 0,
        )).all()
        quests = session.scalars(select(Quest).where(Quest.save_id == save_id).order_by(Quest.quest_key)).all()
        return {
            "started": True,
            "turns": session.scalar(select(func.count()).select_from(ChatTurn).where(
                ChatTurn.save_id == save_id, ChatTurn.conversation_key == conversation_key(session_id),
            )),
            "trust": trust if trust is not None else 0,
            "memories": [{"key": m.key, "kind": m.kind, "text": m.content_raw} for m in memories],
            "items": [{"name": i.item_name, "quantity": i.quantity} for i in items],
            "quests": [{"key": q.quest_key, "title": q.title, "stage": q.stage} for q in quests],
        }


@app.get("/session/memory")
def session_memory(session_id: str = Query(min_length=1, max_length=128),
                   limit: int = Query(30, ge=1, le=100)):
    with Session(get_engine()) as session:
        save_id = find_save_id(session, session_id)
        if save_id is None:
            return {"memories": [], "events": []}
        rows = session.execute(
            select(Memory, MemoryEvent, MemoryIndex.state, MemoryIndex.attempts)
            .outerjoin(MemoryEvent, and_(MemoryEvent.id == Memory.source_event_id, MemoryEvent.save_id == save_id))
            .outerjoin(MemoryIndex, MemoryIndex.memory_id == Memory.id)
            .where(Memory.user_id == str(save_id))
            .order_by(Memory.id.desc()).limit(limit)
        ).all()
        events = session.scalars(select(MemoryEvent).where(
            MemoryEvent.save_id == save_id,
            MemoryEvent.kind.in_(("visit", "delivery", "letter_sent", "letter_received")),
        ).order_by(MemoryEvent.id.desc()).limit(limit)).all()
        retries = session.scalars(select(ReflectionRetry).join(
            MemoryEvent, MemoryEvent.id == ReflectionRetry.source_event_id,
        ).where(MemoryEvent.save_id == save_id).order_by(ReflectionRetry.source_event_id.desc()).limit(limit)).all()
        return {
            "memories": [
                {"id": memory.id, "key": memory.key, "kind": memory.kind,
                 "text": (summary_text(session, save_id, memory) if memory.kind == "summary" and memory.is_active
                          else memory.content_raw),
                 **({"covered_through_round": memory.source_turn + 1} if memory.summary_sources is not None else {}),
                 "version": memory.version, "active": memory.is_active, "superseded_by": memory.superseded_by,
                 "source": {"event_id": source.id, "round_no": source.round_no,
                            "message": source.text, "quote": memory.source_quote} if source else None,
                 "index_state": status or "unindexed", "index_attempts": attempts or 0}
                for memory, source, status, attempts in rows
            ],
            "events": [{"id": item.id, "kind": item.kind, "text": item.text, "round_no": item.round_no}
                       for item in events],
            "reflection_retries": [{"event_id": job.source_event_id, "state": job.state, "attempts": job.attempts,
                                    "last_error": job.last_error} for job in retries],
        }


@app.post("/session/afu-letter")
def session_courier(req: CourierRequest):
    with Session(get_engine()) as session:
        save_id = find_save_id(session, req.session_id)
    if save_id is None:
        raise HTTPException(404, detail={"code": "save_not_found"})
    try:
        return courier_action(save_id, f"{req.request_id}:courier", req.operation)
    except ActionConflict as exc:
        raise HTTPException(409, detail={"code": "request_conflict", "message": str(exc)}) from exc


@app.get("/session/investigation")
def session_investigation(session_id: str = Query(min_length=1, max_length=128)):
    with Session(get_engine()) as session:
        save_id = find_save_id(session, session_id)
        if save_id is None:
            return {"stage": 0, "letter_status": "not_sent", "commission_status": "unoffered",
                    "introduced": False, "can_deliver": False, "has_pendant": False, "clues": []}
        quest = quest_for(session, save_id)
        promise = find_active(session, user_id=str(save_id), key="promise")
        holder = session.scalar(select(InventoryItem.holder).where(
            InventoryItem.save_id == save_id, InventoryItem.item_key == PENDANT, InventoryItem.quantity > 0,
        ))
        return {
            "stage": quest.stage if quest else 0,
            "letter_status": quest.letter_status if quest else "not_sent",
            "commission_status": quest.commission_status if quest else "unoffered",
            "introduced": apprentice_introduced(session, save_id),
            "can_deliver": bool(quest and quest.letter_status == "not_sent" and is_letter_promise(promise)),
            "has_pendant": holder == f"player:{save_id}",
            "clues": [clue_view(clue) for clue in clues_for(session, save_id, include_retracted=True)],
        }


@app.get("/session/decisions")
def session_decisions(session_id: str = Query(min_length=1, max_length=128),
                      request_id: str | None = Query(None, min_length=1, max_length=64)):
    with Session(get_engine()) as session:
        save_id = find_save_id(session, session_id)
        if save_id is None:
            return []
        query = select(TurnLog).where(TurnLog.player_id == save_id, TurnLog.request_id.is_not(None))
        if request_id is not None:
            query = query.where(TurnLog.request_id == request_id)
        rows = session.scalars(query.order_by(TurnLog.id.desc()).limit(20))
        return [{"request_id": row.request_id, "round_no": row.turn, "message": row.user_message, **row.decision}
                for row in rows if row.decision is not None]


@app.get("/session/actions")
def session_actions(session_id: str = Query(min_length=1, max_length=128)):
    with Session(get_engine()) as session:
        save_id = find_save_id(session, session_id)
        if save_id is None:
            return []
        actions = session.scalars(
            select(ActionReceipt).where(
                ActionReceipt.save_id == save_id, ActionReceipt.name != CHAT_REQUEST,
            )
            .order_by(ActionReceipt.created_at.desc(), ActionReceipt.action_id).limit(20)
        )
        return [{"name": action.name, "result": action.result, "at": action.created_at} for action in actions]


@app.get("/harness/runs")
def harness_runs(limit: int = 20):
    """最近若干轮的运行记录，按时间倒序；只含耗时和状态，不含对话原文。"""
    if not HARNESS_API:
        raise HTTPException(404, detail={"code": "disabled"})
    return [_public_run(record) for record in runs.recent(limit)]


def _public_run(record: dict) -> dict:
    # 会话 ID 可用于读取对话，不对外返回。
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


async def _produce_turn(req: ChatRequest, save_id: int, queue: asyncio.Queue, run) -> bool:
    """跑一轮并推事件。成功返回 True；失败时自己推 error 事件并返回 False。"""
    reply = None
    acceptance = None
    try:
        saved_reply = await run_in_threadpool(prepare_turn, save_id, req.request_id, req.message)
        if saved_reply is not None:
            run.mark_reply(saved_reply)
            await queue.put(_sse("reply_done", {"reply": saved_reply, "replayed": True}))
            await queue.put("data: [DONE]\n\n")
            return True

        key = conversation_key(req.session_id)
        round_no, history = await run_in_threadpool(get_turn_context, save_id, key)
        if req.voice and await run_in_threadpool(voice_accepts_commission, save_id, req.message, history):
            acceptance = (save_id, req.request_id)
            withdrawal = asyncio.Event()
            voice_acceptances[acceptance] = withdrawal
            await queue.put(_sse("action_pending", {"message": "铜牌这事还没办。要改口就说。", "phase": "pending"}))
            try:
                await asyncio.wait_for(withdrawal.wait(), timeout=5)
            except TimeoutError:
                pass

        parts = []
        async for event in graph_stream.astream(
            new_turn_state(save_id, req.message, round_no, history,
                           request_id=req.request_id, conversation_key=key, voice_input=req.voice),
            stream_mode="custom",
            config={"callbacks": [run.recorder]},
        ):
            if not isinstance(event, dict):
                continue
            if "memory_status" in event:
                run.memory_status = event["memory_status"]
            if event.get("token"):
                run.mark_first_token()
                parts.append(event["token"])
                await queue.put(_sse("token", {"text": event["token"]}))
            if "reply_done" in event and reply is None:
                reply = event["reply_done"]
                await run_in_threadpool(save_reply, save_id, round_no, run.run_id,
                                        req.message, reply, req.request_id, key)
                run.mark_reply(reply)
                await queue.put(_sse("reply_done", {"reply": reply}))
        if reply is None:
            reply = "".join(parts)
            await run_in_threadpool(save_reply, save_id, round_no, run.run_id,
                                    req.message, reply, req.request_id, key)
            run.mark_reply(reply, timed=False)
            await queue.put(_sse("reply_done", {"reply": reply}))
        await queue.put("data: [DONE]\n\n")
        return True
    except ActionConflict as exc:
        run.fail(exc)
        await queue.put(_sse("error", {"phase": "conflict", "message": str(exc), "run_id": run.run_id}))
        return False
    except Exception as exc:
        run.fail(exc)
        logger.exception("流式交谈失败（run=%s, player=%s）", run.run_id, save_id)
        await queue.put(_sse("error", {
            "phase": "saving" if run.reply_delivered else "reply",
            "message": "本轮交谈未能完成，请重新连接后核对记录。",
            "run_id": run.run_id,
        }))
        return False
    finally:
        if acceptance is not None:
            voice_acceptances.pop(acceptance, None)


async def _run_stream_turn(req: ChatRequest, save_id: int, queue: asyncio.Queue, run=None) -> None:
    run = run or new_run(req.session_id, "stream", player_id=save_id)
    try:
        ahead = gate.pending(str(save_id))
        if ahead:
            await queue.put(_sse("waiting", {"ahead": ahead}))
        # 同一会话按顺序执行，下一轮不会在上一轮记忆写完前开始检索。
        async with gate.slot(str(save_id)) as slot:
            run.queue_ms = slot.waited_ms
            if await _produce_turn(req, save_id, queue, run):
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


def _find_voice_save(session_id: str) -> int | None:
    with Session(get_engine()) as session:
        return find_save_id(session, session_id)


@app.post("/voice/withdraw")
async def voice_withdraw(req: VoiceWithdrawalRequest):
    if not is_voice_withdrawal(req.message):
        return {"ok": False, "code": "not_a_withdrawal"}
    save_id = await run_in_threadpool(_find_voice_save, req.session_id)
    pending = voice_acceptances.get((save_id, req.target_request_id))
    if pending is None:
        return {"ok": False, "code": "no_active_acceptance"}
    result = await run_in_threadpool(mark_voice_withdrawal, save_id, req.target_request_id)
    pending.set()
    return result


@app.post("/chat/stream")
async def chat_stream(req: ChatRequest):
    save_id = await run_in_threadpool(open_save, req.session_id)
    queue = asyncio.Queue()
    run = new_run(req.session_id, "stream", player_id=save_id)
    # 页面刷新只断开事件读取，已经开始的记忆保存会继续完成。
    task = asyncio.create_task(_run_stream_turn(req, save_id, queue, run))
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
