"""记忆向量检索（D3c-1）。

记忆存两处：
  ① SQLite（memories 表）—— 存元数据（内容、key、版本……）
  ② Chroma（向量库）    —— 存向量（语义指纹），检索用
写入时两步走：add_memory 进 SQLite → index_memory 进 Chroma。
检索时：query 转向量 → Chroma 找语义相近的 → 按 id 回 SQLite 拿全文。

命名约定（2026-09-06 定稿）：保持你自己第一次写的命名，不再来回改。
"""

import os

import chromadb
from dotenv import load_dotenv
from openai import OpenAI
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.memory.models import Memory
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
    """记忆对象 → 向量 + 元数据，写进 Chroma（让它能被语义检索到）。"""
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
            select(Memory).where(Memory.id.in_(id_list),Memory.is_active == True)
        ).scalars().all()
