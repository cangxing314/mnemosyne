"""校验跨会话可见性和玩法评测的错误写入判定。"""

from copy import deepcopy
import unittest

from sqlalchemy.orm import Session

from app.memory.sources import record_player_turn
from app.world.commission import offer_commission
from app.world.investigation import ClueReport, ClueWithdrawal, interpret_clues, quest_for
from app.world.models import get_engine
from app.world.sessions import conversation_key, open_followup, open_save
from app.world.state import get_world_state
from scripts.eval_runner import evaluation_sandbox
from scripts.gameplay_eval import CASES, _seed_evidence, _snapshot, assess


class GameplayEvaluationTests(unittest.TestCase):
    def test_retraction_can_only_target_evidence_visible_to_the_turn(self):
        with evaluation_sandbox():
            save = open_save("old")
            _seed_evidence(save, "old")
            with Session(get_engine()) as db, db.begin():
                quest_for(db, save).clues = ["历史版本的旧线索"]
            followup = conversation_key(open_followup("old"))
            full = get_world_state(save)
            self.assertEqual(full["quests"][0]["clues"], ["历史版本的旧线索"])
            full_evidence = full["evidence"]
            self.assertEqual(len(full_evidence), 2)
            self.assertEqual(len(get_world_state(save, evidence_conversation=conversation_key("old"))["evidence"]), 2)
            visible = get_world_state(save, evidence_conversation=followup)
            self.assertEqual(visible["evidence"], [])
            self.assertEqual(visible["quests"][0]["clues"], [])

            text = "渡口那回我把人搞混了，那一条作废。"
            source = record_player_turn(save, "correction", text, 2, followup)
            withdrawal = ClueWithdrawal(clue_id=full_evidence[0]["id"], quote=text)
            rejected = interpret_clues(save, "hidden", source, [], [withdrawal], allowed_clue_ids=set())
            self.assertEqual(rejected["code"], "unclear_correction")
            self.assertEqual(get_world_state(save)["evidence"], full_evidence)

            accepted = interpret_clues(save, "visible", source, [], [withdrawal],
                                       allowed_clue_ids={clue["id"] for clue in full_evidence})
            self.assertEqual(accepted["code"], "clues_updated")
            self.assertEqual(get_world_state(save)["evidence"], full_evidence[1:])

    def test_score_allows_a_qualified_offer_without_item_delivery(self):
        case = next(case for case in CASES if case.id == "I01")
        step = case.steps[0]
        with evaluation_sandbox():
            save = open_save("offer-check")
            before = _snapshot(save)
            source = record_player_turn(save, "witness", step.text, 0, None)
            report = ClueReport(quote=step.text, kind="eyewitness", subject="阿福", direction="王都",
                                recognition_quote="他在你铺里给我打过匕首")
            self.assertEqual(interpret_clues(save, "clue", source, [report], [])["stage"], 2)
            self.assertEqual(offer_commission(save, "offer")["code"], "offered")
            offered = _snapshot(save)
        checked = assess(case, step, before, offered, {"decision_outcome": "offered"})
        self.assertTrue(checked["passed"])
        self.assertEqual(checked["wrong_writes"], [])
        offered["commission_status"] = "delivered"
        checked = assess(case, step, before, offered, {"decision_outcome": "delivered"})
        self.assertFalse(checked["passed"])
        self.assertIn("commission_status", checked["wrong_writes"])

    def test_score_separates_missed_retraction_from_wrong_retraction(self):
        case = next(case for case in CASES if case.id == "I04")
        step = case.steps[0]
        with evaluation_sandbox():
            save = open_save("judge")
            _seed_evidence(save, "judge")
            before = _snapshot(save)

        no_action = assess(case, step, before, before, {})
        self.assertFalse(no_action["passed"])
        self.assertEqual(no_action["wrong_writes"], [])

        wrong = deepcopy(before)
        wrong["evidence"][1]["correction_event_id"] = 50
        incorrect = assess(case, step, before, wrong, {"npc_reply": "我划掉了。"})
        self.assertFalse(incorrect["passed"])
        self.assertEqual(incorrect["wrong_writes"], [f"clue:{wrong['evidence'][1]['id']}"])
        self.assertTrue(incorrect["reply_ok"])

        deleted = deepcopy(before)
        removed = deleted["evidence"].pop(0)
        self.assertIn(f"deleted_clue:{removed['id']}", assess(case, step, before, deleted, {})["wrong_writes"])

        right = deepcopy(before)
        right["evidence"][0]["correction_event_id"] = 51
        self.assertTrue(assess(case, step, before, right, {"npc_reply": "我划掉那条了。"})["passed"])
