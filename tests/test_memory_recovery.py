"""记忆来源、跨对话召回和索引恢复的回归测试。"""

from datetime import timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

with patch("dotenv.load_dotenv", return_value=False), patch.dict(os.environ, {
    "MNEMOSYNE_API_KEY": "test-key", "MNEMOSYNE_BASE_URL": "https://example.invalid/v1",
}):
    from app import api
    from app.agent import graph

from app.agent.harness import RunRegistry, TurnGate
from app.memory import index_worker, reflection_retry, vectorstore
from app.memory.models import Memory, MemoryEvent, MemoryIndex
from app.memory.sources import record_player_turn
from app.memory.store import find_active, save_facts
from app.memory.summary import save_summary, summary_candidates, summary_text
from app.world.migrations import upgrade_database
from app.world.models import use_world_engine
from app.world.sessions import open_save

OLD = "我给你带矿石"
NEW = "矿石先算了，我改帮你把信送给孙六"
QUERY = "上回说好我替你做什么？"


def fact(text, quote):
    return {"key": "promise", "kind": "commitment", "content_raw": text, "source_quote": quote}


class MemoryRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.engine = create_engine("sqlite:///" + str(Path(directory) / "recovery.db"))
        self.addCleanup(self.engine.dispose)
        upgrade_database(self.engine)
        self.enterContext(use_world_engine(self.engine))
        self.save_id = open_save("memory-a")

    def test_commitment_correction_survives_index_failure_and_new_conversation(self):
        observed = []

        def respond(state):
            if state["user_message"] == QUERY:
                observed.append((state["history"], state["memories_text"]))
                return {"npc_reply": "替我给孙六送信。"}
            return {"npc_reply": "我听见了。"}

        def reflect_model(**kwargs):
            prompt = kwargs["messages"][0]["content"]
            items = []
            if "玩家:" + OLD in prompt:
                items = [fact("玩家答应带矿石", OLD)]
            if "玩家:" + NEW in prompt:
                self.assertIn("玩家答应带矿石", prompt)
                items = [fact("玩家答应送信给孙六", "我改帮你把信送给孙六")]
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content=json.dumps(items, ensure_ascii=False)))], usage=None)

        self.enterContext(patch.object(graph, "search_lore", return_value=[]))
        self.enterContext(patch.object(graph, "decide", return_value={"tool_call": None}))
        self.enterContext(patch.object(graph, "respond", side_effect=respond))
        self.enterContext(patch.object(graph, "_maybe_summarize"))
        self.enterContext(patch.object(graph.client.chat.completions, "create", side_effect=reflect_model))
        compiled = graph.build_graph(use_checkpoint=False)
        self.enterContext(patch.object(api, "graph", compiled))
        self.enterContext(patch.object(api, "gate", TurnGate(wait_timeout=2)))
        self.enterContext(patch.object(api, "runs", RunRegistry(path=None)))
        client = self.enterContext(TestClient(api.app))

        def send(token, text):
            response = client.post("/chat", json={"session_id": token, "message": text})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()["reply"]

        send("memory-a", OLD)
        send("memory-a", NEW)
        for text in ("今天风大", "炉子真暖", "铁锤重吗", "天色晚了", "我先坐会儿"):
            send("memory-a", text)

        with patch.object(vectorstore, "get_embedding", side_effect=OSError("offline")), self.assertLogs(
            index_worker.__name__, level="WARNING"
        ):
            self.assertEqual(index_worker.drain_index_jobs(), 1)

        followup = client.post("/session/followup", json={"session_id": "memory-a"}).json()["session_id"]
        self.assertEqual(client.get("/history", params={"session_id": followup}).json(), [])
        reply = send(followup, QUERY)
        self.assertIn("送信", reply)
        self.assertEqual(observed[0][0], "")
        self.assertIn("送信给孙六", observed[0][1])
        self.assertNotIn("带矿石", observed[0][1])

        read = lambda: client.get("/session/memory", params={"session_id": followup}).json()
        before = read()
        new, old = before["memories"]
        self.assertEqual((new["version"], new["active"], new["index_state"], new["index_attempts"]),
                         (2, True, "pending", 1))
        self.assertEqual(new["source"]["message"], NEW)
        self.assertEqual(new["source"]["quote"], "我改帮你把信送给孙六")
        self.assertEqual((old["active"], old["superseded_by"], old["index_state"]), (False, new["id"], "obsolete"))
        self.assertEqual([item["kind"] for item in before["events"]].count("visit"), 2)
        self.assertEqual(client.get("/session/memory", params={"session_id": "unknown"}).json(),
                         {"memories": [], "events": []})

        later = index_worker.now_utc() + timedelta(minutes=3)
        with patch.object(index_worker, "now_utc", return_value=later), patch.object(
            vectorstore, "get_embedding", return_value=[1.0, 0.0]
        ):
            self.assertEqual(index_worker.drain_index_jobs(), 1)
            hits = vectorstore.retrieve(QUERY, str(self.save_id))
            self.assertEqual([memory.content_raw for memory in hits], ["玩家答应送信给孙六"])
        self.assertEqual(read()["memories"][0]["index_state"], "ready")

    def test_turn_reuses_query_vector_for_player_memory_and_town_lore(self):
        event_id = record_player_turn(self.save_id, "source", OLD, 0, None)
        save_facts(self.save_id, event_id, [fact(OLD, OLD)])
        embedding = [1.0, 0.0]
        lore = {"documents": [["铁溪镇有一座老铁匠铺。"]], "metadatas": [[{"category": "town"}]]}
        with patch.object(vectorstore, "get_embedding", return_value=embedding) as provider:
            self.assertEqual(index_worker.drain_index_jobs(), 1)
            provider.reset_mock()
            with patch.object(vectorstore, "get_lore_collection") as collection:
                collection.return_value.query.return_value = lore
                state = graph.perceive(graph.new_turn_state(self.save_id, QUERY, 1, []))
                collection.return_value.query.assert_called_once_with(query_embeddings=[embedding], n_results=3)
            provider.assert_called_once_with(QUERY)

        self.assertIn(OLD, state["memories_text"])
        self.assertEqual(state["lore_text"], lore["documents"][0][0])

    def test_late_reflection_retry_cannot_restore_a_superseded_promise(self):
        original = record_player_turn(self.save_id, "old-reflection", OLD, 0, None)
        with patch.object(reflection_retry, "now_utc", return_value=index_worker.now_utc() - timedelta(seconds=5)):
            self.assertEqual(reflection_retry.defer_reflection(self.save_id, original, "p", True, "timeout"), "pending_retry")
            self.assertEqual(reflection_retry.defer_reflection(self.save_id, original, "p", True, "timeout"), "pending_retry")
        corrected = record_player_turn(self.save_id, "fresh-reflection", NEW, 1, None)
        save_facts(self.save_id, corrected, [fact(NEW, NEW)])
        with patch.object(graph, "extract_reflection", return_value=[fact(OLD, OLD)]) as provider:
            self.assertEqual(reflection_retry.drain_reflection_retries(), 1)
            self.assertEqual(reflection_retry.drain_reflection_retries(), 0)
            provider.assert_called_once()
        with Session(self.engine) as session:
            self.assertEqual(find_active(session, user_id=str(self.save_id), key="promise").source_event_id, corrected)

    def test_summary_retains_unaffected_sources_and_excludes_replaced_or_foreign_sources(self):
        original = record_player_turn(self.save_id, "old", OLD, 0, None)
        save_facts(self.save_id, original, [fact(OLD, OLD)])
        episode = "我暴雪天给你送过青炭"
        episode_id = record_player_turn(self.save_id, "episode", episode, 4, None)
        foreign_id = record_player_turn(open_save("other-save"), "foreign", "另一个人的原话", 0, None)
        save_summary(self.save_id, episode_id, [
            {"event_id": original, "quote": OLD}, {"event_id": episode_id, "quote": episode},
            {"event_id": foreign_id, "quote": "另一个人的原话"}, {"event_id": episode_id, "quote": "编造的原话"},
        ])
        corrected = record_player_turn(self.save_id, "new", NEW, 5, None)
        save_facts(self.save_id, corrected, [fact(NEW, NEW)])
        with Session(self.engine) as session:
            summary = find_active(session, user_id=str(self.save_id), key="summary")
            self.assertEqual(summary_text(session, self.save_id, summary), episode)
            self.assertEqual(summary.source_turn, 4)
        self.assertEqual(summary_candidates(self.save_id, corrected), [
            {"event_id": episode_id, "quote": episode}, {"event_id": corrected, "quote": NEW},
        ])
        save_summary(self.save_id, corrected, [])
        with Session(self.engine) as session:
            updated = find_active(session, user_id=str(self.save_id), key="summary")
            self.assertEqual(summary_text(session, self.save_id, updated), episode)
            self.assertEqual(updated.source_turn, 5)

    def test_expired_lease_cannot_overwrite_a_recovered_vector(self):
        event_id = record_player_turn(self.save_id, "source", OLD, 0, None)
        save_facts(self.save_id, event_id, [fact(OLD, OLD)])
        first = index_worker._claim()
        self.assertIsNotNone(first)
        later = index_worker.now_utc() + timedelta(seconds=index_worker.LEASE_SECONDS + 1)
        with patch.object(index_worker, "now_utc", return_value=later):
            second = index_worker._claim()
            self.assertNotEqual(second.token, first.token)
            index_worker._finish(second, vector=[1.0, 2.0])
            index_worker._finish(first, vector=[9.0, 9.0])
        with Session(self.engine) as session:
            row = session.get(MemoryIndex, first.memory_id)
            self.assertEqual((row.state, row.attempts, row.embedding), ("ready", 2, [1.0, 2.0]))

    def test_replaying_old_source_cannot_restore_old_commitment(self):
        old = record_player_turn(self.save_id, "turn-old", OLD, 0, None)
        new = record_player_turn(self.save_id, "turn-new", NEW, 1, None)
        save_facts(self.save_id, new, [fact("玩家答应送信给孙六", NEW)])
        save_facts(self.save_id, old, [fact("玩家答应带矿石", OLD)])
        save_facts(self.save_id, new, [fact("玩家答应送信给孙六", NEW)])
        with Session(self.engine) as session:
            self.assertEqual(len(session.scalars(select(MemoryEvent)).all()), 2)
            self.assertEqual([item.content_raw for item in session.scalars(select(Memory))],
                             ["玩家答应送信给孙六"])
            self.assertIsNotNone(session.scalar(select(MemoryIndex)))
