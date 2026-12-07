"""检索玩家记忆与铁溪镇世界观。"""

from collections.abc import Callable
from datetime import datetime
from functools import lru_cache
import logging
import os
import re

import chromadb
from dotenv import load_dotenv
from openai import OpenAI, OpenAIError
from sqlalchemy import Float, literal, select
from sqlalchemy.orm import Session

from app.memory.index_worker import now_utc, validate_vector
from app.memory.models import Memory, MemoryIndex, Vector1024
from app.persona.lore import LORE
from app.world.models import get_engine

load_dotenv(override=True)
logger = logging.getLogger(__name__)


@lru_cache(maxsize=2)
def _embedding_client(api_key: str) -> OpenAI:
    return OpenAI(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key=api_key,
        timeout=15,
        max_retries=1,
    )


def get_embedding(text: str) -> list[float]:
    """一句话 → 1024 维向量。"""
    api_key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not api_key:
        raise ValueError("DASHSCOPE_API_KEY 未配置")
    client = _embedding_client(api_key)
    resp = client.embeddings.create(
        model="text-embedding-v3",
        input=text,
    )
    return resp.data[0].embedding


def index_memory(memory: Memory) -> None:
    """为显式的索引维护调用或测试夹具同步更新一个向量。"""
    memory_id = memory.id
    embedding = validate_vector(get_embedding(memory.content_raw))
    with Session(get_engine()) as session, session.begin():
        job = session.get(MemoryIndex, memory_id, with_for_update=True)
        if job is None:
            job = MemoryIndex(memory_id=memory_id, available_at=now_utc())
            session.add(job)
        job.state, job.embedding, job.last_error = "ready", embedding, None
        job.lease_token = None


def _terms(text: str) -> set[str]:
    parts = re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", text.lower())
    return {
        token for part in parts
        for token in ([part] if part.isascii() or len(part) == 1
                      else [part[i:i + 2] for i in range(len(part) - 1)])
    }


def _lexical_score(query: set[str], memory: Memory) -> int:
    terms = _terms(memory.content_raw)
    if memory.kind == "commitment":
        terms.update(("承诺", "约定", "答应", "说好"))
    return len(query & terms)


def _vector_matches(engine, user_id: str, vector: list[float], limit: int):
    ready = (
        select(Memory, MemoryIndex.embedding).join(MemoryIndex)
        .where(Memory.user_id == user_id, Memory.is_active.is_(True), Memory.kind != "summary", MemoryIndex.state == "ready")
    )
    with Session(engine) as session:
        if engine.dialect.name == "postgresql":
            distance = MemoryIndex.embedding.op("<->", return_type=Float())(literal(vector, type_=Vector1024()))
            return session.execute(
                ready.with_only_columns(Memory, distance).order_by(distance, Memory.id.desc()).limit(limit)
            ).all()
        rows = [
            (memory, sum((a - b) ** 2 for a, b in zip(embedding, vector)) ** 0.5)
            for memory, embedding in session.execute(ready) if embedding and len(embedding) == len(vector)
        ]
        return sorted(rows, key=lambda row: (row[1], -row[0].id))[:limit]


def retrieve(query: str, user_id: str, k: int = 5,
             time_decay: bool = True, importance: bool = True, *,
             embed: Callable[[str], list[float]] | None = None) -> list[Memory]:
    """先限定当前玩家及生效版本，再排序，未索引的相关事实也可当场召回。"""
    engine = get_engine()
    active = select(Memory).where(Memory.user_id == user_id, Memory.is_active.is_(True), Memory.kind != "summary")
    with Session(engine) as session:
        unindexed = list(session.scalars(
            active.outerjoin(MemoryIndex).where(
                (MemoryIndex.memory_id.is_(None)) | (MemoryIndex.state != "ready")
            ).order_by(Memory.id.desc()).limit(k * 3)
        ))
        has_ready = session.scalar(select(Memory.id).join(MemoryIndex).where(
            Memory.user_id == user_id, Memory.is_active.is_(True), Memory.kind != "summary", MemoryIndex.state == "ready",
        ).limit(1)) is not None

    matches = []
    if has_ready:
        try:
            vector = validate_vector((embed or get_embedding)(query))
        except (OpenAIError, OSError, ValueError, TypeError) as exc:
            logger.warning("语义检索暂时不可用，按文字匹配（%s）", type(exc).__name__)
        else:
            matches = _vector_matches(engine, user_id, vector, k * 3)

    terms = _terms(query)
    if not matches:
        with Session(engine) as session:
            # 词法兜底要扫全部生效记忆；只取最近 k*3 会让老事实永远回不来。
            recent = list(session.scalars(active.order_by(Memory.id.desc()).limit(200)))
        return sorted(recent, key=lambda memory: _lexical_score(terms, memory), reverse=True)[:k]

    def score(match) -> float:
        memory, distance = match
        age_hours = max(0, (datetime.now() - memory.created_at).total_seconds() / 3600)
        # 180 天半衰期；7 天太短，会把“暴雪那天”这种十天前的事实压没。
        decay = 0.5 ** (age_hours / (24 * 180)) if time_decay else 1.0
        # 重要性只做轻微加权，避免 3/10 和 9/10 把相似度直接放大三倍。
        boost = 1.0 + 0.005 * (memory.importance - 5) if importance else 1.0
        return decay * boost / (1 + distance * distance)

    pending_matches = [memory for memory in unindexed if _lexical_score(terms, memory) > 0]
    pending_matches.sort(key=lambda memory: _lexical_score(terms, memory), reverse=True)
    ready = [memory for memory, _ in sorted(matches, key=score, reverse=True)]
    # 留一个未索引候选的位置，同时保留至少一个已经匹配到的向量候选。
    pending_budget = min(len(pending_matches), max(k - 1, 0), max(1, k - len(ready)))
    return pending_matches[:pending_budget] + ready[:k - pending_budget]


def get_lore_collection():
    """返回 lore collection（不存在会自动建）。"""
    client = chromadb.PersistentClient(path="data/chroma")
    return client.get_or_create_collection(name="lore")


def index_lore() -> None:
    """把全部 lore 索引进 Chroma，幂等（库里非空就跳过）。

    与 index_memory 的区别：这里要传 documents——lore 没有表，原文只能存
    Chroma，检索时直接取回。
    """
    col = get_lore_collection()
    if col.count() > 0:
        return
    col.add(
        ids=[str(x["id"]) for x in LORE],
        embeddings=[get_embedding(x["text"]) for x in LORE],
        documents=[x["text"] for x in LORE],
        metadatas=[{"category": x["category"]} for x in LORE],
    )
    print("lore 索引完成")


def search_lore(user_text: str, k: int = 3, *,
                embed: Callable[[str], list[float]] | None = None) -> list[dict]:
    """按语义找最相关的 k 条 lore，返回 [{"category":..., "text":...}]。

    category 有用：传闻要加"听人说"前缀，带分类 LLM 才知道哪条是传闻。
    """
    try:
        vector = (embed or get_embedding)(user_text)
        col = get_lore_collection()
        result = col.query(query_embeddings=[vector], n_results=k)
    except (OpenAIError, OSError, ValueError, TypeError) as exc:
        logger.warning("世界观向量检索暂时不可用（%s）", type(exc).__name__)
        terms = _terms(user_text)
        hits = [entry for entry in LORE if terms & _terms(entry["text"])]
        return sorted(hits, key=lambda entry: len(terms & _terms(entry["text"])), reverse=True)[:k]
    documents = result["documents"][0]
    metadatas = result["metadatas"][0]
    return [
        {"category": meta["category"], "text": text}
        for text, meta in zip(documents, metadatas)
    ]
