"""反思节点的离线回归测试。"""

import json
import os
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from openai import APITimeoutError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

with patch("dotenv.load_dotenv", return_value=False), patch.dict(os.environ, {
    "MNEMOSYNE_API_KEY": "test-key",
    "MNEMOSYNE_BASE_URL": "https://example.invalid/v1",
}):
    from app.agent import graph

from app.memory.models import Memory, MemoryIndex
from app.world.models import Base, Player, Relationship, Save, TurnLog, use_world_engine


def response(text):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(total_tokens=7),
    )


class ReflectTests(unittest.TestCase):
    def setUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch(
            "socket.socket.connect", side_effect=AssertionError("测试不允许联网")))
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as session:
            player = Player(name="测试玩家")
            session.add(player)
            session.flush()
            session.add(Save(id=player.id))
            session.commit()
            self.player_id = player.id
        for target in ("app.agent.graph.get_engine", "app.agent.trace.get_engine",
                       "app.world.state.get_engine"):
            self.patches.enter_context(patch(target, return_value=self.engine))
        self.patches.enter_context(use_world_engine(self.engine))
        self.client = self.patches.enter_context(patch("app.agent.graph.client"))
        self.client.chat.completions.create.return_value = response("[]")
        self.state = {
            "player_id": self.player_id,
            "user_message": "我叫阿明，我来帮忙",
            "npc_reply": "那就帮我拉风箱吧。",
            "round_no": 0,
            "used_tools": ["get_world_state"],
            "llm_ms": 20,
            "llm_tokens": 30,
        }
        self.fact = {"key": "name", "kind": "semantic", "content_raw": "玩家叫阿明", "source_quote": "我叫阿明"}

    def test_reflection_normalizes_promise_keys(self):
        facts = graph._parse_reflection_facts(json.dumps([
            {"key": "promise_ore", "kind": "semantic", "content_raw": "玩家答应带矿石",
             "source_quote": "我答应给你带矿石"},
            {"key": "promise_letter", "kind": "commitment", "content_raw": "玩家答应送信",
             "source_quote": "我答应送信"},
        ], ensure_ascii=False), "我答应给你带矿石，我答应送信")
        self.assertEqual([fact["key"] for fact in facts], ["promise"])

    def test_forge_pause_is_not_a_promise(self):
        facts = graph._parse_reflection_facts(json.dumps([
            {"key": "promise", "kind": "commitment", "content_raw": "玩家把匕首暂停",
             "source_quote": "旧匕首先暂停"},
        ], ensure_ascii=False), "旧匕首先暂停")
        self.assertEqual(facts, [])

    def assert_turn(self, facts, tokens=37):
        with Session(self.engine) as session:
            trust = session.scalar(select(Relationship.trust))
            row = session.scalars(select(TurnLog)).one()
            self.assertEqual(trust, 1)
            self.assertEqual(row.trust_delta, 1)
            self.assertEqual(row.facts, facts)
            self.assertEqual(row.tokens, tokens)
            self.assertEqual(row.npc_reply, self.state["npc_reply"])
            self.assertEqual(row.tool_name, "get_world_state")
            self.assertEqual(row.turn, self.state["round_no"])
            memories = session.scalars(select(Memory)).all()
            self.assertEqual(len(memories), len(facts))
            for memory, fact in zip(memories, facts):
                self.assertEqual(memory.user_id, str(self.player_id))
                self.assertEqual(memory.key, fact["key"])
                self.assertEqual(memory.kind, fact["kind"])
                self.assertEqual(memory.content_raw, fact["content_raw"])
                self.assertEqual(memory.source_quote, fact["source_quote"])
                self.assertIsNotNone(memory.source_event_id)
                self.assertEqual(session.get(MemoryIndex, memory.id).state, "pending")

    def test_valid_fact_is_saved_and_queued(self):
        self.client.chat.completions.create.return_value = response(json.dumps([self.fact]))
        result = graph.reflect(self.state)
        self.assert_turn([self.fact])
        self.assertEqual(result["llm_tokens"], 37)

    def test_empty_list_still_updates_trust_and_logs(self):
        graph.reflect(self.state)
        self.assert_turn([])

    def test_unverifiable_quote_does_not_write_fact_or_job(self):
        forged = dict(self.fact, source_quote="老陈说玩家叫阿明")
        self.client.chat.completions.create.return_value = response(json.dumps([forged]))
        with self.assertLogs(graph.__name__, level="WARNING"):
            graph.reflect(self.state)
        self.assert_turn([])
        with Session(self.engine) as session:
            self.assertIsNone(session.scalar(select(MemoryIndex)))

    def test_fenced_json_is_accepted(self):
        text = "结果如下：\n```json\n" + json.dumps([self.fact]) + "\n```"
        self.client.chat.completions.create.return_value = response(text)
        graph.reflect(self.state)
        self.assert_turn([self.fact])

    def test_bad_json_still_updates_trust_and_logs(self):
        self.client.chat.completions.create.return_value = response("这次没能提取出事实")
        with self.assertLogs(graph.__name__, level="WARNING"):
            graph.reflect(self.state)
        self.assert_turn([])

    def test_top_level_object_is_rejected(self):
        self.client.chat.completions.create.return_value = response(json.dumps({"facts": [self.fact]}))
        with self.assertLogs(graph.__name__, level="WARNING"):
            graph.reflect(self.state)
        self.assert_turn([])

    def test_null_is_rejected(self):
        self.client.chat.completions.create.return_value = response("null")
        with self.assertLogs(graph.__name__, level="WARNING"):
            graph.reflect(self.state)
        self.assert_turn([])

    def test_empty_choices_still_updates_trust_and_logs(self):
        self.client.chat.completions.create.return_value = SimpleNamespace(
            choices=[], usage=SimpleNamespace(total_tokens=7))
        with self.assertLogs(graph.__name__, level="WARNING"):
            graph.reflect(self.state)
        self.assert_turn([])

    def test_invalid_items_do_not_discard_valid_fact(self):
        invalid = [None, "不是事实", {}, {"key": "name"},
                   dict(self.fact, key=1), dict(self.fact, key="  "),
                   dict(self.fact, kind="summary"), dict(self.fact, kind=None),
                   dict(self.fact, content_raw=[]), dict(self.fact, content_raw=" ")]
        self.client.chat.completions.create.return_value = response(json.dumps(invalid + [self.fact]))
        with self.assertLogs(graph.__name__, level="WARNING"):
            graph.reflect(self.state)
        self.assert_turn([self.fact])

    def test_timeout_still_updates_trust_and_logs(self):
        self.client.chat.completions.create.side_effect = APITimeoutError(
            request=httpx.Request("POST", "https://example.invalid/v1"))
        with self.assertLogs(graph.__name__, level="WARNING"):
            result = graph.reflect(self.state)
        self.assert_turn([], tokens=30)
        self.assertEqual(result["llm_tokens"], 30)

    def test_failed_request_time_is_counted(self):
        self.client.chat.completions.create.side_effect = APITimeoutError(
            request=httpx.Request("POST", "https://example.invalid/v1"))
        with patch.object(graph.time, "perf_counter", side_effect=[1.0, 1.25]), \
                self.assertLogs(graph.__name__, level="WARNING"):
            result = graph.reflect(self.state)
        self.assertEqual(result["llm_ms"], 270)
        with Session(self.engine) as session:
            self.assertEqual(session.scalar(select(TurnLog.latency_ms)), 270)

    def test_summary_timeout_still_updates_trust_and_logs(self):
        self.state["round_no"] = 4
        self.client.chat.completions.create.side_effect = [response("[]"), APITimeoutError(
            request=httpx.Request("POST", "https://example.invalid/v1"))]
        with self.assertLogs(graph.__name__, level="WARNING"):
            graph.reflect(self.state)
        self.assert_turn([])
        self.assertEqual(self.client.chat.completions.create.call_count, 2)

    def test_summary_timeout_preserves_old_summary(self):
        with Session(self.engine) as session:
            session.add(Memory(user_id=str(self.player_id), key="summary",
                               kind="summary", content_raw="玩家答应来帮工"))
            session.commit()
        self.state["round_no"] = 4
        self.client.chat.completions.create.side_effect = [response("[]"), APITimeoutError(
            request=httpx.Request("POST", "https://example.invalid/v1"))]
        with self.assertLogs(graph.__name__, level="WARNING"):
            graph.reflect(self.state)
        with Session(self.engine) as session:
            summary = session.scalars(select(Memory)).one()
            self.assertEqual(summary.content_raw, "玩家答应来帮工")
            self.assertTrue(summary.is_active)
            self.assertEqual(summary.version, 1)
            self.assertEqual(len(session.scalars(select(TurnLog)).all()), 1)

    def test_summary_success_saves_text_and_counts_usage(self):
        self.state["round_no"] = 4
        self.client.chat.completions.create.side_effect = [
            response("[]"), response(json.dumps([{"event_id": 1, "quote": "我来帮忙"}]))]
        with patch.object(graph.time, "perf_counter", side_effect=[1.0, 1.25, 2.0, 2.5]):
            result = graph.reflect(self.state)
        with Session(self.engine) as session:
            summary = session.scalars(select(Memory)).one()
            self.assertEqual(summary.kind, "summary")
            self.assertEqual(summary.key, "summary")
            self.assertEqual(summary.content_raw, "我来帮忙")
            self.assertEqual(summary.summary_sources, [{"event_id": 1, "quote": "我来帮忙"}])
            self.assertIsNone(session.get(MemoryIndex, summary.id))
            row = session.scalars(select(TurnLog)).one()
            self.assertEqual(row.tokens, 44)
            self.assertEqual(row.latency_ms, 770)
            self.assertEqual(session.scalar(select(Relationship.trust)), 1)
        self.assertEqual(result, {"llm_ms": 770, "llm_tokens": 44, "memory_status": "no_facts"})

    def test_disabled_reflection_still_updates_trust_and_logs(self):
        self.state.update(ablation={"reflection": False}, round_no=4)
        graph.reflect(self.state)
        self.assert_turn([], tokens=30)
        self.client.chat.completions.create.assert_not_called()

    def test_programming_errors_are_not_silenced(self):
        self.client.chat.completions.create.side_effect = RuntimeError("unexpected")
        with self.assertRaisesRegex(RuntimeError, "unexpected"):
            graph.reflect(self.state)


if __name__ == "__main__":
    unittest.main()
