"""记忆纠错的离线测试：版本、归属、摘要失效和失败时的事务边界。"""

import unittest
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.memory.controls import (
    MemoryControlError, deactivate_memory, edit_memory, list_memories, reindex_memory,
)
from app.memory.models import Memory
from app.memory.store import supersede
from app.world.models import Base


class MemoryControlsTests(unittest.TestCase):
    def setUp(self):
        self.network = patch("socket.socket.connect", side_effect=AssertionError("测试不允许联网"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as session:
            rows = [
                Memory(user_id="1", key="name", kind="semantic", content_raw="玩家叫阿明",
                       importance=8, source_turn=3, entities=["阿明"]),
                Memory(user_id="1", key="summary", kind="summary", content_raw="玩家叫阿明，来过铁匠铺"),
                Memory(user_id="2", key="name", kind="semantic", content_raw="玩家叫小雨"),
                Memory(user_id="2", key="summary", kind="summary", content_raw="小雨的摘要"),
            ]
            session.add_all(rows)
            session.commit()
            self.fact_id, self.summary_id, self.other_id, self.other_summary_id = [r.id for r in rows]

    def row(self, memory_id):
        with Session(self.engine) as session:
            memory = session.get(Memory, memory_id)
            session.expunge(memory)
            return memory

    def assert_error(self, status_code, action):
        with self.assertRaises(MemoryControlError) as caught:
            action()
        self.assertEqual(caught.exception.status_code, status_code)

    def test_list_only_current_players_active_non_summary_facts(self):
        with Session(self.engine) as session:
            session.add_all([
                Memory(user_id="1", key="old", kind="semantic", content_raw="旧事实", is_active=False),
                Memory(user_id="1", key="other-summary", kind="summary", content_raw="摘要"),
            ])
            session.commit()
        self.assertEqual(list_memories(self.engine, "1"), [{
            "id": self.fact_id, "key": "name", "kind": "semantic",
            "text": "玩家叫阿明", "version": 1,
        }])

    def test_edit_creates_version_and_preserves_metadata(self):
        indexer = Mock()
        result = edit_memory(self.engine, "1", self.fact_id, "  玩家叫阿亮  ", indexer=indexer)
        self.assertEqual(result["text"], "玩家叫阿亮")
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["index_status"], "indexed")
        self.assertEqual(result["summary_invalidated"], 1)
        old = self.row(self.fact_id)
        new = self.row(result["id"])
        self.assertFalse(old.is_active)
        self.assertEqual(old.superseded_by, new.id)
        self.assertEqual((new.user_id, new.key, new.kind, new.importance, new.source_turn, new.entities),
                         ("1", "name", "semantic", 8, 3, ["阿明"]))
        self.assertTrue(new.is_active)
        self.assertFalse(self.row(self.summary_id).is_active)
        self.assertTrue(self.row(self.other_summary_id).is_active)
        indexer.assert_called_once()
        self.assertEqual(indexer.call_args.args[0].id, new.id)

    def test_index_failure_preserves_sqlite_correction(self):
        with self.assertLogs("app.memory.controls", level="WARNING"):
            result = edit_memory(self.engine, "1", self.fact_id, "玩家叫阿亮",
                                 indexer=Mock(side_effect=RuntimeError("embedding unavailable")))
        self.assertEqual(result["index_status"], "pending")
        self.assertEqual(list_memories(self.engine, "1")[0]["text"], "玩家叫阿亮")
        self.assertFalse(self.row(self.fact_id).is_active)
        self.assertFalse(self.row(self.summary_id).is_active)

    def test_edit_does_not_allow_another_players_id(self):
        indexer = Mock()
        self.assert_error(404, lambda: edit_memory(self.engine, "1", self.other_id, "伪造", indexer=indexer))
        indexer.assert_not_called()
        self.assertEqual(self.row(self.other_id).content_raw, "玩家叫小雨")
        self.assertTrue(self.row(self.summary_id).is_active)

    def test_edit_rejects_missing_id(self):
        self.assert_error(404, lambda: edit_memory(self.engine, "1", 999, "不存在", indexer=Mock()))

    def test_edit_rejects_stale_version(self):
        edit_memory(self.engine, "1", self.fact_id, "玩家叫阿亮", indexer=Mock())
        self.assert_error(409, lambda: edit_memory(self.engine, "1", self.fact_id, "过期修改", indexer=Mock()))
        self.assertEqual(list_memories(self.engine, "1")[0]["text"], "玩家叫阿亮")

    def test_empty_and_oversized_content_is_rejected(self):
        for content in ("", " \n\t ", None, "字" * 2001):
            with self.subTest(content=repr(content)[:30]):
                self.assert_error(400, lambda: edit_memory(self.engine, "1", self.fact_id, content, indexer=Mock()))
        self.assertTrue(self.row(self.fact_id).is_active)
        self.assertTrue(self.row(self.summary_id).is_active)

    def test_summary_cannot_be_edited_or_deactivated(self):
        self.assert_error(400, lambda: edit_memory(self.engine, "1", self.summary_id, "手改摘要", indexer=Mock()))
        self.assert_error(400, lambda: deactivate_memory(self.engine, "1", self.summary_id))
        self.assertTrue(self.row(self.summary_id).is_active)

    def test_reserved_summary_key_is_also_protected(self):
        with Session(self.engine) as session:
            summary = session.get(Memory, self.summary_id)
            summary.kind = "semantic"
            session.commit()
        self.assert_error(400, lambda: deactivate_memory(self.engine, "1", self.summary_id))
        self.assertEqual(len(list_memories(self.engine, "1")), 1)

    def test_deactivate_keeps_history_but_removes_fact_and_own_summary_from_active_list(self):
        result = deactivate_memory(self.engine, "1", self.fact_id)
        self.assertFalse(result["is_active"])
        self.assertEqual(result["summary_invalidated"], 1)
        self.assertEqual(result["index_status"], "inactive")
        self.assertEqual(list_memories(self.engine, "1"), [])
        self.assertEqual(self.row(self.fact_id).content_raw, "玩家叫阿明")
        self.assertFalse(self.row(self.summary_id).is_active)
        self.assertTrue(self.row(self.other_id).is_active)
        self.assertTrue(self.row(self.other_summary_id).is_active)
        self.assert_error(409, lambda: deactivate_memory(self.engine, "1", self.fact_id))

    def test_deactivate_cannot_use_another_players_id(self):
        self.assert_error(404, lambda: deactivate_memory(self.engine, "1", self.other_id))
        self.assertTrue(self.row(self.other_id).is_active)
        self.assertTrue(self.row(self.summary_id).is_active)

    def test_supersede_uses_one_commit(self):
        with Session(self.engine) as session:
            with patch.object(session, "commit", wraps=session.commit) as commit:
                new = supersede(session, user_id="1", key="name", content_raw="玩家叫阿亮", kind="semantic")
                new_id = new.id
            self.assertEqual(commit.call_count, 1)
        self.assertEqual(self.row(self.fact_id).superseded_by, new_id)

    def test_supersede_new_key_starts_at_version_one(self):
        with Session(self.engine) as session:
            new = supersede(session, user_id="1", key="home", content_raw="玩家住北街")
            self.assertEqual(new.version, 1)
            self.assertTrue(new.is_active)

    def test_edit_flush_failure_rolls_back_new_version_old_fact_and_summary(self):
        def fail_old_update(mapper, connection, memory):
            if memory.id == self.fact_id:
                raise SQLAlchemyError("模拟旧版本更新失败")

        event.listen(Memory, "before_update", fail_old_update)
        self.addCleanup(event.remove, Memory, "before_update", fail_old_update)
        indexer = Mock()
        with self.assertRaises(SQLAlchemyError):
            edit_memory(self.engine, "1", self.fact_id, "不应提交", indexer=indexer)
        self.assertTrue(self.row(self.fact_id).is_active)
        self.assertIsNone(self.row(self.fact_id).superseded_by)
        self.assertTrue(self.row(self.summary_id).is_active)
        with Session(self.engine) as session:
            self.assertEqual(len(session.scalars(select(Memory)).all()), 4)
        indexer.assert_not_called()

    def test_edit_commit_failure_rolls_back_fact_and_summary(self):
        with patch.object(Session, "commit", side_effect=SQLAlchemyError("模拟提交失败")):
            with self.assertRaises(SQLAlchemyError):
                edit_memory(self.engine, "1", self.fact_id, "不应提交", indexer=Mock())
        self.assertTrue(self.row(self.fact_id).is_active)
        self.assertTrue(self.row(self.summary_id).is_active)
        self.assertEqual(len(list_memories(self.engine, "1")), 1)

    def test_deactivate_commit_failure_restores_fact_and_summary(self):
        with patch.object(Session, "commit", side_effect=SQLAlchemyError("模拟提交失败")):
            with self.assertRaises(SQLAlchemyError):
                deactivate_memory(self.engine, "1", self.fact_id)
        self.assertTrue(self.row(self.fact_id).is_active)
        self.assertTrue(self.row(self.summary_id).is_active)

    def test_explicit_reindex_retries_without_changing_version(self):
        indexer = Mock()
        result = reindex_memory(self.engine, "1", self.fact_id, indexer=indexer)
        self.assertEqual(result["index_status"], "indexed")
        self.assertEqual(result["version"], 1)
        self.assertTrue(self.row(self.summary_id).is_active)
        indexer.assert_called_once()

    def test_explicit_reindex_still_checks_ownership_and_active_version(self):
        self.assert_error(404, lambda: reindex_memory(self.engine, "1", self.other_id, indexer=Mock()))
        deactivate_memory(self.engine, "1", self.fact_id)
        self.assert_error(409, lambda: reindex_memory(self.engine, "1", self.fact_id, indexer=Mock()))


if __name__ == "__main__":
    unittest.main()
