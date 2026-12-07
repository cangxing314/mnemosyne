"""Context sections should be trimmed by priority, not by accident."""

import unittest

from app.agent.context_budget import Section, assemble_sections, estimate_tokens, select_sections


class ContextBudgetTests(unittest.TestCase):
    def test_estimate_is_positive(self):
        self.assertGreater(estimate_tokens("玩家叫林风"), 0)
        self.assertEqual(estimate_tokens(""), 0)

    def test_low_priority_is_dropped_first(self):
        sections = [
            Section("keep", "【keep】\n" + "字" * 20, 100),
            Section("drop", "【drop】\n" + "字" * 300, 10),
        ]
        text = assemble_sections(sections, budget=50)
        self.assertIn("keep", text)
        self.assertNotIn("drop", text)

    def test_zero_budget_keeps_everything(self):
        sections = [Section("a", "【a】\n" + "字" * 200, 100),
                    Section("b", "【b】\n" + "字" * 200, 10)]
        text = assemble_sections(sections, budget=0)
        self.assertIn("【a】", text)
        self.assertIn("【b】", text)

    def test_order_is_preserved(self):
        sections = [Section("first", "【first】", 100), Section("second", "【second】", 90)]
        text = assemble_sections(sections, budget=0)
        self.assertLess(text.index("first"), text.index("second"))

    def test_mandatory_section_is_truncated_before_overflow(self):
        sections = [Section("must", "【must】\n" + "字" * 400, 100)]
        selected = select_sections(sections, budget=20)
        self.assertEqual(len(selected), 1)
        self.assertLess(len(selected[0].text), 410)
        self.assertTrue(selected[0].text.startswith("【must】"))


if __name__ == "__main__":
    unittest.main()
