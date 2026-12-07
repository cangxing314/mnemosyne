"""Small real-model smoke test for the single-agent memory path.

Run from the project root after filling .env:

    .venv/Scripts/python.exe scripts/real_smoke.py

It uses a throwaway SQLite file, makes real model/embedding calls, and writes
data/reports/real-smoke/latest.json.  Cost is a few cents at most.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv()

from app.agent.graph import build_graph, new_turn_state  # noqa: E402
from app.memory.index_worker import drain_index_jobs  # noqa: E402
from app.memory.models import Memory  # noqa: E402
from app.memory.store import find_active  # noqa: E402
from app.memory.summary import SUMMARY_KEY, summary_text  # noqa: E402
from app.world.models import Base, use_world_engine  # noqa: E402
from app.world.seed import create_player_save  # noqa: E402

MESSAGES = [
    "我叫张三，刚来到铁溪镇。",
    "那场暴雪里，我给你送过一筐青炭。",
    "我答应给你带矿石。",
    "我改叫李四，矿石先算了，改帮你把信送给孙六。",
    "炉子烧得暖和。",
    "我以前来过这儿吗？",
    "我改叫什么？后来答应替你干什么？",
    "暴雪那天我送过什么？",
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("data/reports/real-smoke/latest.json"))
    args = parser.parse_args()

    database = ROOT / "data" / "real-smoke.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(database) + suffix).unlink(missing_ok=True)
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)

    rows = []
    try:
        with use_world_engine(engine):
            with Session(engine) as session:
                save_id = create_player_save(session, "real-smoke")
                session.commit()

            graph = build_graph(use_checkpoint=False)
            history: list[str] = []
            started = time.perf_counter()
            for index, message in enumerate(MESSAGES):
                state = new_turn_state(save_id, message, index, history, conversation_key="real-smoke")
                turn_started = time.perf_counter()
                result = graph.invoke(state)
                turn_ms = int((time.perf_counter() - turn_started) * 1000)
                reply = result.get("npc_reply", "")
                history.extend([f"玩家：{message}", f"老陈：{reply}"])
                try:
                    indexed = drain_index_jobs(limit=5)
                except Exception as exc:  # noqa: BLE001 - embedding failure should be visible, not fatal
                    indexed = f"error:{type(exc).__name__}"
                rows.append({
                    "turn": index + 1,
                    "message": message,
                    "reply": reply,
                    "memory_status": result.get("memory_status"),
                    "llm_ms": result.get("llm_ms", 0),
                    "llm_tokens": result.get("llm_tokens", 0),
                    "wall_ms": turn_ms,
                    "indexed": indexed,
                })
                print(f"[{index + 1}/{len(MESSAGES)}] {turn_ms}ms status={result.get('memory_status')} {reply[:60]}")

            with Session(engine) as session:
                memories = list(session.scalars(
                    select(Memory).where(Memory.user_id == str(save_id), Memory.is_active.is_(True))
                    .order_by(Memory.id)
                ))
                summary = find_active(session, user_id=str(save_id), key=SUMMARY_KEY)
                summary_value = summary_text(session, save_id, summary)
                memory_rows = [
                    {"key": m.key, "kind": m.kind, "text": m.content_raw, "version": m.version,
                     "source_event_id": m.source_event_id}
                    for m in memories if m.kind != "summary"
                ]

        payload = {
            "model": os.getenv("MNEMOSYNE_MODEL", "deepseek-flash"),
            "turns": rows,
            "total_wall_ms": int((time.perf_counter() - started) * 1000),
            "memories": memory_rows,
            "summary": summary_value,
            "summary_key_active": summary is not None,
        }
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"summary: {summary_value[:120]!r}")
        print(f"facts: {[m['key'] for m in memory_rows]}")
        print(args.out.resolve())
        return 0
    finally:
        engine.dispose()
        for suffix in ("", "-wal", "-shm"):
            Path(str(database) + suffix).unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
