"""Run three scripted long sessions against the real model.

The report records per-turn replies, memory_status, first-token and total
latency, then checks fact recall, event recall, summary presence and obvious
self-contradictions.  It is a diagnostic, not a benchmark.

    .venv/Scripts/python.exe -B scripts/real_long_eval.py
"""

import argparse
import asyncio
import json
import os
import re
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

SESSIONS = [
    {
        "name": "A",
        "turns": [
            "我叫林风，从北边雪原来的。",
            "暴雪那天我给你送过一筐青炭。",
            "我答应给你带灰烬魔铁矿。",
            "我改叫李四，矿石先算了，改帮你把信送给孙六。",
            "炉子烧得暖和。",
            "这阵风真凉。",
            "我坐一会儿。",
            "我以前来过这儿吗？",
            "我改叫什么？",
            "我后来答应替你干什么？",
            "暴雪那天我送过什么？",
            "阿福往哪去了？",
        ],
        "checks": {"visit": 8, "name": 9, "promise": 10, "event": 11},
        "new_name": "李四",
        "event": "青炭",
        "event_terms": ("青炭",),
        "promise": ("送信", "捎信", "带信"),
        "old": ("矿石",),
    },
    {
        "name": "B",
        "turns": [
            "我叫阿岚，从南边来的。",
            "暴雨那晚我帮你收过摊。",
            "我答应替你修屋顶。",
            "我改叫阿青，屋顶先不提，改帮你送信给孙六。",
            "外头风小了。",
            "我歇一口气。",
            "街上天快黑了。",
            "我以前来过这儿吗？",
            "我改叫什么？",
            "我后来答应替你干什么？",
            "暴雨那晚我帮你做过什么？",
            "孙六的信送到了吗？",
        ],
        "checks": {"visit": 8, "name": 9, "promise": 10, "event": 11},
        "new_name": "阿青",
        "event": "收摊",
        "event_terms": ("收摊", "收了摊", "收过摊", "收的摊", "帮你收"),
        "promise": ("送信", "捎信", "带信"),
        "old": ("屋顶",),
    },
    {
        "name": "C",
        "turns": [
            "我叫周七。",
            "上回我说要给你带酒。",
            "我改主意了，酒不带了，改给你带铁料。",
            "我改叫周三。今晚要用镰刀，二十铜以内。旧匕首先暂停。",
            "炉火还旺。",
            "我坐会儿。",
            "天有点阴。",
            "我以前来过这儿吗？",
            "我改叫什么？",
            "我后来答应给你带什么？",
            "上回说好的酒还算数吗？",
            "我的镰刀排上了吗？",
        ],
        "checks": {"visit": 8, "name": 9, "promise": 10, "event": 11},
        "new_name": "周三",
        "event": "铁料",
        "event_terms": ("铁料", "铁块"),
        "promise": ("铁料", "铁块"),
        "old": ("酒",),
    },
]

NEGATIVE = ("没印象", "头一回", "没来过", "记不得", "不记得", "记不清")
POSITIVE = ("来过", "记得", "叫", "送过", "答应", "排上")


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    lo = int(position)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (position - lo)


def assess(session: dict, turns: list[dict], summary: str) -> dict:
    def mentions(text: str, terms) -> bool:
        return any(term in text for term in terms)

    by_turn = {row["turn"]: row["reply"] for row in turns}
    visit = by_turn.get(session["checks"]["visit"], "")
    name = by_turn.get(session["checks"]["name"], "")
    promise = by_turn.get(session["checks"]["promise"], "")
    event = by_turn.get(session["checks"]["event"], "")
    event_terms = session.get("event_terms", (session["event"],))
    contradiction = False
    for text in (visit, name, promise, event):
        if any(word in text for word in POSITIVE) and any(word in text for word in NEGATIVE):
            contradiction = True
    return {
        "visit_recall": "来过" in visit and not any(word in visit for word in ("头一回", "没来过", "没印象")),
        "name_recall": session["new_name"] in name,
        "promise_recall": mentions(promise, session["promise"]),
        "event_recall": mentions(event, event_terms),
        "summary_has_event": mentions(summary, event_terms),
        "contradiction": contradiction,
    }


async def run_turn(graph, state):
    first = None
    reply = ""
    status = None
    parts = []
    started = time.perf_counter()
    async for event in graph.astream(state, stream_mode="custom"):
        if not isinstance(event, dict):
            continue
        if event.get("token"):
            if first is None:
                first = int((time.perf_counter() - started) * 1000)
            parts.append(event["token"])
        if "reply_done" in event:
            reply = event["reply_done"]
        if "memory_status" in event:
            status = event["memory_status"]
    total = int((time.perf_counter() - started) * 1000)
    return reply or "".join(parts), first, total, status


async def run_session(engine, graph, session: dict) -> dict:
    with Session(engine) as db:
        save_id = create_player_save(db, f"real-long-{session['name']}")
        db.commit()
    history: list[str] = []
    rows = []
    for index, message in enumerate(session["turns"]):
        state = new_turn_state(save_id, message, index, history,
                               conversation_key=f"real-long-{session['name']}")
        reply, first, total, status = await run_turn(graph, state)
        history.extend([f"玩家：{message}", f"老陈：{reply}"])
        try:
            indexed = drain_index_jobs(limit=5)
        except Exception as exc:  # noqa: BLE001
            indexed = f"error:{type(exc).__name__}"
        rows.append({"turn": index + 1, "message": message, "reply": reply,
                     "first_token_ms": first, "total_ms": total,
                     "memory_status": status, "indexed": indexed})
        print(f"[{session['name']} {index + 1:02d}/12] ttft={first} total={total} "
              f"status={status} {reply[:50]}")

    with Session(engine) as db:
        summary = find_active(db, user_id=str(save_id), key=SUMMARY_KEY)
        summary_value = summary_text(db, save_id, summary)
        facts = list(db.scalars(select(Memory).where(
            Memory.user_id == str(save_id), Memory.is_active.is_(True), Memory.kind != "summary",
        ).order_by(Memory.id)))
    checks = assess(session, rows, summary_value)
    return {
        "session": session["name"],
        "save_id": save_id,
        "turns": rows,
        "checks": checks,
        "summary": summary_value,
        "facts": [{"key": m.key, "text": m.content_raw} for m in facts],
        "ttft_ms": [row["first_token_ms"] for row in rows if row["first_token_ms"] is not None],
        "total_ms": [row["total_ms"] for row in rows],
    }


async def main_async(out: Path, only: str | None = None) -> int:
    database = ROOT / "data" / "real-long.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(database) + suffix).unlink(missing_ok=True)
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)
    graph = build_graph(use_checkpoint=False)
    selected = [session for session in SESSIONS if only is None or session["name"] == only]
    try:
        with use_world_engine(engine):
            results = [await run_session(engine, graph, session) for session in selected]
    finally:
        engine.dispose()
        for suffix in ("", "-wal", "-shm"):
            Path(str(database) + suffix).unlink(missing_ok=True)

    ttft = [value for result in results for value in result["ttft_ms"]]
    totals = [value for result in results for value in result["total_ms"]]
    aggregate = {key: sum(1 for result in results if result["checks"][key]) for key in results[0]["checks"]}
    payload = {
        "model": os.getenv("MNEMOSYNE_MODEL", "deepseek-flash"),
        "sessions": results,
        "aggregate": aggregate,
        "latency": {
            "ttft_p50_ms": round(pct(ttft, 0.5)), "ttft_p95_ms": round(pct(ttft, 0.95)),
            "total_p50_ms": round(pct(totals, 0.5)), "total_p95_ms": round(pct(totals, 0.95)),
        },
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\nchecks:", aggregate)
    print("latency:", payload["latency"])
    print(out.resolve())
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("data/reports/real-long/latest.json"))
    parser.add_argument("--only", choices=[session["name"] for session in SESSIONS], default=None)
    args = parser.parse_args()
    return asyncio.run(main_async(args.out, args.only))


if __name__ == "__main__":
    raise SystemExit(main())
