"""用普通对话入口检验证据决策、纠正和核对失败。"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine

with patch("dotenv.load_dotenv", return_value=False), patch.dict(os.environ, {
    "MNEMOSYNE_API_KEY": "test-key", "MNEMOSYNE_BASE_URL": "https://example.invalid/v1",
}):
    from app import api
    from app.agent import graph

from app.agent.harness import RunRegistry, TurnGate
from app.memory.sources import record_player_turn
from app.memory.store import save_facts
from app.world.migrations import upgrade_database
from app.world.models import use_world_engine
from app.world.sessions import open_save

RUMOR = "有人说阿福在邻镇跟着一个披黑斗篷的人"
REPEATED_RUMOR = "听说阿福在邻镇和穿黑斗篷的人走在一块儿"
WITNESS = "我亲眼见到阿福跟着货车往王都走，他在你铺里给我打过匕首，我认得他"
CORRECTION = "刚才那个往王都走的人我认错了"
ASK = "把铜牌给我"
SEND = "矿石先算了，我改帮你把信送给孙六"


def tool_choice(name, **args):
    return SimpleNamespace(function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)))


class InvestigationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        engine = create_engine("sqlite:///" + str(Path(directory) / "investigation.db"))
        self.addCleanup(engine.dispose)
        upgrade_database(engine)
        self.enterContext(use_world_engine(engine))
        self.selection = lambda _prompt, _message: []
        self.investigation_mode = "semantic"
        self.enterContext(patch.object(api, "new_turn_state", side_effect=self.turn_state))
        self.enterContext(patch.object(graph, "search_lore", return_value=[]))
        self.enterContext(patch.object(graph, "_maybe_summarize"))
        self.enterContext(patch.object(graph.client.chat.completions, "create", side_effect=self.model))
        compiled = graph.build_graph(use_checkpoint=False)
        self.enterContext(patch.object(api, "graph", compiled))
        self.enterContext(patch.object(api, "gate", TurnGate(wait_timeout=2)))
        self.enterContext(patch.object(api, "runs", RunRegistry(path=None)))
        self.http = self.enterContext(TestClient(api.app))

    def turn_state(self, *args, **kwargs):
        return graph.new_turn_state(*args, ablation={"investigation": self.investigation_mode}, **kwargs)

    def model(self, **options):
        prompt = options["messages"][-1]["content"]
        calls = self.selection(prompt, prompt.split("【玩家本轮的话】\n")[-1]) if "tools" in options else []
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(tool_calls=calls, content="[]"),
        )], usage=None)

    def call(self, token, request_id, message):
        result = self.http.post("/chat", json={"session_id": token, "request_id": request_id, "message": message})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["reply"]

    def investigation(self, token):
        return self.http.get("/session/investigation", params={"session_id": token}).json()

    def decision(self, token, request_id):
        rows = self.http.get("/session/decisions", params={"session_id": token, "request_id": request_id}).json()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def promise(self, token, round_no, message, fact):
        save_id = open_save(token)
        source = record_player_turn(save_id, f"{token}-source-{round_no}", message, round_no, None)
        save_facts(save_id, source, [
            {"key": "promise", "kind": "commitment", "content_raw": fact, "source_quote": message},
        ])
        rows = self.http.get("/session/memory", params={"session_id": token}).json()["memories"]
        return next(row for row in rows if row["active"] and row["key"] == "promise")

    def test_first_visit_guides_a_new_player_to_the_pendant_without_model_routing(self):
        token = "new-traveler"
        self.assertFalse(self.investigation(token)["introduced"])
        with patch.object(graph.client.chat.completions, "create", side_effect=AssertionError("unexpected model call")):
            opening = self.call(token, "gloves", "小号皮护手卖不卖")
            self.assertIn("我徒弟阿福", opening)
            self.assertTrue(self.investigation(token)["introduced"])
            self.assertFalse(self.investigation("another-traveler")["introduced"])

            self.assertIn("街口找货郎孙六", self.call(token, "promise", "我愿意替你给货郎孙六送信。"))
            self.assertTrue(self.investigation(token)["can_deliver"])
            self.assertIn("还没见到", self.call(token, "early", "孙六的回信在这，你瞧一眼。"))
            self.assertEqual(self.investigation(token)["stage"], 0)
            for operation in ("deliver", "bring_back"):
                response = self.http.post("/session/afu-letter", json={"session_id": token, "operation": operation})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["ok"])

            self.assertIn("王都", self.call(token, "verify", "孙六的回信在这，你瞧一眼。"))
            self.assertEqual([step["code"] for step in self.decision(token, "verify")["steps"]],
                             ["letter_verified", "offered"])
            self.assertIn("铜牌给你了", self.call(token, "accept", "行，替你留意，我把牌子带上"))
            self.assertTrue(self.investigation(token)["has_pendant"])

    def test_mixed_freeform_evidence_and_correction_in_new_conversation(self):
        token = "mixed"
        encounter = "装车时我还跟阿福搭过两句话"
        hearsay = "去王都是孙六散场后才告诉我的"
        statement = f"{encounter}。{hearsay}。"
        reports = [
            {"quote": encounter, "kind": "eyewitness", "subject": "阿福"},
            {"quote": hearsay, "kind": "rumor", "subject": "阿福", "direction": "王都"},
        ]
        self.selection = lambda prompt, message: (
            [tool_choice("tool_interpret_clues", reports=reports)]
            if message == statement and "【本轮工具回执，按顺序】" not in prompt else []
        )
        self.assertIn("分开记", self.call(token, "evidence", statement))
        before = self.investigation(token)
        self.assertEqual(before["stage"], 1)
        witness, rumor = before["clues"]
        self.assertEqual([(entry["quote"], entry["kind"], entry["direction"]) for entry in before["clues"]],
                         [(encounter, "eyewitness", None), (hearsay, "rumor", "王都")])
        trace = self.decision(token, "evidence")["steps"][0]
        self.assertEqual(trace["clue_ids"], [witness["id"], rumor["id"]])

        next_chat = self.http.post("/session/followup", json={"session_id": token}).json()["session_id"]
        history = self.http.get("/history", params={"session_id": next_chat}).json()
        self.assertEqual(history, [])
        correction = "跟我搭话的是码头管事，我把两个人搞混了"

        def choose_correction(prompt, message):
            self.assertEqual(correction, message)
            if "【本轮工具回执，按顺序】" in prompt:
                return []
            self.assertIn(encounter, prompt.split("【有效任务线索】")[-1])
            return [tool_choice("tool_interpret_clues", withdrawals=[{"clue_id": witness["id"], "quote": correction}])]

        self.selection = choose_correction
        self.assertIn("划掉", self.call(next_chat, "correction", correction))
        after = self.investigation(token)
        self.assertEqual(after["stage"], 1)
        self.assertIsNotNone(after["clues"][0]["correction_event_id"])
        self.assertEqual(after["clues"][1], rumor)
        trace = self.decision(next_chat, "correction")["steps"][0]
        self.assertEqual(trace["retracted_clue_ids"], [witness["id"]])

        self.investigation_mode = "keywords"
        self.selection = lambda prompt, message: (
            [tool_choice("tool_update_quest", clue=message)] if "【本轮工具回执，按顺序】" not in prompt else []
        )
        self.call("keyword-baseline", "evidence", statement)
        legacy = self.investigation("keyword-baseline")
        self.assertEqual(len(legacy["clues"]), 0)

    def test_atomic_quote_and_direction_validation(self):
        token = "verify-mixed"
        true_quote = "装卸货物时我和阿福攀谈了两句"
        source_msg = f"{true_quote}，我不知道他要去哪。"
        cases = [
            ("forged", "这还真是孙六告诉我的", "rumor", None, "quote_not_in_player_turn"),
            ("overlap", "阿福攀谈了两句", "rumor", None, "overlapping_clues"),
            ("direction", "我不知道他要去哪", "uncertain", "王都", "direction_not_in_quote"),
        ]
        for request, bad_quote, kind, direction, code in cases:
            self.selection = lambda prompt, _message: (
                [] if "【本轮工具回执，按顺序】" in prompt else [tool_choice("tool_interpret_clues", reports=[
                    {"quote": true_quote, "kind": "eyewitness", "subject": "阿福"},
                    {"quote": bad_quote, "kind": kind, "subject": "阿福", "direction": direction},
                ])]
            )
            self.call(token, request, source_msg)
            self.assertEqual(self.investigation(token)["clues"], [])
            self.assertEqual(self.decision(token, request)["steps"][0]["code"], code)

        self.selection = lambda prompt, _message: (
            [] if "【本轮工具回执，按顺序】" in prompt else [tool_choice("tool_interpret_clues", reports=[
                {"quote": true_quote, "kind": "eyewitness", "subject": "阿福"},
            ])]
        )
        self.call(token, "real-quote", source_msg)
        clue = self.investigation(token)["clues"][0]
        correction = "那时候跟我说话的是管事，我搞混了"
        self.selection = lambda prompt, _message: (
            [] if "【本轮工具回执，按顺序】" in prompt else [tool_choice("tool_interpret_clues", withdrawals=[
                {"quote": correction, "clue_id": clue["id"]},
            ])]
        )
        self.assertIn("哪条", self.call("another-save", "wrong-clue", correction))
        self.assertEqual(self.investigation(token)["clues"], [clue])

    def test_same_request_uses_current_memory_evidence_or_real_delivery(self):
        self.investigation_mode = "keywords"
        before = self.promise("a", 0, "我给你带矿石", "玩家答应带矿石")
        self.selection = lambda prompt, message: (
            [tool_choice("tool_update_quest", clue=message)] if message == RUMOR and "clue_recorded" not in prompt else []
        )
        self.call("a", "rumor", RUMOR)
        self.assertIn("亲眼见过", self.call("a", "before", ASK))
        self.assertEqual(self.decision("a", "before")["outcome"], "no_direction")

        current = self.promise("a", 1, SEND, "玩家答应给孙六送信")
        def use_promise(prompt, message):
            self.assertEqual(message, ASK)
            self.assertIn("玩家答应给孙六送信", prompt)
            self.assertNotIn("玩家答应带矿石", prompt)
            if "remind_to_send" not in prompt:
                return [tool_choice("tool_followup_letter", memory_id=current["id"])]
            return []
        self.selection = use_promise
        response = self.call("a", "after", ASK)
        self.assertIn("先把信送到", response)
        self.assertEqual(self.investigation("a")["stage"], 1)
        trace = self.decision("a", "after")
        self.assertEqual(trace["outcome"], "remind_to_send")
        self.assertEqual(trace["steps"][-1]["memory_id"], current["id"])
        self.assertEqual(trace["steps"][-1]["memory_version"], 2)
        self.assertEqual(trace["steps"][-1]["memory_source_event_id"], current["source"]["event_id"])
        self.assertNotIn(before["id"], {entry["id"] for entry in trace["memory_candidates"]})

        self.selection = lambda prompt, message: (
            [tool_choice("tool_update_quest", clue=message)] if message == WITNESS and "clue_recorded" not in prompt else []
        )
        self.assertIn("王都", self.call("b", "witness", WITNESS))
        self.call("b", "offer", "我过阵子要去王都送货")
        self.assertIn("铜牌给你了", self.call("b", "take", ASK))
        self.call("c", "witness", WITNESS)
        self.call("c", "take-before", "我愿意替你找阿福")
        self.assertIn("已经在你包里", self.call("c", "ask-again", ASK))
        self.assertEqual(self.investigation("b")["stage"], 3)
        self.assertEqual(self.investigation("c")["stage"], 3)
        self.assertEqual(self.decision("b", "take")["outcome"], "delivered")
        self.assertEqual(self.decision("c", "ask-again")["outcome"], "already_delivered")

    def test_reply_does_not_claim_uncommitted_pendant_delivery(self):
        fragments = ["老陈从怀里摸出一块磨得发亮的铜牌", "递给你。"]
        chunks = [SimpleNamespace(content=fragment, usage_metadata=None) for fragment in fragments]
        with patch.object(graph, "ChatOpenAI") as model:
            model.return_value.stream.return_value = chunks
            reply = self.call("guard", "borrow", "那块牌子能借我一晚吗？")
        self.assertNotIn("递给你", reply)
        self.assertIn("先把阿福的消息说清楚", reply)
        self.assertEqual(self.investigation("guard")["stage"], 0)

    def test_neutral_stream_never_announces_uncommitted_actions(self):
        token = "neutral-stream"
        save_id = open_save(token)
        before = graph.get_world_state(save_id)
        fragments = [
            "“炉火旺着呢。铜牌已经", "递给你了。",
            "我把那条线索划掉了。", "你的镰刀已经排上了。”",
        ]
        with patch.object(api, "graph_stream", api.graph), patch.object(graph, "ChatOpenAI") as model:
            model.return_value.stream.return_value = [
                SimpleNamespace(content=fragment, usage_metadata=None) for fragment in fragments
            ]
            response = self.http.post("/chat/stream", json={
                "session_id": token, "request_id": "fire", "message": "炉火真旺",
            })

        self.assertEqual(response.status_code, 200)
        events = {}
        for frame in response.text.strip().split("\n\n"):
            if frame.startswith("event: "):
                kind, payload = frame.split("\n", 1)
                events.setdefault(kind.removeprefix("event: "), []).append(json.loads(payload.removeprefix("data: ")))
        self.assertNotIn("error", events)
        self.assertEqual(events["token"][0]["text"], "“炉火旺着呢。")
        streamed = "".join(event["text"] for event in events["token"])
        self.assertEqual(streamed, events["reply_done"][0]["reply"])
        for false_claim in ("递给你", "划掉了", "排上了"):
            self.assertNotIn(false_claim, streamed)
        self.assertEqual(self.decision(token, "fire")["blocked_claims"], [
            "unverified_pendant_transfer", "unverified_clue_change", "unverified_forge_change",
        ])
        run = self.http.get(f"/harness/runs/{response.headers['X-Run-Id']}").json()
        self.assertEqual([node["name"] for node in run["nodes"]],
                         ["commission", "perceive", "decide", "respond", "reflect"])
        after = graph.get_world_state(save_id)
        for key in ("quests", "inventory", "forge"):
            self.assertEqual(after[key], before[key])

    def test_duplicated_rumor_stays_stage_one_and_correction_recomputes_direction(self):
        self.investigation_mode = "keywords"
        self.selection = lambda prompt, message: (
            [tool_choice("tool_update_quest", clue=message)]
            if message in {RUMOR, REPEATED_RUMOR, WITNESS} and "【本轮工具回执，按顺序】" not in prompt else []
        )
        token = "facts"
        self.assertIn("听人说", self.call(token, "rumor", RUMOR))
        self.call(token, "duplicate", REPEATED_RUMOR)
        state = self.investigation(token)
        self.assertEqual(state["stage"], 1)
        self.assertEqual(len(state["clues"]), 1)
        self.assertEqual(state["clues"][0]["kind"], "rumor")

        original_selection = self.selection
        self.selection = lambda prompt, _message: (
            [tool_choice("tool_update_quest", clue=WITNESS)] if "quote_not_in_player_turn" not in prompt else []
        )
        self.call(token, "forged", "我没别的消息了")
        self.assertEqual(self.decision(token, "forged")["steps"][0]["code"], "quote_not_in_player_turn")
        self.assertEqual(self.investigation(token)["stage"], 1)
        self.selection = original_selection

        self.call(token, "witness", WITNESS)
        self.call(token, "offer-before-correction", "我过阵子要去王都送货")
        state = self.investigation(token)
        clue = state["clues"][1]
        self.assertEqual((state["stage"], clue["kind"], clue["direction"]), (2, "eyewitness", "王都"))
        self.selection = lambda prompt, _message: (
            [tool_choice("tool_update_quest", operation="retract", clue_id=clue["id"])]
            if "【本轮工具回执，按顺序】" not in prompt else []
        )
        self.assertIn("划掉", self.call(token, "correct", CORRECTION))
        state = self.investigation(token)
        self.assertEqual(state["stage"], 1)
        self.assertIsNotNone(state["clues"][1]["correction_event_id"])
        self.selection = lambda _prompt, _message: []
        self.assertIn("亲眼见过", self.call(token, "late-accept", ASK))
        self.assertEqual(self.decision(token, "late-accept")["outcome"], "no_direction")

    def test_failed_letter_check_replans_and_game_evidence_unlocks_offer(self):
        token = "letter"
        current = self.promise(token, 0, SEND, "玩家答应给孙六送信")
        self.assertTrue(self.investigation(token)["can_deliver"])
        self.assertFalse(self.investigation(token)["has_pendant"])
        def choose(prompt, _message):
            if "letter_not_received" in prompt:
                return [] if "remind_to_send" in prompt else [
                    tool_choice("tool_followup_letter", memory_id=current["id"]),
                ]
            if "letter_verified" in prompt:
                return [] if '"offered"' in prompt else [tool_choice("tool_offer_commission")]
            return [tool_choice("tool_verify_letter")]
        self.selection = choose

        self.assertIn("先把信送到", self.call(token, "fake-letter", "老陈，孙六那封回信你看一眼吧"))
        trace = self.decision(token, "fake-letter")
        self.assertEqual([step["code"] for step in trace["steps"]],
                         ["letter_not_received", "remind_to_send"])
        self.assertEqual(self.investigation(token)["stage"], 0)

        for operation in ("deliver", "bring_back"):
            result = self.http.post("/session/afu-letter", json={"session_id": token, "operation": operation})
            self.assertTrue(result.json()["ok"])
        self.assertEqual((self.investigation(token)["stage"], self.investigation(token)["letter_status"]),
                         (0, "received"))
        reply = self.call(token, "verified", "孙六的回信在这，你瞧一眼。")
        self.assertIn("往王都查", reply)
        state = self.investigation(token)
        self.assertEqual((state["stage"], state["letter_status"]), (2, "verified"))
        self.assertEqual(state["clues"][0]["kind"], "letter")
        trace = self.decision(token, "verified")
        self.assertEqual([step["code"] for step in trace["steps"]], ["letter_verified", "offered"])
        self.assertEqual(trace["steps"][0]["source_event_id"], state["clues"][0]["source_event_id"])
        self.assertIn("铜牌给你了", self.call(token, "accept", "好"))
        self.assertEqual(self.investigation(token)["stage"], 3)
        self.assertTrue(self.investigation(token)["has_pendant"])
        self.assertFalse(self.investigation(token)["can_deliver"])
