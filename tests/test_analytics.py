"""验证统计口径、隔离与只读来源；不加载 Agent，不访问网络。"""

import json
import tempfile
import unittest
from pathlib import Path

from app.analytics import (distribution, read_runs, read_turns_readonly,
                           session_metrics, summarize_evaluation, summarize_runs,
                           summarize_turns)


class AnalyticsTests(unittest.TestCase):
    def test_rejections_and_cancellations_are_not_successful_executions(self):
        result = summarize_runs([{"status": "busy"}, {"status": "queue_timeout"}, {"status": "cancelled"}])
        self.assertIsNone(result["failure_rate"])
        self.assertEqual(result["failure_rate_samples"], 0)
        self.assertEqual(result["admission_rejected_count"], 2)
    def test_quantile_is_linear_and_missing_is_not_zero(self):
        metric = distribution([0, 100, None, "200", float("nan"), True])
        self.assertEqual(metric["p50"], 50)
        self.assertEqual(metric["p95"], 95)
        self.assertEqual(metric["n"], 2)
        self.assertEqual(metric["missing"], 4)
        self.assertIsNone(distribution([None])["total"])

    def test_runs_filter_player_and_keep_missing_phase_metrics(self):
        records = [{"player_id": 1, "status": "ok", "duration_ms": 10},
                   {"player_id": 2, "status": "reply_failed", "duration_ms": 1000},
                   {"player_id": 1, "status": "save_failed", "duration_ms": 20, "first_token_ms": 0}]
        result = summarize_runs(records, player_id=1)
        self.assertEqual(result["record_count"], 2)
        self.assertEqual(result["failure_rate"], .5)
        self.assertEqual(result["metrics"]["duration_ms"]["p50"], 15)
        self.assertEqual(result["metrics"]["first_token_ms"]["n"], 1)
        self.assertIsNone(result["metrics"]["save_ms"]["p95"])
        self.assertNotIn("player_id", result)

    def test_turn_summary_excludes_dialogue_and_preserves_unknown_cost(self):
        result = summarize_turns([
            {"player_id": 1, "model": "m", "latency_ms": 100, "tokens": None,
             "tool_name": "transfer_item,advance_quest", "facts": '[{"content_raw":"private"}]',
             "user_message": "secret"},
            {"player_id": 2, "tokens": 1000, "latency_ms": 999},
        ], player_id=1)
        self.assertEqual(result["recorded_turns"], 1)
        self.assertEqual(result["fact_extraction_turns"], 1)
        self.assertIsNone(result["tokens"]["total"])
        self.assertIsNone(result["estimated_cost_cny"])
        encoded = json.dumps(result)
        self.assertNotIn("secret", encoded)
        self.assertNotIn("private", encoded)

    def test_bad_jsonl_tail_is_counted_and_skipped(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "runs.jsonl"
            path.write_text('{"status":"ok"}\n\n[]\n{"status":', encoding="utf-8")
            rows, source = read_runs(path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(source["invalid_lines"], 2)
            self.assertEqual(source["blank_lines"], 1)

    def test_missing_db_is_not_created(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "missing.db"
            rows, source = read_turns_readonly(path)
            self.assertEqual(rows, [])
            self.assertFalse(source["available"])
            self.assertFalse(path.exists())

    def test_session_metrics_selects_only_matching_player(self):
        from sqlalchemy import create_engine, text

        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE turn_log (player_id INTEGER, model TEXT, latency_ms INTEGER, "
                              "tokens INTEGER, tool_name TEXT, facts TEXT, created_at TEXT)"))
            conn.execute(text("INSERT INTO turn_log VALUES (1,'a',100,50,NULL,'[]','2026-10-01')"))
            conn.execute(text("INSERT INTO turn_log VALUES (2,'b',999,999,NULL,'[]','2026-10-01')"))
        result = session_metrics(engine, 1, [{"player_id": 2, "status": "ok"}])
        self.assertEqual(result["turns"]["models"], {"a": 1})
        self.assertEqual(result["turns"]["tokens"]["total"], 50)
        self.assertEqual(result["runs"]["record_count"], 0)
        engine.dispose()

    def test_evaluation_recomputes_passes_and_ignores_old_cost_estimate(self):
        report = {"scenes": [{"bucket": "A", "passes": [True, False, True],
                              "errors": [False, False, False], "latencies": [10, None],
                              "tokens": [100], "dialogues": ["secret"]}],
                  "total_runs": 999, "usage": {"cost_upper_cny": 99}}
        result = summarize_evaluation(report, "test.json")
        self.assertEqual(result["total_runs"], 3)
        self.assertEqual(result["passed"], 2)
        self.assertEqual(result["llm_call_total_ms"]["n"], 1)
        self.assertIsNone(result["estimated_cost_cny"])
        self.assertNotIn("secret", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
