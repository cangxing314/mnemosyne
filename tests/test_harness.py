"""运行 harness 的单测：排队闸门、回调记录、失败分类、记录检索。"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from app.agent.harness import (REPLY_FAILED, SAVE_FAILED, QueueFull, QueueTimeout,
                               RunRecord, RunRegistry, TurnGate)


class GateTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_session_runs_in_order(self):
        gate = TurnGate(max_concurrency=4, per_session=2, wait_timeout=2)
        release = asyncio.Event()
        entered = asyncio.Event()
        order = []

        async def turn(name):
            async with gate.slot("s"):
                order.append(name)
                entered.set()
                await release.wait()

        first = asyncio.create_task(turn("first"))
        await entered.wait()
        second = asyncio.create_task(turn("second"))
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(order, ["first"])

        release.set()
        await asyncio.gather(first, second)
        self.assertEqual(order, ["first", "second"])
        self.assertEqual(gate.pending("s"), 0)

    async def test_full_queue_rejects_extra_turn(self):
        gate = TurnGate(max_concurrency=4, per_session=1, wait_timeout=2)
        release = asyncio.Event()
        entered = asyncio.Event()

        async def hold():
            async with gate.slot("s"):
                entered.set()
                await release.wait()

        task = asyncio.create_task(hold())
        await entered.wait()
        with self.assertRaises(QueueFull):
            async with gate.slot("s"):
                pass

        release.set()
        await task
        self.assertEqual(gate.pending("s"), 0)

    async def test_waiting_too_long_times_out(self):
        gate = TurnGate(max_concurrency=4, per_session=2, wait_timeout=0.05)
        release = asyncio.Event()
        entered = asyncio.Event()

        async def hold():
            async with gate.slot("s"):
                entered.set()
                await release.wait()

        task = asyncio.create_task(hold())
        await entered.wait()
        with self.assertRaises(QueueTimeout):
            async with gate.slot("s"):
                pass
        # 超时的请求不占名额，只剩还在跑的那一轮
        self.assertEqual(gate.pending("s"), 1)

        release.set()
        await task
        self.assertEqual(gate.pending("s"), 0)

    async def test_different_sessions_do_not_share_a_lock(self):
        gate = TurnGate(max_concurrency=4, per_session=1, wait_timeout=2)
        both = asyncio.Event()
        inside = 0

        async def turn(name):
            nonlocal inside
            async with gate.slot(name):
                inside += 1
                if inside == 2:
                    both.set()
                await asyncio.wait_for(both.wait(), 1)

        await asyncio.gather(turn("a"), turn("b"))

    async def test_global_concurrency_is_capped(self):
        gate = TurnGate(max_concurrency=1, per_session=2, wait_timeout=0.05)
        release = asyncio.Event()
        entered = asyncio.Event()

        async def hold():
            async with gate.slot("a"):
                entered.set()
                await release.wait()

        task = asyncio.create_task(hold())
        await entered.wait()
        with self.assertRaises(QueueTimeout):
            async with gate.slot("b"):
                pass

        release.set()
        await task


class RecorderTests(unittest.TestCase):
    def test_failed_respond_is_not_mistaken_for_completed_reply(self):
        run = RunRecord(session_id="s", mode="stream")
        recorder = run.recorder
        recorder.on_chain_start(None, {}, run_id="respond", metadata={"langgraph_node": "respond"})
        recorder.on_chain_error(TimeoutError(), run_id="respond")
        run.fail(TimeoutError())
        self.assertFalse(run.reply_delivered)
        self.assertEqual(run.status, REPLY_FAILED)
        self.assertIsNone(run.reply_ms)
        self.assertIsNone(run.save_ms)

    def test_stream_phase_timings_are_separate_and_non_stream_is_unknown(self):
        from unittest.mock import patch
        run = RunRecord(session_id="s", mode="stream")
        run._clock = 100
        with patch("app.agent.harness.time.perf_counter", side_effect=[101, 103, 107]):
            run.mark_first_token()
            run.mark_reply("听见了")
            run.finish("ok")
        result = run.to_dict()
        self.assertEqual((result["first_token_ms"], result["reply_ms"], result["save_ms"]), (1000, 3000, 4000))
        regular = RunRecord(session_id="s", mode="chat")
        regular.mark_reply("听见了")
        regular.finish("ok")
        self.assertIsNone(regular.reply_ms)
        self.assertIsNone(regular.save_ms)

    def test_nodes_and_tools_are_timed(self):
        run = RunRecord(session_id="s")
        recorder = run.recorder
        node_id, tool_id = str(uuid4()), str(uuid4())

        recorder.on_chain_start(None, {}, run_id=node_id, metadata={"langgraph_node": "respond"})
        recorder.on_tool_start({"name": "tool_recall_memory"}, "", run_id=tool_id, parent_run_id=node_id)
        recorder.on_tool_end("[]", run_id=tool_id)
        recorder.on_chain_end({}, run_id=node_id)

        self.assertEqual([span.name for span in run.nodes], ["respond"])
        self.assertEqual([span.name for span in run.tools], ["tool_recall_memory"])
        self.assertIsNotNone(run.nodes[0].ms)
        self.assertTrue(run.reply_delivered)

    def test_root_chain_is_ignored(self):
        run = RunRecord(session_id="s")
        recorder = run.recorder
        recorder.on_chain_start(None, {}, run_id=str(uuid4()), metadata={})
        recorder.on_chain_end({}, run_id=str(uuid4()))
        self.assertEqual(run.nodes, [])

    def test_errors_are_marked_on_the_span(self):
        run = RunRecord(session_id="s")
        recorder = run.recorder
        span_id = str(uuid4())
        recorder.on_chain_start(None, {}, run_id=span_id, metadata={"langgraph_node": "reflect"})
        recorder.on_chain_error(RuntimeError("boom"), run_id=span_id)

        self.assertEqual(run.nodes[0].name, "reflect")
        self.assertEqual(run.nodes[0].error, "RuntimeError")
        self.assertIsNotNone(run.nodes[0].ms)

    def test_failure_before_reply_is_reply_failed(self):
        run = RunRecord(session_id="s")
        run.fail(RuntimeError("boom"))
        self.assertEqual(run.status, REPLY_FAILED)
        self.assertIn("RuntimeError", run.error)
        self.assertEqual(run.to_dict()["status"], REPLY_FAILED)

    def test_failure_after_reply_is_save_failed(self):
        run = RunRecord(session_id="s")
        run.mark_reply("听见了。")
        run.fail(RuntimeError("boom"))
        self.assertEqual(run.status, SAVE_FAILED)

    def test_record_keeps_lengths_not_dialogue(self):
        run = RunRecord(session_id="s")
        run.mark_reply("机密内容")
        record = run.to_dict()
        self.assertEqual(record["reply_chars"], 4)
        self.assertNotIn("reply", record)
        self.assertNotIn("机密内容", json.dumps(record, ensure_ascii=False))


class CallbackWiringTests(unittest.TestCase):
    def test_langgraph_node_callbacks_reach_the_recorder(self):
        from typing import TypedDict

        from langchain_core.tools import tool
        from langgraph.graph import END, START, StateGraph

        class State(TypedDict):
            value: int

        @tool
        def read_world(value: int) -> int:
            """Read the next test state."""
            return value + 1

        def perceive(state):
            return {"value": read_world.invoke({"value": state["value"]})}

        def route(state):
            return "perceive" if state["value"] < 2 else "respond"

        def respond(state):
            return {}

        builder = StateGraph(State)
        builder.add_node("perceive", perceive)
        builder.add_node("respond", respond)
        builder.add_edge(START, "perceive")
        builder.add_conditional_edges("perceive", route, ["perceive", "respond"])
        builder.add_edge("respond", END)
        compiled = builder.compile()

        run = RunRecord(session_id="s")
        compiled.invoke({"value": 0}, config={"callbacks": [run.recorder]})

        self.assertEqual([span.name for span in run.nodes], ["perceive", "perceive", "respond"])
        self.assertEqual([span.name for span in run.tools], ["read_world", "read_world"])
        self.assertTrue(all(span.ms is not None for span in [*run.nodes, *run.tools]))


class RegistryTests(unittest.TestCase):
    def test_lookup_recent_and_capacity(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "runs" / "runs.jsonl"
            registry = RunRegistry(capacity=2, path=path)
            run_ids = []
            for status in ("ok", "reply_failed", "save_failed"):
                run = RunRecord(session_id="s")
                run.finish(status)
                registry.add(run)
                run_ids.append(run.run_id)

            self.assertIsNone(registry.get(run_ids[0]))
            self.assertEqual([r["status"] for r in registry.recent()], ["save_failed", "reply_failed"])
            self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 3)

    def test_recent_returns_newest_first(self):
        registry = RunRegistry(capacity=10, path=None)
        for _ in range(3):
            run = RunRecord(session_id="s")
            run.finish("ok")
            registry.add(run)
        self.assertEqual(len(registry.recent(limit=2)), 2)


if __name__ == "__main__":
    unittest.main()
