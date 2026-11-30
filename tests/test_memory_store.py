"""记忆替换测试：版本、隔离和失败回滚。"""

import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.memory.models import Memory
from app.memory.store import find_active, supersede
from app.world.models import Base


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as session:
            old = Memory(user_id="1", key="name", kind="semantic", content_raw="旧名字", version=3)
            other = Memory(user_id="2", key="name", kind="semantic", content_raw="别人的名字")
            session.add_all([old, other])
            session.commit()
            self.old_id, self.other_id = old.id, other.id

    def assert_original_facts(self, session):
        rows = session.scalars(select(Memory).order_by(Memory.id)).all()
        self.assertEqual(len(rows), 2)
        self.assertTrue(session.get(Memory, self.old_id).is_active)
        self.assertIsNone(session.get(Memory, self.old_id).superseded_by)
        self.assertEqual(session.get(Memory, self.old_id).version, 3)
        self.assertTrue(session.get(Memory, self.other_id).is_active)

    def test_replace_commits_once_and_preserves_version_chain_and_other_player(self):
        with Session(self.engine) as session:
            with patch.object(session, "commit", wraps=session.commit) as commit:
                new = supersede(session, user_id="1", key="name", content_raw="新名字",
                                kind="semantic", entities=["新名字"])
            self.assertEqual(commit.call_count, 1)
            new_id = new.id
        with Session(self.engine) as session:
            old, new = session.get(Memory, self.old_id), session.get(Memory, new_id)
            self.assertFalse(old.is_active)
            self.assertEqual(old.superseded_by, new.id)
            self.assertEqual(new.version, 4)
            self.assertEqual(new.entities, ["新名字"])
            self.assertEqual(find_active(session, user_id="1", key="name").id, new.id)
            self.assertEqual(find_active(session, user_id="2", key="name").id, self.other_id)

    def test_new_key_starts_at_version_one(self):
        with Session(self.engine) as session:
            new = supersede(session, user_id="1", key="home", content_raw="北街")
            self.assertEqual(new.version, 1)
            self.assertTrue(new.is_active)
            self.assertTrue(session.get(Memory, self.old_id).is_active)

    def test_insert_failure_leaves_session_usable_and_original_fact_active(self):
        def fail_insert(mapper, connection, memory):
            raise SQLAlchemyError("模拟新版本插入失败")

        event.listen(Memory, "before_insert", fail_insert)
        self.addCleanup(event.remove, Memory, "before_insert", fail_insert)
        with Session(self.engine) as session:
            with self.assertRaises(SQLAlchemyError):
                supersede(session, user_id="1", key="name", content_raw="不应保存")
            self.assert_original_facts(session)

    def test_old_version_update_failure_also_rolls_back_new_fact(self):
        def fail_update(mapper, connection, memory):
            if memory.id == self.old_id:
                raise SQLAlchemyError("模拟旧版本失效失败")

        event.listen(Memory, "before_update", fail_update)
        self.addCleanup(event.remove, Memory, "before_update", fail_update)
        with Session(self.engine) as session:
            with self.assertRaises(SQLAlchemyError):
                supersede(session, user_id="1", key="name", content_raw="不应保存")
            self.assert_original_facts(session)
        with Session(self.engine) as session:
            self.assert_original_facts(session)

    def test_commit_failure_rolls_back_flushed_new_version(self):
        with Session(self.engine) as session:
            with patch.object(session, "commit", side_effect=SQLAlchemyError("模拟提交失败")), \
                    patch.object(session, "rollback", wraps=session.rollback) as rollback:
                with self.assertRaises(SQLAlchemyError):
                    supersede(session, user_id="1", key="name", content_raw="不应保存")
                rollback.assert_called_once()
            self.assert_original_facts(session)


if __name__ == "__main__":
    unittest.main()
