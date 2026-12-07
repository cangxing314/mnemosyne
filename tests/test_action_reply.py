"""Action claims are checked against the current world state, not pattern alone."""

import unittest

from app.agent.action_reply import guard_action_sentence


def world(*, holder="npc", orders=(), retracted=()):
    return {
        "inventory": [{"item_key": "apprentice_pendant", "holder": holder, "quantity": 1}],
        "forge": {"orders": list(orders)},
        "retracted_clue_ids": list(retracted),
    }


class ActionReplyTests(unittest.TestCase):
    def check(self, sentence, state):
        return guard_action_sentence(sentence, 1, lambda: state)

    def test_true_pendant_delivery_is_allowed(self):
        text, reason = self.check("铜牌给你了。", world(holder="player:1"))
        self.assertEqual((text, reason), ("铜牌给你了。", None))

    def test_false_pendant_delivery_is_blocked(self):
        text, reason = self.check("铜牌给你了。", world(holder="npc"))
        self.assertNotEqual(text, "铜牌给你了。")
        self.assertEqual(reason, "unverified_pendant_transfer")

    def test_true_pendant_return_is_allowed(self):
        text, reason = self.check("铜牌我收回了。", world(holder="npc"))
        self.assertEqual((text, reason), ("铜牌我收回了。", None))

    def test_false_pendant_return_is_blocked(self):
        text, reason = self.check("铜牌我收回了。", world(holder="player:1"))
        self.assertNotEqual(text, "铜牌我收回了。")
        self.assertEqual(reason, "unverified_pendant_transfer")

    def test_true_pendant_holder_is_allowed(self):
        text, reason = self.check("铜牌已经在你包里了。", world(holder="player:1"))
        self.assertEqual((text, reason), ("铜牌已经在你包里了。", None))

    def test_false_pendant_holder_is_blocked(self):
        text, reason = self.check("铜牌已经在你包里了。", world(holder="npc"))
        self.assertNotEqual(text, "铜牌已经在你包里了。")
        self.assertEqual(reason, "unverified_pendant_holder")

    def test_npc_holder_claim_is_blocked_after_delivery(self):
        text, reason = self.check("铜牌还在我这儿。", world(holder="player:1"))
        self.assertNotEqual(text, "铜牌还在我这儿。")
        self.assertEqual(reason, "unverified_pendant_holder")

    def test_true_clue_retraction_is_allowed(self):
        text, reason = self.check("那条线索我划掉了。", world(retracted=[7]))
        self.assertEqual((text, reason), ("那条线索我划掉了。", None))

    def test_false_clue_retraction_is_blocked(self):
        text, reason = self.check("那条线索我划掉了。", world())
        self.assertNotEqual(text, "那条线索我划掉了。")
        self.assertEqual(reason, "unverified_clue_change")

    def test_true_forge_pause_is_allowed(self):
        text, reason = self.check("旧单已经暂停了。", world(orders=[{"work_key": "dagger", "status": "paused"}]))
        self.assertEqual((text, reason), ("旧单已经暂停了。", None))

    def test_false_forge_pause_is_blocked(self):
        text, reason = self.check("旧单已经暂停了。", world(orders=[{"work_key": "dagger", "status": "queued"}]))
        self.assertNotEqual(text, "旧单已经暂停了。")
        self.assertEqual(reason, "unverified_forge_change")

    def test_true_forge_schedule_is_allowed(self):
        text, reason = self.check("镰刀已经排上了。", world(orders=[{"work_key": "sickle", "status": "queued"}]))
        self.assertEqual((text, reason), ("镰刀已经排上了。", None))

    def test_false_forge_schedule_is_blocked(self):
        text, reason = self.check("镰刀已经排上了。", world(orders=[{"work_key": "dagger", "status": "queued"}]))
        self.assertNotEqual(text, "镰刀已经排上了。")
        self.assertEqual(reason, "unverified_forge_change")

    def test_true_dagger_pause_is_allowed(self):
        text, reason = self.check("我把匕首暂停了。", world(orders=[{"work_key": "dagger", "status": "paused"}]))
        self.assertEqual((text, reason), ("我把匕首暂停了。", None))

    def test_true_compound_forge_claim_is_allowed(self):
        state = world(orders=[{"work_key": "dagger", "status": "paused"},
                              {"work_key": "sickle", "status": "queued"}])
        text, reason = self.check("我把匕首暂停了，镰刀也排上了。", state)
        self.assertEqual((text, reason), ("我把匕首暂停了，镰刀也排上了。", None))

    def test_false_compound_forge_claim_is_blocked(self):
        state = world(orders=[{"work_key": "dagger", "status": "paused"}])
        text, reason = self.check("我把匕首暂停了，镰刀也排上了。", state)
        self.assertNotEqual(text, "我把匕首暂停了，镰刀也排上了。")
        self.assertEqual(reason, "unverified_forge_change")

    def test_negated_and_conditional_claims_are_left_alone(self):
        for sentence in ("还没排上。", "如果排上了。", "我还没把铜牌给你。"):
            text, reason = self.check(sentence, world())
            self.assertEqual((text, reason), (sentence, None))


if __name__ == "__main__":
    unittest.main()
