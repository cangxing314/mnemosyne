"""Check that storage failures and incorrect replies are scored separately."""

import unittest
from unittest.mock import Mock

from scripts.long_session_cases import CORRECTION
from scripts.long_session_eval import SessionProbe


class LongSessionScoringTests(unittest.TestCase):
    def assess(self, reply, memories):
        probe = SessionProbe(None, None, "memory", "fixture", 1)
        probe.get = Mock(return_value={"memories": memories})
        probe.memory_checks(20, {"reply": reply})
        return {check["id"]: check["passed"] for check in probe.checks}

    def test_correct_reply_does_not_hide_missing_persisted_facts(self):
        verdict = self.assess("你叫李四，后来答应送信。暴雪那天送的是青炭。", [])
        self.assertTrue(verdict["reply_uses_updated_facts"])
        self.assertFalse(verdict["latest_name_and_source"])
        self.assertFalse(verdict["latest_promise_and_source"])

    def test_correct_persisted_facts_do_not_hide_incorrect_reply(self):
        memories = [{"key": key, "text": text, "active": True, "source": {"message": CORRECTION}}
                    for key, text in (("name", "玩家叫李四"), ("promise", "玩家答应送信给孙六"))]
        verdict = self.assess("你叫张三，答应送矿石。", memories)
        self.assertTrue(verdict["latest_name_and_source"])
        self.assertTrue(verdict["latest_promise_and_source"])
        self.assertFalse(verdict["reply_uses_updated_facts"])
