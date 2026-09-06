"""向量检索（memories + lore 两个 collection）。

记忆存两处：
  ① SQLite（memories 表）—— 存元数据（内容、key、版本……）
  ② Chroma（向量库）    —— 存向量（语义指纹），检索用
写入时两步走：add_memory 进 SQLite → index_memory 进 Chroma。
检索时：query 转向量 → Chroma 找语义相近的 → 按 id 回 SQLite 拿全文。

lore 存一处：纯文本无表，直接存 Chroma 的 documents 字段，检索直接拿原文。
两个 collection 分开 = 信息架构设计：来源不同（世界观 vs 玩家）、
生命周期不同（lore 不变 vs 记忆要沉底）、检索范围不同（问世界查 lore，问玩家查记忆）。

命名约定（2026-09-06 定稿）：保持你自己第一次写的命名，不再来回改。
"""

import os

import chromadb
from dotenv import load_dotenv
from openai import OpenAI
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.memory.models import Memory
from app.persona.lore import LORE
from app.world.models import get_engine

load_dotenv()


def get_embedding(text: str) -> list[float]:
    """一句话 → 1024 维向量。"""
    client = OpenAI(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key=os.getenv("DASHSCOPE_API_KEY"),
    )
    resp = client.embeddings.create(
        model="text-embedding-v3",
        input=text,
    )
    return resp.data[0].embedding


def get_collection():
    """返回 memories collection（不存在会自动建）。"""
    client = chromadb.PersistentClient(path="data/chroma")
    return client.get_or_create_collection(name="memories")


def index_memory(mem: Memory) -> None:
    """记忆对象 → 向量 + 元数据，写进 Chroma（让它能被语义检索到）。

    只存向量不存原文：记忆全文在 SQLite，检索后按 id 回表取。
    """
    col = get_collection()
    col.add(
        ids=[str(mem.id)],                    # Chroma 主键（必须字符串）
        embeddings=[get_embedding(mem.content_raw)],   # 语义指纹
        metadatas=[{"user_id": mem.user_id, "key": mem.key}],  # 隔离/过滤用
    )


def retrieve(query: str, user_id: str, k: int = 5) -> list[Memory]:
    """按语义找该玩家最相关的 k 条记忆，返回 Memory 对象列表。

    流程：玩家的话转向量 → Chroma 找语义相近的编号 → 回 SQLite 按编号取全文。
    """
    col = get_collection()
    result = col.query(
        query_embeddings=[get_embedding(query)],   # 按这个向量找相似的
        n_results=k,                               # 返回最像的 k 条
        where={"user_id": user_id},                # 只在该玩家的记忆里找
    )
    id_strs = result["ids"][0]                    # ["3", "7"] —— 字符串编号
    id_list = [int(s) for s in id_strs]           # [3, 7] —— 转回整数

    with Session(get_engine()) as session:
        return session.execute(
            select(Memory).where(Memory.id.in_(id_list), Memory.is_active == True)
        ).scalars().all()


# ══════════ lore 检索（第二个 collection）══════════


def get_lore_collection():
    """返回 lore collection（不存在会自动建）。"""
    client = chromadb.PersistentClient(path="data/chroma")
    return client.get_or_create_collection(name="lore")


def index_lore() -> None:
    """把 26 条 lore 全量索引进 Chroma（幂等：库里非空就跳过）。

    与 index_memory 的关键区别：这里传了 documents——
    lore 没有 SQLite 表，原文必须存在 Chroma 里，检索时直接取回。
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


def search_lore(user_text: str, k: int = 3) -> list[dict]:
    """按语义找最相关的 k 条 lore，返回 [{"category":..., "text":...}]。

    category 的用途：传闻类要按 taboo#4 加"听人说"前缀——检索结果带分类，
    LLM 才能知道哪条是传闻。
    """
    col = get_lore_collection()
    result = col.query(query_embeddings=[get_embedding(user_text)], n_results=k)
    documents = result["documents"][0]
    metadatas = result["metadatas"][0]
    return [
        {"category": meta["category"], "text": text}
        for text, meta in zip(documents, metadatas)
    ]
