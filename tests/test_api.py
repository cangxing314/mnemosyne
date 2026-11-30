"""界面状态接口与流式传输的离线测试。"""

import json
import os
import socket
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import ExitStack, asynccontextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

with patch("dotenv.load_dotenv", return_value=False), patch.dict(os.environ, {
    "MNEMOSYNE_API_KEY": "test-key",
    "MNEMOSYNE_BASE_URL": "https://example.invalid/v1",
}):
    with patch("app.agent.graph.build_graph"):
        from app import api

from app.agent.harness import QueueFull, QueueTimeout, RunRegistry, TurnGate
from app.memory.models import Memory, MemoryIndex
from app.world.models import (
    Base, BrowserSession, ChatTurn, InventoryItem, Player, Relationship, Save, use_world_engine,
)

socket_connect = socket.socket.connect


def local_connect(sock, address):
    # Windows 的事件循环会用回环 socket 做线程唤醒。
    if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
        return socket_connect(sock, address)
    raise AssertionError("测试不允许访问外网")


class RejectingGate:
    """闸门在进入时直接拒绝，用来验接口把两种拒绝映射成什么状态码。"""

    def __init__(self, error):
        self.error = error

    def pending(self, session_id):
        return 1

    @asynccontextmanager
    async def slot(self, session_id):
        raise self.error
        yield


class InterfaceTests(unittest.TestCase):
    def setUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch("socket.socket.connect", new=local_connect))
        # TestClient 在线程内执行路由，共享同一份内存库。
        from sqlalchemy.pool import StaticPool
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        self.patches.enter_context(use_world_engine(self.engine))
        self.gate = self.patches.enter_context(patch.object(
            api, "gate", TurnGate(max_concurrency=4, per_session=2, wait_timeout=5)))
        self.runs = self.patches.enter_context(patch.object(
            api, "runs", RunRegistry(capacity=50, path=None)))
        self.client = TestClient(api.app)
        self.addCleanup(self.client.close)
        with Session(self.engine) as session:
            session.add_all([Player(id=1, name="甲"), Player(id=2, name="乙")])
            session.flush()
            session.add_all([Save(id=1), Save(id=2)])
            session.commit()

    def bind_browser(self, session_id, save_id):
        with Session(self.engine) as session:
            session.add(BrowserSession(token_hash=sha256(session_id.encode()).hexdigest(), save_id=save_id))
            session.commit()

    def test_new_visitor_does_not_create_player(self):
        result = self.client.get("/session/state", params={"session_id": "new"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {
            "started": False, "turns": 0, "trust": 0, "memories": [], "items": [], "quests": [],
        })
        with Session(self.engine) as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Player)), 2)
            self.assertEqual(session.scalar(select(func.count()).select_from(BrowserSession)), 0)

    def test_saved_world_survives_reopening_database(self):
        from app.world.migrations import upgrade_database
        from app.world.sessions import open_save
        from app.world.commission import process_commission
        from app.world.state import update_quest

        with TemporaryDirectory() as directory:
            url = f"sqlite:///{Path(directory) / 'saved-world.db'}"
            first_engine = create_engine(url)
            try:
                upgrade_database(first_engine)
                with use_world_engine(first_engine), patch.object(
                    api.graph, "invoke", return_value={"npc_reply": "听见了。"},
                ):
                    for token, message in (("save-a", "我替你找阿福"), ("save-b", "空闲聊")):
                        response = self.client.post("/chat", json={"session_id": token, "message": message})
                        self.assertEqual(response.status_code, 200)
                    first_id = open_save("save-a")
                    second_id = open_save("save-b")
                    self.assertNotEqual(first_id, second_id)
                    self.assertEqual(update_quest(first_id, "邻镇有消息")["stage"], 1)
                    self.assertEqual(update_quest(first_id, "路标指向王都")["stage"], 2)
                    self.assertTrue(process_commission(first_id, "accept-a", "我愿意替你找阿福")["ok"])
            finally:
                first_engine.dispose()

            reopened = create_engine(url)
            try:
                with use_world_engine(reopened):
                    self.assertEqual(open_save("save-a"), first_id)
                    self.assertEqual(open_save("save-b"), second_id)
                    a = self.client.get("/session/state", params={"session_id": "save-a"}).json()
                    b = self.client.get("/session/state", params={"session_id": "save-b"}).json()
                    self.assertEqual(a["quests"][0]["stage"], 3)
                    self.assertEqual(b["quests"][0]["stage"], 0)
                    self.assertEqual(a["items"], [{"name": "学徒铜牌", "quantity": 1}])
                    self.assertEqual(b["items"], [])
                    messages = self.client.get("/history", params={"session_id": "save-a"}).json()
                    self.assertEqual(messages, [
                        {"who": "user", "text": "我替你找阿福"}, {"who": "npc", "text": "听见了。"},
                    ])
            finally:
                reopened.dispose()

    def test_state_only_contains_current_players_active_data(self):
        self.bind_browser("a", 1)
        with Session(self.engine) as session:
            session.add_all([
                Relationship(player_id=1, trust=3), Relationship(player_id=2, trust=-2),
                Memory(user_id="1", key="name", kind="semantic", content_raw="玩家叫林风"),
                Memory(user_id="1", key="old", kind="semantic", content_raw="旧事实", is_active=False),
                Memory(user_id="1", key="summary", kind="summary", content_raw="摘要"),
                Memory(user_id="2", key="name", kind="semantic", content_raw="另一个玩家"),
                InventoryItem(save_id=1, item_key="token", item_name="铜牌", holder="player:1", quantity=1),
                InventoryItem(save_id=2, item_key="other", item_name="别人的物品", holder="player:2"),
                InventoryItem(save_id=1, item_key="stock", item_name="铺里的匕首", holder="npc"),
                ChatTurn(run_id="a-run", save_id=1, round_no=0, user_message="你好", npc_reply="嗯",
                         conversation_key=sha256(b"a").hexdigest()),
                ChatTurn(run_id="b-run", save_id=2, round_no=0, user_message="你好", npc_reply="嗯"),
            ])
            session.commit()
        result = self.client.get("/session/state", params={"session_id": "a"}).json()
        self.assertEqual(result, {
            "started": True, "turns": 1, "trust": 3,
            "memories": [{"key": "name", "kind": "semantic", "text": "玩家叫林风"}],
            "items": [{"name": "铜牌", "quantity": 1}], "quests": [],
        })

    def test_stream_preserves_newlines_and_unicode(self):
        self.bind_browser("a", 1)
        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"token": "第一句\n\n第二句"}
                yield {"token": "。锤子没停。"}
        with patch.object(api, "graph_stream", FakeGraph()):
            response = self.client.post("/chat/stream", json={"session_id": "a", "message": "你好"})
        self.assertEqual(response.status_code, 200)
        events = response.text.strip().split("\n\n")
        tokens = [json.loads(event.split("data: ", 1)[1])["text"] for event in events if event.startswith("event: token")]
        self.assertEqual(tokens, ["第一句\n\n第二句", "。锤子没停。"])
        self.assertEqual(events[-1], "data: [DONE]")
        self.assertEqual(api.history("a"), [
            {"who": "user", "text": "你好"}, {"who": "npc", "text": "第一句\n\n第二句。锤子没停。"},
        ])

    def test_stream_failure_is_reported_without_marking_complete(self):
        self.bind_browser("a", 1)
        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"token": "还没说完"}
                raise RuntimeError("internal details")
        with patch.object(api, "graph_stream", FakeGraph()), self.assertLogs("app.api", level="ERROR"):
            response = self.client.post("/chat/stream", json={"session_id": "a", "message": "你好"})
        self.assertIn("event: error", response.text)
        self.assertNotIn("[DONE]", response.text)
        self.assertNotIn("internal details", response.text)
        self.assertEqual(api.history("a"), [])

    def test_chat_returns_run_id_and_records_ok(self):
        self.bind_browser("a", 1)
        with patch.object(api.graph, "invoke", return_value={"npc_reply": "嗯。"}):
            response = self.client.post("/chat", json={"session_id": "a", "message": "你好"})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["reply"], "嗯。")
        record = self.runs.get(payload["run_id"])
        self.assertEqual(record["status"], "ok")
        self.assertEqual(record["mode"], "chat")
        self.assertEqual(api.history("a"), [{"who": "user", "text": "你好"}, {"who": "npc", "text": "嗯。"}])

    def test_busy_session_is_rejected_with_429(self):
        self.patches.enter_context(patch.object(api, "gate", RejectingGate(QueueFull("a"))))
        response = self.client.post("/chat", json={"session_id": "a", "message": "你好"})
        self.assertEqual(response.status_code, 429)
        detail = response.json()["detail"]
        self.assertEqual(detail["code"], "busy")
        self.assertEqual(self.runs.get(detail["run_id"])["status"], "busy")

    def test_queue_timeout_is_rejected_with_503(self):
        self.patches.enter_context(patch.object(api, "gate", RejectingGate(QueueTimeout("a"))))
        response = self.client.post("/chat", json={"session_id": "a", "message": "你好"})
        self.assertEqual(response.status_code, 503)
        detail = response.json()["detail"]
        self.assertEqual(detail["code"], "queue_timeout")
        self.assertEqual(self.runs.get(detail["run_id"])["status"], "queue_timeout")

    def test_stream_failure_is_kept_for_lookup_without_dialogue_text(self):
        self.bind_browser("a", 1)
        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"reply_done": "听见了。"}
                raise RuntimeError("boom")
        with patch.object(api, "graph_stream", FakeGraph()), self.assertLogs("app.api", level="ERROR"):
            response = self.client.post("/chat/stream", json={"session_id": "a", "message": "机密内容"})
        run_id = response.headers["x-run-id"]
        record = self.client.get(f"/harness/runs/{run_id}").json()
        self.assertEqual(record["status"], "save_failed")
        self.assertEqual(record["error"].split(":", 1)[0], "RuntimeError")
        self.assertNotIn("机密内容", json.dumps(record, ensure_ascii=False))
        self.assertEqual(self.client.get("/harness/runs").json()[0]["run_id"], run_id)

    def test_harness_api_can_be_disabled(self):
        self.patches.enter_context(patch.object(api, "HARNESS_API", False))
        self.assertEqual(self.client.get("/harness/runs").status_code, 404)
        self.assertEqual(self.client.get("/harness/runs/whatever").status_code, 404)

    def test_unknown_run_id_is_404(self):
        self.assertEqual(self.client.get("/harness/runs/nope").status_code, 404)

    def test_frontend_files_are_served(self):
        for path, content_type in (("/", "text/html"), ("/static/style.css", "text/css"),
                                   ("/static/app.js", "javascript")):
            with self.subTest(path=path):
                result = self.client.get(path)
                self.assertEqual(result.status_code, 200)
                self.assertIn(content_type, result.headers["content-type"])


    def test_global_run_lookup_does_not_expose_session_credentials(self):
        run = api.new_run("secret-session", "stream", player_id=1)
        run.fail(RuntimeError("private detail"))
        self.runs.add(run)
        for payload in (self.client.get("/harness/runs").json()[0],
                        self.client.get(f"/harness/runs/{run.run_id}").json()):
            self.assertNotIn("session_id", payload)
            self.assertNotIn("player_id", payload)
            self.assertEqual(payload["error"], "RuntimeError")

    def test_perceive_resets_previous_checkpoint_tool_context_and_usage(self):
        from app.agent import graph as graph_module
        state = {"player_id": 1, "user_message": "现在呢", "ablation": {"architecture": "naive"},
                 "history": "", "tool_result": "旧的秘密事实", "llm_ms": 9000, "llm_tokens": 999}
        world = {"trust": 0, "affection": 0, "quests": [], "inventory": []}
        with patch.object(graph_module, "get_world_state", return_value=world), \
                patch.object(graph_module, "search_lore", return_value=[]):
            updated = graph_module.perceive(state)
        context = graph_module.build_context({**state, **updated})
        self.assertNotIn("旧的秘密事实", context)
        self.assertEqual(updated["llm_ms"], 0)
        self.assertEqual(updated["llm_tokens"], 0)

    def test_web_and_eval_rank_the_same_memories_from_the_same_input(self):
        from app.agent import graph as graph_module
        from app.memory import vectorstore
        from app.world.models import use_world_engine
        from scripts import eval_runner

        observed = []
        query = "我上次答应了什么？"
        original_setup = eval_runner.apply_setup

        def populate_memories(engine):
            with Session(engine) as session:
                for i in range(7):
                    memory = Memory(user_id="1", key=f"promise_{i}", kind="semantic",
                                    content_raw=f"第{i}个约定")
                    session.add(memory)
                session.commit()
                for memory in session.scalars(select(Memory)).all():
                    vectorstore.index_memory(memory)

        def embed(text):
            if text == query:
                return [0.0, 0.0]
            return [float(text[1]), 0.0]

        def decide(state):
            keys = [line.split("：", 1)[0].removeprefix("· ")
                    for line in state["memories_text"].splitlines()]
            observed.append((state["ablation"], keys))
            return {"tool_call": None}

        def index_count(engine):
            with Session(engine) as session:
                return session.scalar(select(func.count()).select_from(MemoryIndex))

        def setup_eval(setup):
            original_setup(setup)
            from app.world.models import get_engine
            engine = get_engine()
            self.assertIsNot(engine, self.engine)
            self.assertEqual(index_count(engine), 0)
            populate_memories(engine)

        def verify_scene(scene):
            from app.world.models import get_engine
            self.assertEqual(index_count(get_engine()), 7)
            return True, "场景结束时仍能读取本场景的记忆"

        with patch.object(vectorstore, "get_embedding", side_effect=embed), \
                patch.object(vectorstore.chromadb, "PersistentClient",
                             side_effect=AssertionError("评测不应访问网页的玩家索引")), \
                patch.object(graph_module, "search_lore", return_value=[]), \
                patch.object(graph_module, "decide", side_effect=decide), \
                patch.object(graph_module, "respond", return_value={"npc_reply": "听见了。"}), \
                patch.object(graph_module, "reflect", return_value={}):
            web_graph = graph_module.build_graph(use_checkpoint=False)
            with use_world_engine(self.engine), \
                    patch.object(api, "graph_stream", web_graph), patch.object(api, "graph", web_graph):
                populate_memories(self.engine)
                for endpoint, session_id in (("/chat", "text"), ("/chat/stream", "stream")):
                    self.bind_browser(session_id, 1)
                    payload = {"session_id": session_id, "message": query}
                    self.assertEqual(self.client.post(endpoint, json=payload).status_code, 200)

                scene = {"id": "parity", "messages": [query], "assert_": verify_scene}
                with patch.object(eval_runner, "apply_setup", side_effect=setup_eval):
                    self.assertTrue(eval_runner.run_once(scene)[0])
                    self.assertTrue(eval_runner.run_once(scene, eval_runner.ABLATION_GRID["full"])[0])
                self.assertEqual(index_count(self.engine), 7)

        expected_keys = [f"promise_{i}" for i in range(5)]
        self.assertEqual(len(observed), 4)
        self.assertEqual([keys for _, keys in observed], [expected_keys] * 4)
        self.assertEqual([config["memory_source"] for config, _ in observed], ["retrieve"] * 4)
        self.assertTrue(all(config == observed[0][0] for config, _ in observed))

    def test_unindexed_legacy_memories_fall_back_to_recent_active_records(self):
        from app.memory import vectorstore
        from app.world.models import use_world_engine

        with Session(self.engine) as session:
            session.add_all([
                Memory(user_id="1", key="first", kind="semantic", content_raw="较早的记忆"),
                Memory(user_id="1", key="second", kind="semantic", content_raw="最近的记忆"),
                Memory(user_id="1", key="inactive", kind="semantic", content_raw="旧版本", is_active=False),
                Memory(user_id="2", key="other", kind="semantic", content_raw="别人的记忆"),
            ])
            session.commit()

        with use_world_engine(self.engine), \
                patch.object(vectorstore, "get_embedding", return_value=[0.0, 0.0]):
            memories = vectorstore.retrieve("约定", "1", k=1)
        self.assertEqual([memory.key for memory in memories], ["second"])

    def test_stream_records_first_token_reply_and_save_timings(self):
        self.bind_browser("a", 1)

        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"token": "听见了。"}
                yield {"reply_done": "听见了。"}

        with patch.object(api, "graph_stream", FakeGraph()):
            response = self.client.post("/chat/stream", json={"session_id": "a", "message": "你好"})
        self.assertEqual(response.status_code, 200)
        record = self.runs.get(response.headers["x-run-id"])
        self.assertEqual(record["status"], "ok")
        self.assertGreaterEqual(record["first_token_ms"], 0)
        self.assertGreaterEqual(record["reply_ms"], record["first_token_ms"])
        self.assertGreaterEqual(record["save_ms"], 0)

    def test_missing_reply_event_does_not_fabricate_phase_timings(self):
        self.bind_browser("a", 1)

        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"token": "听见了。"}

        with patch.object(api, "graph_stream", FakeGraph()):
            response = self.client.post("/chat/stream", json={"session_id": "a", "message": "你好"})
        record = self.runs.get(response.headers["x-run-id"])
        self.assertEqual(record["status"], "ok")
        self.assertIsNotNone(record["first_token_ms"])
        self.assertIsNone(record["reply_ms"])
        self.assertIsNone(record["save_ms"])


if __name__ == "__main__":
    unittest.main()
