"""界面状态接口与流式传输的离线测试。"""

import json
import os
import socket
import unittest
from contextlib import ExitStack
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

from app.memory.models import Memory
from app.world.models import Base, InventoryItem, Player, Relationship, TurnLog

socket_connect = socket.socket.connect


def local_connect(sock, address):
    # Windows 的事件循环会用回环 socket 做线程唤醒。
    if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
        return socket_connect(sock, address)
    raise AssertionError("测试不允许访问外网")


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

    def test_frontend_files_are_served(self):
        for path, content_type in (("/", "text/html"), ("/static/style.css", "text/css"),
                                   ("/static/app.js", "javascript")):
            with self.subTest(path=path):
                result = self.client.get(path)
                self.assertEqual(result.status_code, 200)
                self.assertIn(content_type, result.headers["content-type"])


if __name__ == "__main__":
    unittest.main()
