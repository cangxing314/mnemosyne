import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import eval_runner, make_report


class EvaluationReportTests(unittest.TestCase):
    def test_short_report_keeps_exceptions_separate_from_failed_judgments(self):
        trial = {
            "id": "A1", "name": "fixture", "bucket": "A", "kind": "anchor",
            "passes": [True, False, False], "errors": [False, False, True],
            "details": ["pass", "wrong answer", "provider unavailable"],
        }
        stats = eval_runner.summarize([trial], repeat=3)
        self.assertEqual(stats["total_runs"], 3)
        self.assertEqual(stats["completed_runs"], 2)
        self.assertEqual(stats["infra_errors"], 1)
        self.assertEqual(stats["completed_pass_rate"], 0.5)
        modules = {"app.agent.graph": SimpleNamespace(MODEL_NAME="fixture-model"),
                   "scripts.judge": SimpleNamespace(JUDGE_META=None)}
        revision = {"commit": "fixture-revision", "worktree_dirty": True}
        with (tempfile.TemporaryDirectory() as directory, patch.dict("sys.modules", modules),
              patch.object(eval_runner, "code_revision", return_value=revision)):
            output = Path(directory) / "baseline_fixture.json"
            eval_runner.save_json([trial], stats, str(output))
            payload = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(payload["code"], revision)
        self.assertEqual(payload["scenario_version"], eval_runner.SCENARIO_VERSION)
        self.assertEqual(payload["scoring_version"], eval_runner.SCORING_VERSION)
        self.assertEqual(payload["scenario_ids"], ["A1"])
        self.assertEqual(payload["planned_runs"], 3)
        self.assertIn("完成判定 2，执行异常 1", make_report.render(payload))

    def test_latest_uses_report_timestamp_instead_of_name_or_file_copy_time(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            latest = folder / "baseline_2026-12-06_1713.json"
            copied = folder / "baseline_D9_final.json"
            latest.write_text(json.dumps({"created_at": "2026-12-06T09:13:00+00:00",
                                          "scenes": [], "total_runs": 0}), encoding="utf-8")
            copied.write_text(json.dumps({"date": "2026-09-12 17:13", "scenes": [], "total_runs": 0}), encoding="utf-8")
            os.utime(copied, (2_000_000_000, 2_000_000_000))
            (folder / "baseline_ZZZ.json").write_text("{broken", encoding="utf-8")
            self.assertEqual(make_report.latest_json(folder), latest)

    def test_comparison_with_different_scoring_versions_shows_totals_without_delta(self):
        base = {"scenes": [{"id": "A1", "passes": [False]}], "scenario_version": 2, "scoring_version": 1,
                "total_runs": 1, "total_pass": 0, "overall_rate": 0.0}
        current = {**base, "scoring_version": 2, "total_pass": 1, "overall_rate": 1.0}
        summary = "\n".join(make_report.compare_section(current, base))
        self.assertIn("评分版本不同", summary)
        self.assertIn("对比批 0/1", summary)
        self.assertIn("本批 1/1", summary)
        self.assertNotIn("+1", summary)
