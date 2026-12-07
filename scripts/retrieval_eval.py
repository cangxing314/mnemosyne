"""Evaluate retrieval against labeled memories.

Offline mode uses deterministic character n-gram vectors and verifies the
ranking plumbing.  DashScope mode uses the same embedding model as production
and produces numbers that can be quoted; it needs DASHSCOPE_API_KEY.

    .venv/Scripts/python.exe scripts/retrieval_eval.py
    .venv/Scripts/python.exe scripts/retrieval_eval.py --provider dashscope
"""

import argparse
import hashlib
import json
import math
import os
import sys
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv()

from app.memory.index_worker import now_utc, validate_vector  # noqa: E402
from app.memory.models import Memory, MemoryIndex  # noqa: E402
from app.memory.vectorstore import get_embedding, retrieve  # noqa: E402
from app.world.models import Base, use_world_engine  # noqa: E402
from scripts import retrieval_cases  # noqa: E402

DIM = 1024


def _bucket(gram: str) -> int:
    digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") % DIM


def hash_embedding(text: str) -> list[float]:
    vector = [0.0] * DIM
    for n in (1, 2):
        for index in range(max(0, len(text) - n + 1)):
            gram = text[index:index + n].strip()
            if gram:
                vector[_bucket(gram)] += 1.0
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


@lru_cache(maxsize=None)
def real_embedding(text: str) -> list[float]:
    return validate_vector(get_embedding(text))


def raise_embedding(_text: str) -> list[float]:
    raise ValueError("lexical mode: no embedding")


def seed(engine, embed) -> None:
    with Session(engine) as session:
        for item in retrieval_cases.MEMORIES:
            memory = Memory(
                user_id="1", kind=item["kind"], key=item["key"], content_raw=item["text"],
                importance=item["importance"], version=1, is_active=True,
                created_at=datetime.now() - timedelta(days=item["age_days"]),
            )
            session.add(memory)
            session.flush()
            session.add(MemoryIndex(
                memory_id=memory.id, state="ready", available_at=now_utc(),
                embedding=validate_vector(embed(memory.content_raw)),
            ))
        session.commit()


def evaluate(engine, config: dict, k: int) -> dict:
    cases = []
    for item in retrieval_cases.QUERIES:
        with use_world_engine(engine):
            rows = retrieve(
                item["query"], "1", k=k,
                time_decay=config["time_decay"], importance=config["importance"],
                embed=config["embed"],
            )
        keys = [memory.key for memory in rows]
        try:
            rank = keys.index(item["expected"]) + 1
        except ValueError:
            rank = None
        cases.append({"query": item["query"], "expected": item["expected"],
                      "rank": rank, "returned": keys})
    count = len(cases)
    return {
        "recall_at_1": sum(case["rank"] == 1 for case in cases) / count,
        "recall_at_k": sum(case["rank"] is not None for case in cases) / count,
        "mrr": sum(1 / case["rank"] for case in cases if case["rank"]) / count,
        "cases": cases,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("offline", "dashscope"), default="offline")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--out", type=Path, default=Path("data/reports/retrieval-eval/latest.json"))
    args = parser.parse_args()

    if args.provider == "dashscope":
        if not os.getenv("DASHSCOPE_API_KEY", "").strip():
            raise SystemExit("DASHSCOPE_API_KEY 未配置")
        embed = real_embedding
    else:
        embed = hash_embedding

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    try:
        with use_world_engine(engine):
            seed(engine, embed)
            configs = {
                "vector": {"time_decay": False, "importance": False, "embed": embed},
                "vector_decay_importance": {"time_decay": True, "importance": True, "embed": embed},
                "lexical": {"time_decay": False, "importance": False, "embed": raise_embedding},
            }
            results = {name: evaluate(engine, config, args.k) for name, config in configs.items()}
    finally:
        engine.dispose()

    print(f"provider={args.provider} k={args.k} memories={len(retrieval_cases.MEMORIES)} "
          f"queries={len(retrieval_cases.QUERIES)}")
    print(f"{'config':<26}{'R@1':>8}{'R@k':>8}{'MRR':>8}")
    for name, result in results.items():
        print(f"{name:<26}{result['recall_at_1']:>8.1%}{result['recall_at_k']:>8.1%}{result['mrr']:>8.3f}")

    payload = {
        "provider": args.provider,
        "k": args.k,
        "model": os.getenv("MNEMOSYNE_EMBED_MODEL", "text-embedding-v3"),
        "memories": len(retrieval_cases.MEMORIES),
        "queries": len(retrieval_cases.QUERIES),
        "metrics": {name: {key: value for key, value in result.items() if key != "cases"}
                    for name, result in results.items()},
        "cases": {name: result["cases"] for name, result in results.items()},
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.out.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
