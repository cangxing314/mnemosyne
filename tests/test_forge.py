"""工单报价的同句对照、确认事务、重试与存档隔离。"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

with patch("dotenv.load_dotenv", return_value=False), patch.dict(os.environ, {
    "MNEMOSYNE_API_KEY": "test-key", "MNEMOSYNE_BASE_URL": "https://example.invalid/v1",
}):
    from app import api
    from app.agent import graph

from app.agent.harness import RunRegistry, TurnGate
from app.memory.sources import record_player_turn
from app.world.forge import quote_work
from app.world.migrations import upgrade_database
from app.world.models import ForgeStock, use_world_engine
from app.world.sessions import open_save


CHANGE_ORDER = "上回的匕首先搁着。我今晚要用镰刀，二十铜以内就给我排上，别动给猎户留的铁。"


class ForgeTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.engine = create_engine("sqlite:///" + str(Path(directory) / "forge.db"))
        self.addCleanup(self.engine.dispose)
        upgrade_database(self.engine)
        self.enterContext(use_world_engine(self.engine))
        self.enterContext(patch.object(graph, "search_lore", return_value=[]))
        self.enterContext(patch.object(graph.client.chat.completions, "create", side_effect=self.model))
        self.enterContext(patch.object(api, "graph", graph.build_graph(use_checkpoint=False)))
        self.enterContext(patch.object(api, "gate", TurnGate(wait_timeout=2)))
        self.enterContext(patch.object(api, "runs", RunRegistry(path=None)))
        self.http = self.enterContext(TestClient(api.app))

    def model(self, **options):
        prompt = options["messages"][-1]["content"]
        calls = []
        if "tools" in options:
            forge = prompt.split("【工单与铁料】\n", 1)[1].split("\n\n", 1)[0]
            self.assertIn("tool_quote_forge_order", [tool["function"]["name"] for tool in options["tools"]])
            old_order = json.loads(forge)["orders"][0]
            arguments = {"work_key": "sickle", "quote": CHANGE_ORDER, "due_day": 0, "max_copper": 20,
                         "pause_order_id": old_order["id"]}
            calls = [SimpleNamespace(function=SimpleNamespace(name="tool_quote_forge_order",
                                                               arguments=json.dumps(arguments, ensure_ascii=False)))]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=calls, content="[]"))], usage=None)

    def demo(self, token, preset):
        response = self.http.post("/session/forge-demo", json={"session_id": token, "preset": preset})
        self.assertEqual(response.status_code, 200, response.text)

    def state(self, token):
        response = self.http.get("/session/forge", params={"session_id": token})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def speak(self, token, request="request"):
        response = self.http.post("/chat", json={"session_id": token, "request_id": request, "message": CHANGE_ORDER})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["reply"]

    def confirm(self, token, quote_id, request_id):
        response = self.http.post("/session/forge-confirm",
                                  json={"session_id": token, "quote_id": quote_id, "request_id": request_id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_same_request_depends_on_unreserved_stock_and_player_confirmation(self):
        self.demo("spare", "spare")
        self.demo("reserved", "reserved_only")
        initial = self.state("spare")
        blocked = self.state("reserved")
        self.assertEqual((initial["available_iron"], blocked["available_iron"]), (1, 0))

        self.assertIn("今日能交", self.speak("spare"))
        waiting = self.state("spare")
        self.assertEqual(waiting["orders"], initial["orders"])
        self.assertEqual(waiting["available_iron"], initial["available_iron"])
        quote = waiting["pending_quote"]
        self.assertEqual((quote["name"], quote["price"], quote["max_copper"], quote["delivery_day"]),
                         ("修镰刀", 12, 20, 0))
        self.assertEqual(quote["pause_order"]["id"], initial["orders"][0]["id"])
        self.assertEqual(quote["source_quote"], CHANGE_ORDER)

        self.assertIn("猎户留的不能动", self.speak("reserved"))
        self.assertEqual(self.state("reserved"), blocked)
        self.assertEqual(self.confirm("reserved", quote["quote_id"], "other")["code"], "forge_quote_inactive")

        another = self.http.post("/session/followup", json={"session_id": "spare"}).json()["session_id"]
        self.assertEqual(self.state(another)["pending_quote"], quote)
        confirmed = self.confirm(another, quote["quote_id"], "confirm")
        self.assertEqual(confirmed["code"], "forge_confirmed")
        self.assertEqual(self.confirm("spare", quote["quote_id"], "confirm"), confirmed)
        self.assertEqual(self.confirm("spare", quote["quote_id"], "different-key")["code"], "forge_already_confirmed")
        finished = self.state("spare")
        self.assertEqual((finished["available_iron"], finished["reserved_iron"]), (0, 1))
        self.assertIsNone(finished["pending_quote"])
        self.assertEqual([(order["work_key"], order["status"]) for order in finished["orders"]],
                         [("dagger", "paused"), ("sickle", "queued")])
        self.assertEqual(finished, self.state(another))
        self.assertEqual(self.state("reserved"), blocked)

    def test_confirm_rejects_a_success_result_without_a_matching_receipt(self):
        self.demo("shop", "spare")
        self.speak("shop")
        before = self.state("shop")
        quote_id = before["pending_quote"]["quote_id"]
        bogus = {"ok": True, "code": "forge_confirmed", "action_id": "ghost:forge"}
        with patch.object(api, "confirm_work", return_value=bogus):
            self.assertEqual(self.confirm("shop", quote_id, "ghost")["code"], "receipt_unconfirmed")
        self.assertEqual(self.state("shop"), before)

    def test_invalid_tool_arguments_do_not_create_a_quote(self):
        self.demo("shop", "spare")
        before = self.state("shop")
        call = SimpleNamespace(function=SimpleNamespace(name="tool_quote_forge_order", arguments='{"due_day": -1}'))
        model_response = SimpleNamespace(choices=[
            SimpleNamespace(message=SimpleNamespace(tool_calls=[call], content="[]")),
        ], usage=None)
        with patch.object(graph.client.chat.completions, "create", return_value=model_response):
            self.assertIn("这事还没办", self.speak("shop"))
        trace = self.http.get("/session/decisions", params={
            "session_id": "shop", "request_id": "request",
        }).json()[0]
        self.assertEqual(trace["steps"][0]["code"], "invalid_tool_arguments")
        self.assertEqual(self.state("shop"), before)

    def test_budget_slots_source_and_quote_revalidation(self):
        self.demo("shop", "spare")
        player = open_save("shop")
        order_id = self.state("shop")["orders"][0]["id"]
        initial = self.state("shop")
        source = record_player_turn(player, "line", CHANGE_ORDER, 0, None)
        test_cases = [
            ("forged", "这不是我说过的话", 20, order_id, "forge_invalid_quote"),
            ("budget", CHANGE_ORDER, 10, order_id, "forge_over_budget"),
            ("slot", CHANGE_ORDER, 20, None, "forge_no_slot"),
            ("unknown-order", CHANGE_ORDER, 20, order_id + 1000, "forge_unknown_order"),
        ]
        for action, text, budget, pause, expected in test_cases:
            with self.subTest(action=action):
                failed = quote_work(player, action, source, work_key="sickle", quote=text,
                                    max_copper=budget, due_day=0, pause_order_id=pause)
                self.assertEqual(failed["code"], expected)
                self.assertEqual(self.state("shop"), initial)

        self.speak("shop")
        quote = self.state("shop")["pending_quote"]
        with Session(self.engine) as db, db.begin():
            db.get(ForgeStock, player).available_iron = 0
        self.assertEqual(self.confirm("shop", quote["quote_id"], "stale")["code"], "forge_quote_changed")
        final = self.state("shop")
        self.assertIsNone(final["pending_quote"])
        self.assertEqual(final["orders"], initial["orders"])
        self.assertEqual((final["available_iron"], final["reserved_iron"]), (0, 1))
