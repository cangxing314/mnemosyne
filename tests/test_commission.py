"""铜牌委托、动作幂等和请求恢复。"""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

with patch("dotenv.load_dotenv", return_value=False), patch.dict(os.environ, {
    "MNEMOSYNE_API_KEY": "test-key",
    "MNEMOSYNE_BASE_URL": "https://example.invalid/v1",
}):
    from app import api
    from app.agent.graph import build_graph

from app.agent.harness import RunRegistry, TurnGate
from app.world.actions import ActionConflict
from app.world.commission import ACTION, REPLIES, process_commission
from app.world.migrations import upgrade_database
from app.world.models import ActionReceipt, use_world_engine
from app.world.sessions import open_save
from app.world.state import get_world_state, transfer_item, update_quest, update_relationship

TRAVEL = "我过阵子要去王都送货"
ACCEPT = "行，替你留意，我把牌子带上"
WITHDRAW = "等等，先别给我"


class CommissionTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.engine = create_engine("sqlite:///" + str(Path(directory) / "world.db"))
        self.addCleanup(self.engine.dispose)
        upgrade_database(self.engine)
        self.enterContext(use_world_engine(self.engine))
        self.save_id = self.ready_save("player-a")

    def ready_save(self, browser_token):
        save_id = open_save(browser_token)
        update_quest(save_id, "有人在邻镇见过阿福")
        update_quest(save_id, "路标指向王都")
        return save_id

    def apply(self, request_id, message):
        with use_world_engine(self.engine):
            return process_commission(self.save_id, request_id, message)

    def snapshot(self):
        world = get_world_state(self.save_id)
        pendant = next(item for item in world["inventory"] if item["item_key"] == "apprentice_pendant")
        return world["quests"][0]["stage"], pendant["holder"]

    def test_commission_does_not_transfer_without_acceptance(self):
        offered = self.apply("offer", TRAVEL)
        self.assertEqual(offered["code"], "offered")
        self.assertEqual(self.snapshot(), (2, "npc"))
        self.assertIsNone(self.apply("unrelated-agreement", "好"))
        refused = transfer_item(self.save_id, "apprentice_pendant", "give", action_id="general-give")
        self.assertEqual(refused["code"], "commission_required")
        self.assertEqual(self.snapshot(), (2, "npc"))

    def test_commission_receipt_is_stable_and_scoped(self):
        self.apply("offer", TRAVEL)
        first = self.apply("accept", ACCEPT)
        self.assertEqual(first["code"], "delivered")
        self.assertEqual(self.snapshot(), (3, f"player:{self.save_id}"))
        self.assertEqual(self.apply("accept", ACCEPT), first)
        with self.assertRaises(ActionConflict):
            self.apply("accept", "聊聊别的")
        second_id = self.ready_save("player-b")
        process_commission(second_id, "offer", TRAVEL)
        second = process_commission(second_id, "accept", ACCEPT)
        self.assertEqual(second["holder"], f"player:{second_id}")

    def test_commission_withdrawal_checks_commit_order(self):
        self.apply("offer", TRAVEL)
        self.assertEqual(self.apply("withdraw-first", WITHDRAW)["code"], "withdrawn")
        self.assertEqual(self.apply("stale-accept", ACCEPT)["code"], "no_offer")
        self.assertEqual(self.snapshot(), (2, "npc"))
        self.apply("offer-again", TRAVEL)
        delivered = self.apply("accept-again", ACCEPT)
        self.assertEqual(delivered["code"], "delivered")
        self.assertEqual(self.apply("withdraw-later", WITHDRAW)["holder"], f"player:{self.save_id}")
        self.assertEqual(self.apply("return", "铜牌还你")["code"], "returned")
        self.assertEqual(self.snapshot(), (3, "npc"))
        self.assertEqual(self.apply("accept-again", ACCEPT), delivered)
        self.assertEqual(self.apply("new-accept", ACCEPT)["code"], "already_returned")

    def test_failure_writing_receipt_rolls_back_delivery(self):
        self.apply("offer", TRAVEL)

        def fail_delivery_receipt(session, _context, _instances):
            if any(isinstance(row, ActionReceipt) and row.result["code"] == "delivered"
                   for row in session.new):
                raise RuntimeError("receipt insert failed")

        event.listen(Session, "before_flush", fail_delivery_receipt)
        try:
            with self.assertRaisesRegex(RuntimeError, "receipt insert failed"):
                self.apply("accept", ACCEPT)
        finally:
            event.remove(Session, "before_flush", fail_delivery_receipt)
        self.assertEqual(self.snapshot(), (2, "npc"))
        self.assertEqual(self.apply("accept", ACCEPT)["code"], "delivered")

    def test_two_concurrent_requests_deliver_one_pendant(self):
        self.apply("offer", TRAVEL)
        with ThreadPoolExecutor(max_workers=2) as workers:
            calls = [workers.submit(self.apply, request_id, ACCEPT) for request_id in ("accept-a", "accept-b")]
            results = [future.result(timeout=10)["code"] for future in calls]
        self.assertCountEqual(results, ["delivered", "already_delivered"])
        self.assertEqual(self.snapshot(), (3, f"player:{self.save_id}"))

    def test_other_write_actions_return_original_result_and_reject_changed_arguments(self):
        first = update_relationship(self.save_id, 2, "送信", action_id="trust-1")
        self.assertEqual(update_relationship(self.save_id, 2, "送信", action_id="trust-1"), first)
        self.assertEqual(get_world_state(self.save_id)["trust"], 2)
        with self.assertRaises(ActionConflict):
            update_quest(self.save_id, "同键另一动作", action_id="trust-1")
        original = update_quest(self.save_id, "孙六的消息", action_id="clue-1")
        self.assertEqual(update_quest(self.save_id, "孙六的消息", action_id="clue-1"), original)
        with self.assertRaises(ActionConflict):
            update_quest(self.save_id, "换了参数", action_id="clue-1")

    def test_retry_after_commit_without_reply_recovers_over_web(self):
        graph = build_graph(use_checkpoint=False)
        self.enterContext(patch.object(api, "graph", graph))
        self.enterContext(patch.object(api, "graph_stream", graph))
        self.enterContext(patch.object(api, "gate", TurnGate(wait_timeout=2)))
        self.enterContext(patch.object(api, "runs", RunRegistry(path=None)))
        client = self.enterContext(TestClient(api.app))
        data = {"session_id": "player-a", "request_id": "offer", "message": TRAVEL}
        self.assertEqual(client.post("/chat", json=data).json()["reply"], REPLIES["offered"])
        data.update(request_id="accept", message=ACCEPT)
        with patch.object(api, "save_reply", side_effect=RuntimeError("response interrupted")), self.assertLogs("app.api"):
            self.assertEqual(client.post("/chat", json=data).status_code, 502)
        self.assertEqual(self.snapshot(), (3, f"player:{self.save_id}"))
        self.assertEqual(client.post("/chat", json={**data, "message": "别的话"}).status_code, 409)

        recovery = client.post("/chat/stream", json=data)
        self.assertIn(REPLIES["delivered"], recovery.text)
        replay = client.post("/chat/stream", json=data)
        self.assertIn('"replayed": true', replay.text)
        self.assertEqual(len(client.get("/history", params={"session_id": "player-a"}).json()), 4)
        receipts = client.get("/session/actions", params={"session_id": "player-a"}).json()
        self.assertEqual(sum(row["name"] == ACTION and row["result"]["code"] == "delivered"
                             for row in receipts), 1)
        self.assertEqual(client.get("/session/actions", params={"session_id": "unknown"}).json(), [])
