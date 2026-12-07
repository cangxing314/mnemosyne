"""回复结束、排队上限与记忆保存的时序测试，不调用模型和真实数据库。"""

import asyncio
import json
import os
import unittest
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

with patch("dotenv.load_dotenv", return_value=False), patch.dict(os.environ, {
    "MNEMOSYNE_API_KEY": "test-key",
    "MNEMOSYNE_BASE_URL": "https://example.invalid/v1",
}):
    with patch("app.agent.graph.build_graph"):
        from app import api
        from app.agent import graph

from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app import voice
from app.agent.harness import RunRegistry, TurnGate
from app.world.models import Base, use_world_engine
from app.world.sessions import open_save


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.patches.enter_context(use_world_engine(engine))
        self.patches.enter_context(patch.object(
            api, "gate", TurnGate(max_concurrency=4, per_session=2, wait_timeout=5)))
        self.patches.enter_context(patch.object(
            api, "runs", RunRegistry(capacity=50, path=None)))
        self.patches.enter_context(patch.object(api, "active_turns", set()))
        self.save_id = open_save("a")

    async def test_reply_done_arrives_before_memory_save_finishes(self):
        release = asyncio.Event()
        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"token": "听见了。"}
                yield {"reply_done": "听见了。"}
                await release.wait()
        queue = asyncio.Queue()
        with patch.object(api, "graph_stream", FakeGraph()):
            task = asyncio.create_task(api._run_stream_turn(api.ChatRequest(session_id="a", message="你好"), self.save_id, queue))
            try:
                self.assertIn("event: token", await asyncio.wait_for(queue.get(), 1))
                self.assertIn("event: reply_done", await asyncio.wait_for(queue.get(), 1))
                self.assertFalse(task.done())
                self.assertEqual(api.history("a"), [{"who": "user", "text": "你好"}, {"who": "npc", "text": "听见了。"}])
            finally:
                release.set()
                await task
        self.assertEqual(await queue.get(), "data: [DONE]\n\n")

    async def test_next_turn_waits_for_previous_memory_and_uses_latest_history(self):
        release = asyncio.Event()
        calls = []
        class FakeGraph:
            async def astream(self, state, **kwargs):
                calls.append(state)
                yield {"reply_done": "回应" + state["user_message"]}
                if state["user_message"] == "第一句":
                    await release.wait()
        first, second = asyncio.Queue(), asyncio.Queue()
        with patch.object(api, "graph_stream", FakeGraph()):
            one = asyncio.create_task(api._run_stream_turn(api.ChatRequest(session_id="a", message="第一句"), self.save_id, first))
            await asyncio.wait_for(first.get(), 1)
            two = asyncio.create_task(api._run_stream_turn(api.ChatRequest(session_id="a", message="第二句"), self.save_id, second))
            try:
                self.assertIn("event: waiting", await asyncio.wait_for(second.get(), 1))
                self.assertEqual(len(calls), 1)
            finally:
                release.set()
                await asyncio.gather(one, two)
        self.assertEqual(calls[1]["round_no"], 1)
        self.assertIn("老陈：回应第一句", calls[1]["history"])

    async def test_different_sessions_do_not_block_each_other(self):
        release = asyncio.Event()
        class FakeGraph:
            async def astream(self, state, **kwargs):
                yield {"reply_done": "听见了。"}
                if state["player_id"] == 1:
                    await release.wait()
        other = open_save("b")
        first, second = asyncio.Queue(), asyncio.Queue()
        with patch.object(api, "graph_stream", FakeGraph()):
            one = asyncio.create_task(api._run_stream_turn(api.ChatRequest(session_id="a", message="第一句"), self.save_id, first))
            await asyncio.wait_for(first.get(), 1)
            try:
                await asyncio.wait_for(api._run_stream_turn(api.ChatRequest(session_id="b", message="你好"), other, second), 1)
                self.assertFalse(one.done())
                self.assertIn("event: reply_done", await second.get())
            finally:
                release.set()
                await one

    async def test_busy_is_reported_when_session_queue_is_full(self):
        release = asyncio.Event()
        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"reply_done": "听见了。"}
                await release.wait()
        first, second = asyncio.Queue(), asyncio.Queue()
        with patch.object(api, "gate", TurnGate(max_concurrency=4, per_session=1, wait_timeout=5)), \
                patch.object(api, "graph_stream", FakeGraph()):
            one = asyncio.create_task(api._run_stream_turn(api.ChatRequest(session_id="a", message="第一句"), self.save_id, first))
            await asyncio.wait_for(first.get(), 1)
            try:
                await api._run_stream_turn(api.ChatRequest(session_id="a", message="第二句"), self.save_id, second)
            finally:
                release.set()
                await one
        events = [second.get_nowait() for _ in range(second.qsize())]
        self.assertTrue(any('"phase": "busy"' in event for event in events))
        self.assertEqual(api.history("a"), [{"who": "user", "text": "第一句"}, {"who": "npc", "text": "听见了。"}])

    async def test_waiting_too_long_is_reported(self):
        release = asyncio.Event()
        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"reply_done": "听见了。"}
                await release.wait()
        first, second = asyncio.Queue(), asyncio.Queue()
        with patch.object(api, "gate", TurnGate(max_concurrency=4, per_session=2, wait_timeout=0.05)), \
                patch.object(api, "graph_stream", FakeGraph()):
            one = asyncio.create_task(api._run_stream_turn(api.ChatRequest(session_id="a", message="第一句"), self.save_id, first))
            await asyncio.wait_for(first.get(), 1)
            try:
                await asyncio.wait_for(
                    api._run_stream_turn(api.ChatRequest(session_id="a", message="第二句"), self.save_id, second), 2)
            finally:
                release.set()
                await one
        events = [second.get_nowait() for _ in range(second.qsize())]
        self.assertTrue(any('"phase": "queue"' in event for event in events))

    async def test_closing_event_reader_does_not_cancel_memory_save(self):
        release = asyncio.Event()
        saved = asyncio.Event()
        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"reply_done": "听见了。"}
                await release.wait()
                saved.set()
        with patch.object(api, "graph_stream", FakeGraph()):
            response = await api.chat_stream(api.ChatRequest(session_id="a", message="你好"))
            iterator = response.body_iterator
            try:
                self.assertIn("reply_done", await asyncio.wait_for(anext(iterator), 1))
                await iterator.aclose()
                tasks = list(api.active_turns)
                self.assertEqual(len(tasks), 1)
                self.assertFalse(tasks[0].done())
            finally:
                release.set()
                await asyncio.gather(*list(api.active_turns))
        self.assertTrue(saved.is_set())

    async def test_save_failure_keeps_completed_reply_and_reports_phase(self):
        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"reply_done": "听见了。"}
                raise RuntimeError("internal details")
        queue = asyncio.Queue()
        with patch.object(api, "graph_stream", FakeGraph()), self.assertLogs("app.api", level="ERROR"):
            await api._run_stream_turn(api.ChatRequest(session_id="a", message="你好"), self.save_id, queue)
        events = [queue.get_nowait() for _ in range(queue.qsize())]
        self.assertIn('"phase": "saving"', events[1])
        self.assertNotIn("internal details", events[1])
        self.assertNotIn("data: [DONE]\n\n", events)
        self.assertEqual(api.history("a"), [{"who": "user", "text": "你好"}, {"who": "npc", "text": "听见了。"}])

    async def test_failed_turn_is_kept_in_the_run_registry(self):
        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"reply_done": "听见了。"}
                raise RuntimeError("boom")
        queue = asyncio.Queue()
        with patch.object(api, "graph_stream", FakeGraph()), self.assertLogs("app.api", level="ERROR"):
            await api._run_stream_turn(api.ChatRequest(session_id="a", message="你好"), self.save_id, queue)
        events = [queue.get_nowait() for _ in range(queue.qsize())]
        payload = [json.loads(event.split("data: ", 1)[1]) for event in events
                   if event and event.startswith("event: error")]
        record = api.runs.get(payload[0]["run_id"])
        self.assertEqual(record["status"], "save_failed")
        self.assertEqual(record["error"].split(":", 1)[0], "RuntimeError")

    async def test_non_streaming_endpoint_obeys_the_same_session_order(self):
        release = asyncio.Event()
        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"reply_done": "上一句回应"}
                await release.wait()
        queue = asyncio.Queue()
        with patch.object(api, "graph_stream", FakeGraph()), patch.object(api.graph, "invoke", return_value={"npc_reply": "下一句回应"}) as invoke:
            one = asyncio.create_task(api._run_stream_turn(api.ChatRequest(session_id="a", message="上一句"), self.save_id, queue))
            await asyncio.wait_for(queue.get(), 1)
            two = asyncio.create_task(api.chat(api.ChatRequest(session_id="a", message="下一句")))
            try:
                await asyncio.sleep(0)
                invoke.assert_not_called()
            finally:
                release.set()
                await asyncio.gather(one, two)
        self.assertIn("老陈：上一句回应", invoke.call_args.args[0]["history"])


class SpeechProfileTests(unittest.IsolatedAsyncioTestCase):
    async def test_custom_speech_profile_is_forwarded_without_exposing_it_to_browser(self):
        profile = {"model": "cosyvoice-v3.5-plus", "voice": "fixture-voice", "pitch": 0.94,
                   "rate": 1, "volume": 50, "instruction": "用普通话平声说。", "bass_db": 0}
        captured = []

        class Provider:
            async def send(self, _command):
                pass

            async def __aiter__(self):
                yield b"pcm"
                yield '{"header":{"event":"task-finished"}}'

        @asynccontextmanager
        async def task(_key, config):
            captured.append(config)
            yield Provider(), "test-task"

        with (patch.dict(os.environ, {"MNEMOSYNE_TTS_PROFILE": json.dumps(profile), "DASHSCOPE_API_KEY": "test"}),
              patch.object(voice, "task_for", task)):
            self.assertEqual(voice.config(), {"streaming": True, "playback_rate": 24000, "playback_bass_db": 0})
            self.assertEqual([frame async for frame in voice.audio_frames("test", "炉子热着。")], [b"pcm"])
        self.assertEqual(captured[0]["model"], profile["model"])
        self.assertEqual(captured[0]["parameters"], {
            "text_type": "PlainText", "voice": profile["voice"], "format": "pcm", "sample_rate": 24000,
            "pitch": profile["pitch"], "rate": profile["rate"], "volume": profile["volume"],
            "instruction": profile["instruction"],
        })

    def test_unconfigured_or_invalid_speech_profile_uses_builtin_voice(self):
        with patch.dict(os.environ, {"MNEMOSYNE_TTS_PROFILE": ""}):
            self.assertEqual(voice.speech_profile().voice, "longlaobo")
        with (patch.dict(os.environ, {"MNEMOSYNE_TTS_PROFILE": '{"pitch": 4}'}),
              self.assertLogs(voice.logger, level="WARNING")):
            self.assertEqual(voice.speech_profile().bass_db, 2)


class RespondEventsTests(unittest.TestCase):
    def test_voice_turn_reuses_decide_dialogue_only_when_no_tools_are_needed(self):
        events = []
        line = "“我是陈铁山，镇上的铁匠。”"
        state = {"user_message": "你是谁？", "voice_input": True, "turn": 0}
        choice = SimpleNamespace(finish_reason="stop", message=SimpleNamespace(tool_calls=[], content=line))
        result = SimpleNamespace(choices=[choice], usage=None)
        with patch.object(graph, "_turn_tools", return_value=[]), \
                patch.object(graph, "build_context", return_value=""), \
                patch.object(graph.client.chat.completions, "create", return_value=result), \
                patch.object(graph, "get_stream_writer", return_value=events.append), \
                patch.object(graph, "ChatOpenAI") as model:
            decision = graph.decide(state)
            self.assertEqual(graph.respond({**state, **decision})["npc_reply"], line)
            self.assertEqual(events, [{"reply_done": line}])
            model.assert_not_called()

            model.return_value.stream.return_value = [SimpleNamespace(content="“我还没把铜牌交出去。”")]
            with patch.object(graph, "grounded_reply", return_value=None):
                graph.respond({**state, **decision, "user_message": "铜牌怎么样了？"})
            model.assert_called_once()

    def test_tool_markup_with_punctuation_stays_out_of_the_reply_stream(self):
        events = []
        chunks = ["炉火旺着。<tool_call>隐藏参数。", "</tool_call>别伸手。"]
        with patch.object(graph, "build_context", return_value=""), \
                patch.object(graph, "get_stream_writer", return_value=events.append), \
                patch.object(graph, "ChatOpenAI") as model:
            model.return_value.stream.return_value = [SimpleNamespace(content=part) for part in chunks]
            result = graph.respond({"user_message": "你好"})
        self.assertEqual(events, [{"token": "炉火旺着。"}, {"reply_done": "炉火旺着。别伸手。"}])
        self.assertEqual(result["npc_reply"], "炉火旺着。别伸手。")

    def test_respond_emits_completed_reply_with_usage(self):
        events = []
        chunks = [SimpleNamespace(content="听见了。", usage_metadata={"total_tokens": 2})]
        with patch.object(graph, "build_context", return_value=""), \
                patch.object(graph, "get_stream_writer", return_value=events.append), \
                patch.object(graph, "ChatOpenAI") as model:
            model.return_value.stream.return_value = chunks
            result = graph.respond({"user_message": "你好", "llm_tokens": 3})
        self.assertEqual(events, [{"token": "听见了。"}, {"reply_done": result["npc_reply"]}])
        self.assertEqual(result["llm_tokens"], 5)


if __name__ == "__main__":
    unittest.main()
