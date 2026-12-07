"""运行 harness：给每一轮请求一个 run_id，记录流经的节点与工具、各段耗时、
失败发生在哪一步，并控制排队规模与等待时间。

只做观测和准入控制，不碰 state、不改业务结果，也不重试整轮——重试仍由模型
客户端在节点内部完成，避免 act / reflect 的写操作被重放（信任值、任务会重复加）。

节点耗时取自 LangGraph 的 callbacks（metadata.langgraph_node），工具耗时取自
on_tool_*，都无需节点自己写埋点。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain_core.callbacks import BaseCallbackHandler

logger = logging.getLogger(__name__)

# 一轮的结局。reply_failed / save_failed 的分界是"台词有没有交到玩家手里"：
# 前者玩家什么也没收到，后者收到了回复但记忆没写进去。
RUNNING = "running"
OK = "ok"
REPLY_FAILED = "reply_failed"
SAVE_FAILED = "save_failed"
BUSY = "busy"
QUEUE_TIMEOUT = "queue_timeout"
CANCELLED = "cancelled"


class QueueFull(Exception):
    """同一会话在飞（排队 + 执行）的轮次已达上限。"""


class QueueTimeout(Exception):
    """等会话内的上一轮、或等全局并发名额超时。"""


@dataclass
class Span:
    """一次节点或工具调用的起止。"""

    name: str
    started: float
    ended: float | None = None
    error: str | None = None

    def close(self, error: str | None = None) -> None:
        self.ended = time.perf_counter()
        if error:
            self.error = error

    @property
    def ms(self) -> int | None:
        if self.ended is None:
            return None
        return int((self.ended - self.started) * 1000)


@dataclass
class RunRecord:
    """一轮请求的运行记录。只存长度和类型，不存对话原文。"""

    session_id: str
    mode: str = "chat"                     # chat / stream
    run_id: str = field(default_factory=lambda: uuid4().hex[:12])
    player_id: int | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    status: str = RUNNING
    queue_ms: int | None = None
    memory_status: str | None = None
    error: str | None = None
    reply: str = ""
    first_token_ms: int | None = None
    reply_ms: int | None = None
    save_ms: int | None = None
    nodes: list[Span] = field(default_factory=list)
    tools: list[Span] = field(default_factory=list)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _recorder: "RunRecorder" = field(init=False, repr=False)
    _clock: float = field(default_factory=time.perf_counter, repr=False)
    _reply_clock: float | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._recorder = RunRecorder(self)

    @property
    def recorder(self) -> "RunRecorder":
        return self._recorder

    def mark_reply(self, reply: str, *, timed: bool = True) -> None:
        with self._lock:
            self.reply = reply or ""
            # 非流式返回时保存也已结束，无法拆分耗时。
            if self.mode == "stream" and timed and self._reply_clock is None:
                self._reply_clock = time.perf_counter()
                self.reply_ms = int((self._reply_clock - self._clock) * 1000)

    def mark_first_token(self) -> None:
        with self._lock:
            if self.mode == "stream" and self.first_token_ms is None:
                self.first_token_ms = int((time.perf_counter() - self._clock) * 1000)

    @property
    def reply_delivered(self) -> bool:
        """台词是否已经产出：显式标记过，或 respond 节点已经跑完。"""
        with self._lock:
            if self.reply or self._reply_clock is not None:
                return True
        return any(s.name == "respond" and s.ended is not None and not s.error for s in self.nodes)

    def finish(self, status: str, error: BaseException | None = None) -> None:
        with self._lock:
            self.status = status
            self.finished_at = time.time()
            if self._reply_clock is not None:
                self.save_ms = int((time.perf_counter() - self._reply_clock) * 1000)
            if error is not None:
                # 只留类型和一句消息，不把整段堆栈或请求体写进运行记录
                self.error = f"{type(error).__name__}: {error}"[:300]

    def fail(self, error: BaseException) -> None:
        """按"台词有没有交出去"归类失败，供接口和前端决定提示哪一种。"""
        self.finish(SAVE_FAILED if self.reply_delivered else REPLY_FAILED, error)

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            end = self.finished_at or time.time()
            payload = {
                "run_id": self.run_id,
                "session_id": self.session_id,
                "mode": self.mode,
                "player_id": self.player_id,
                "status": self.status,
                "started_at": datetime.fromtimestamp(self.started_at).isoformat(timespec="seconds"),
                "duration_ms": int((end - self.started_at) * 1000),
                "queue_ms": self.queue_ms,
                "first_token_ms": self.first_token_ms,
                "reply_ms": self.reply_ms,
                "save_ms": self.save_ms,
                "memory_status": self.memory_status,
                "reply_chars": len(self.reply),
                "error": self.error,
            }
        payload["nodes"] = [{"name": s.name, "ms": s.ms, "error": s.error} for s in self.nodes]
        payload["tools"] = [{"name": s.name, "ms": s.ms, "error": s.error} for s in self.tools]
        return payload


class RunRecorder(BaseCallbackHandler):
    """LangChain 回调 -> 运行记录。回调和业务不在同一线程，统一加锁。"""

    def __init__(self, run: RunRecord):
        self.run = run
        self._spans: dict[str, Span] = {}
        self._lock = threading.Lock()

    def on_chain_start(self, serialized, inputs, *, run_id=None, parent_run_id=None,
                       metadata=None, tags=None, **kwargs) -> None:
        metadata = metadata or {}
        node = metadata.get("langgraph_node")
        # 条件路由继承 node 元信息，但本身不是图节点执行。
        if not node or ("langgraph_step" in metadata and not any(tag.startswith("graph:step:") for tag in (tags or ()))):
            return
        with self._lock:
            span = Span(str(node), time.perf_counter())
            self._spans[str(run_id)] = span
            self.run.nodes.append(span)

    def on_chain_end(self, outputs, *, run_id=None, **kwargs) -> None:
        self._close(str(run_id))

    def on_chain_error(self, error, *, run_id=None, **kwargs) -> None:
        self._close(str(run_id), type(error).__name__)

    def on_tool_start(self, serialized, input_str, *, run_id=None, parent_run_id=None,
                      **kwargs) -> None:
        name = (serialized or {}).get("name") or "tool"
        with self._lock:
            span = Span(str(name), time.perf_counter())
            self._spans[str(run_id)] = span
            self.run.tools.append(span)

    def on_tool_end(self, output, *, run_id=None, **kwargs) -> None:
        self._close(str(run_id))

    def on_tool_error(self, error, *, run_id=None, **kwargs) -> None:
        self._close(str(run_id), type(error).__name__)

    def _close(self, key: str, error: str | None = None) -> None:
        with self._lock:
            span = self._spans.pop(key, None)
        if span is not None:
            span.close(error)


class RunRegistry:
    """最近若干轮的运行记录：内存里按 run_id 查，另可追加 JSONL 供事后翻。"""

    def __init__(self, capacity: int = 200, path: str | Path | None = None):
        self._capacity = max(1, capacity)
        self._path = Path(path) if path else None
        self._items: "OrderedDict[str, dict]" = OrderedDict()
        self._lock = threading.Lock()
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls) -> "RunRegistry":
        path = os.getenv("MNEMOSYNE_RUN_LOG", "data/runs.jsonl") or None
        return cls(capacity=int(os.getenv("MNEMOSYNE_RUNS_KEPT", "200")), path=path)

    def add(self, run: RunRecord) -> None:
        record = run.to_dict()
        with self._lock:
            self._items[record["run_id"]] = record
            self._items.move_to_end(record["run_id"])
            while len(self._items) > self._capacity:
                self._items.popitem(last=False)
        self._append(record)

    def get(self, run_id: str) -> dict | None:
        with self._lock:
            return self._items.get(run_id)

    def recent(self, limit: int = 20) -> list[dict]:
        with self._lock:
            records = list(self._items.values())
        return list(reversed(records[-max(1, limit):]))

    def _append(self, record: dict) -> None:
        if self._path is None:
            return
        try:
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            # 记录写不进去不能影响这一轮对话
            logger.warning("运行记录写入失败：%s", self._path)


@dataclass
class Slot:
    """拿到执行权时回填排队时长（毫秒）。"""

    waited_ms: int


class TurnGate:
    """排队闸门：同会话串行、全局并发封顶、等太久或排太满直接拒。

    重试不在这里做。模型调用失败由节点内的客户端重试；整轮不重跑，否则
    act 给过的物品、reflect 调过的信任值都会再来一次。
    """

    def __init__(self, max_concurrency: int = 4, per_session: int = 2,
                 wait_timeout: float = 30.0):
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self._per_session = max(1, per_session)
        self._timeout = max(0.05, wait_timeout)
        self._locks: dict[str, asyncio.Lock] = {}
        self._inflight: dict[str, int] = {}
        self._guard = asyncio.Lock()

    @classmethod
    def from_env(cls) -> "TurnGate":
        return cls(
            max_concurrency=int(os.getenv("MNEMOSYNE_MAX_CONCURRENCY", "4")),
            per_session=int(os.getenv("MNEMOSYNE_SESSION_QUEUE", "2")),
            wait_timeout=float(os.getenv("MNEMOSYNE_QUEUE_TIMEOUT", "30")),
        )

    def pending(self, session_id: str) -> int:
        """该会话正在执行和正在排队的轮次数。"""
        return self._inflight.get(session_id, 0)

    @asynccontextmanager
    async def slot(self, session_id: str):
        async with self._guard:
            if self._inflight.get(session_id, 0) >= self._per_session:
                raise QueueFull(session_id)
            self._inflight[session_id] = self._inflight.get(session_id, 0) + 1
            lock = self._locks.setdefault(session_id, asyncio.Lock())

        held_lock = held_sem = False
        started = time.perf_counter()
        try:
            try:
                await asyncio.wait_for(lock.acquire(), timeout=self._timeout)
                held_lock = True
            except TimeoutError as exc:
                raise QueueTimeout("等待该会话上一轮结束超时") from exc

            waited_ms = int((time.perf_counter() - started) * 1000)
            left = self._timeout - waited_ms / 1000
            try:
                await asyncio.wait_for(self._sem.acquire(), timeout=max(left, 0.01))
                held_sem = True
            except TimeoutError as exc:
                raise QueueTimeout("等待全局并发名额超时") from exc

            yield Slot(waited_ms=int((time.perf_counter() - started) * 1000))
        finally:
            if held_sem:
                self._sem.release()
            if held_lock:
                lock.release()
            async with self._guard:
                left_over = self._inflight.get(session_id, 0) - 1
                if left_over > 0:
                    self._inflight[session_id] = left_over
                else:
                    # 计数归零才回收锁对象；还有排队者时它仍被引用
                    self._inflight.pop(session_id, None)
                    self._locks.pop(session_id, None)


def new_run(session_id: str, mode: str = "chat", player_id: int | None = None) -> RunRecord:
    return RunRecord(session_id=session_id, mode=mode, player_id=player_id)
