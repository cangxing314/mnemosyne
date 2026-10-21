"""界面状态接口与流式传输的离线测试。"""

import json
import os
import socket
import unittest
from contextlib import ExitStack, asynccontextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

with patch("dotenv.load_dotenv", return_value=False), patch.dict(os.environ, {
    "MNEMOSYNE_API_KEY": "test-key",
    "MNEMOSYNE_BASE_URL": "https://example.invalid/v1",
}):
    with patch("app.agent.graph.build_graph"):
        from app import api

from app.agent.harness import QueueFull, QueueTimeout, RunRegistry, TurnGate
from app.memory.models import Memory
from app.world.models import Base, InventoryItem, Player, Relationship, TurnLog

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
        self.db = self.patches.enter_context(patch("app.api.get_engine", return_value=self.engine))
        self.patches.enter_context(patch.dict(api.sessions, {}, clear=True))
        self.gate = self.patches.enter_context(patch.object(
            api, "gate", TurnGate(max_concurrency=4, per_session=2, wait_timeout=5)))
        self.runs = self.patches.enter_context(patch.object(
            api, "runs", RunRegistry(capacity=50, path=None)))
        self.client = TestClient(api.app)
        self.addCleanup(self.client.close)
        with Session(self.engine) as session:
            session.add_all([Player(id=1, name="甲"), Player(id=2, name="乙")])
            session.commit()

    def test_new_visitor_does_not_create_player_or_read_database(self):
        result = self.client.get("/session/state", params={"session_id": "new"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {"started": False, "turns": 0, "trust": 0, "memories": [], "items": []})
        self.db.assert_not_called()

    def test_state_only_contains_current_players_active_data(self):
        api.sessions["a"] = {"player_id": 1, "history": []}
        with Session(self.engine) as session:
            session.add_all([
                Relationship(player_id=1, trust=3), Relationship(player_id=2, trust=-2),
                Memory(user_id="1", key="name", kind="semantic", content_raw="玩家叫林风"),
                Memory(user_id="1", key="old", kind="semantic", content_raw="旧事实", is_active=False),
                Memory(user_id="1", key="summary", kind="summary", content_raw="摘要"),
                Memory(user_id="2", key="name", kind="semantic", content_raw="另一个玩家"),
                InventoryItem(item_key="token", item_name="铜牌", holder="player:1", quantity=1),
                InventoryItem(item_key="other", item_name="别人的物品", holder="player:2"),
                InventoryItem(item_key="stock", item_name="铺里的匕首", holder="npc"),
                TurnLog(player_id=1, turn=0, user_message="你好", npc_reply="嗯", trust_delta=0),
                TurnLog(player_id=2, turn=0, user_message="你好", npc_reply="嗯", trust_delta=0),
            ])
            session.commit()
        result = self.client.get("/session/state", params={"session_id": "a"}).json()
        self.assertEqual(result, {
            "started": True, "turns": 1, "trust": 3,
            "memories": [{"key": "name", "kind": "semantic", "text": "玩家叫林风"}],
            "items": [{"name": "铜牌", "quantity": 1}],
        })

    def test_stream_preserves_newlines_and_unicode(self):
        api.sessions["a"] = {"player_id": 1, "history": []}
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
        self.assertEqual(api.sessions["a"]["history"], ["玩家：你好", "老陈：第一句\n\n第二句。锤子没停。"])

    def test_stream_failure_is_reported_without_marking_complete(self):
        api.sessions["a"] = {"player_id": 1, "history": []}
        class FakeGraph:
            async def astream(self, *args, **kwargs):
                yield {"token": "还没说完"}
                raise RuntimeError("internal details")
        with patch.object(api, "graph_stream", FakeGraph()), self.assertLogs("app.api", level="ERROR"):
            response = self.client.post("/chat/stream", json={"session_id": "a", "message": "你好"})
        self.assertIn("event: error", response.text)
        self.assertNotIn("[DONE]", response.text)
        self.assertNotIn("internal details", response.text)
        self.assertEqual(api.sessions["a"]["history"], [])

    def test_chat_returns_run_id_and_records_ok(self):
        api.sessions["a"] = {"player_id": 1, "history": []}
        with patch.object(api.graph, "invoke", return_value={"npc_reply": "嗯。"}):
            response = self.client.post("/chat", json={"session_id": "a", "message": "你好"})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["reply"], "嗯。")
        record = self.runs.get(payload["run_id"])
        self.assertEqual(record["status"], "ok")
        self.assertEqual(record["mode"], "chat")
        self.assertEqual(api.sessions["a"]["history"], ["玩家：你好", "老陈：嗯。"])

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
        api.sessions["a"] = {"player_id": 1, "history": []}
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
