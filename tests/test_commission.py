"""铜牌委托、动作幂等和请求恢复。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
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
from app.voice import forge_transcript
from app.world.actions import ActionConflict
from app.world.commission import ACTION, REPLIES, mark_voice_withdrawal, process_commission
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

    def test_voice_homophone_correction_only_covers_the_complete_pendant_command(self):
        self.assertEqual(forge_transcript("把铜拍给我。"), "把铜牌给我。")
        self.assertEqual(forge_transcript("别把铜拍给我。"), "别把铜拍给我。")
        self.assertEqual(forge_transcript("听说他拿着铜拍去了王都。"), "听说他拿着铜拍去了王都。")

    def test_voice_withdrawal_while_acceptance_is_pending(self):
        self.apply("offer", TRAVEL)
        graph = build_graph(use_checkpoint=False)
        self.enterContext(patch.object(api, "graph_stream", graph))
        self.enterContext(patch.object(api, "gate", TurnGate(wait_timeout=2)))
        self.enterContext(patch.object(api, "runs", RunRegistry(path=None)))

        async def check():
            async with AsyncClient(transport=ASGITransport(app=api.app),
                                   base_url="http://testserver") as client:
                acceptance = asyncio.create_task(client.post("/chat/stream", json={
                    "session_id": "player-a", "request_id": "voice-accept",
                    "voice": True, "message": ACCEPT,
                }))
                async with asyncio.timeout(2):
                    while (self.save_id, "voice-accept") not in api.voice_acceptances:
                        await asyncio.sleep(0.01)
                self.assertEqual(self.snapshot(), (2, "npc"))
                rejected = await client.post("/voice/withdraw", json={
                    "session_id": "player-a", "target_request_id": "voice-accept", "message": "还在吗",
                })
                self.assertEqual(rejected.json()["code"], "not_a_withdrawal")
                marked = await client.post("/voice/withdraw", json={
                    "session_id": "player-a", "target_request_id": "voice-accept", "message": WITHDRAW,
                })
                self.assertEqual(marked.json()["code"], "withdrawal_recorded")
                reply = await acceptance
                self.assertIn("event: action_pending", reply.text)
                self.assertIn(REPLIES["withdrawn"], reply.text)
                self.assertEqual(self.snapshot(), (2, "npc"))
                self.assertEqual(self.apply("voice-accept", ACCEPT)["code"], "withdrawn")

        asyncio.run(check())

    def test_voice_withdrawal_cannot_reverse_a_committed_delivery(self):
        self.apply("offer", TRAVEL)
        first = self.apply("already-issued", ACCEPT)
        self.assertEqual(first["code"], "delivered")
        self.assertEqual(mark_voice_withdrawal(self.save_id, "already-issued")["code"], "already_submitted")
        self.assertEqual(self.apply("voice-withdraw-next", WITHDRAW)["code"], "withdraw_after_delivery")
        self.assertEqual(self.snapshot(), (3, f"player:{self.save_id}"))
        self.assertEqual(self.apply("already-issued", ACCEPT), first)
        with Session(self.engine) as session:
            receipts = session.scalars(select(ActionReceipt).where(ActionReceipt.save_id == self.save_id))
            self.assertEqual(sum(row.result["code"] == "delivered" for row in receipts), 1)

    def test_failure_writing_receipt_rolls_back_delivery(self):
        self.apply("offer", TRAVEL)

        def fail_delivery_receipt(session, _context, _instances):
            if any(isinstance(row, ActionReceipt) and row.name == ACTION and row.result.get("code") == "delivered"
                   for row in session.new):
                raise RuntimeError("receipt insert failed")

        compiled = build_graph(use_checkpoint=False)
        self.enterContext(patch.object(api, "graph_stream", compiled))
        self.enterContext(patch.object(api, "gate", TurnGate(wait_timeout=2)))
        self.enterContext(patch.object(api, "runs", RunRegistry(path=None)))
        client = self.enterContext(TestClient(api.app))
        payload = {"session_id": "player-a", "request_id": "accept", "message": ACCEPT}
        event.listen(Session, "before_flush", fail_delivery_receipt)
        try:
            with self.assertLogs("app.api") as errors:
                failed = client.post("/chat/stream", json=payload)
        finally:
            event.remove(Session, "before_flush", fail_delivery_receipt)

        self.assertIn("receipt insert failed", "\n".join(errors.output))
        self.assertIn("event: error", failed.text)
        self.assertNotIn("event: reply_done", failed.text)
        self.assertNotIn(REPLIES["delivered"], failed.text)
        self.assertEqual(self.snapshot(), (2, "npc"))
        recovered = client.post("/chat/stream", json=payload)
        self.assertIn(REPLIES["delivered"], recovered.text)
        self.assertEqual(self.snapshot(), (3, f"player:{self.save_id}"))
        actions = client.get("/session/actions", params={"session_id": "player-a"}).json()
        self.assertEqual(sum(row["name"] == ACTION and row["result"]["code"] == "delivered" for row in actions), 1)
        trace = client.get("/session/decisions", params={
            "session_id": "player-a", "request_id": "accept",
        }).json()
        self.assertTrue(trace[0]["steps"][0]["receipt_verified"])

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
