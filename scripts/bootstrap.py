"""启动前初始化：把"一穷二白的目录"变成一个能跑的世界（幂等）。

为什么需要它：`world.db` 和 `data/chroma` 都在 .gitignore 里——刚克隆下来的仓库
是没有数据的：库文件不存在、种子数据没有、26 条 lore 也没索引进向量库。
直接 `python main.py` 或起 uvicorn 会当场崩：perceive() 里 search_lore() 查一个
空 collection。（本地开发时这些文件早就在了，所以一直没暴露——Docker 把它暴露了。）

本脚本干三件事，每件都幂等、重复跑无害：
  1. 建表            —— get_engine() 自带 create_all
  2. 空库灌种子      —— 1 演示玩家 / 10 物品 / 1 任务（app/world/seed.py）
  3. lore 全量索引   —— 26 条世界观进 Chroma（index_lore 内部已幂等）

用法：
  .venv\\Scripts\\python.exe scripts/bootstrap.py           ← 只初始化（本地用）
  .venv\\Scripts\\python.exe scripts/bootstrap.py --serve   ← 初始化后起 Web 服务（容器用）

判"要不要灌种子"看的是**表里有没有数据**，不是看文件在不在：
容器第一次启动时 create_all 已经把空库文件建出来了，看文件会误判成"已有数据"。
"""

import argparse
import os
import sys
from pathlib import Path

# 允许 `python scripts/bootstrap.py` 这种直接跑法（脚本不在包内，得手动把项目根塞进 sys.path）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from sqlalchemy import select
from sqlalchemy.orm import Session

# override=True：和全项目一致，以项目根 .env 为准（防系统残留旧环境变量）
load_dotenv(override=True)

from app.memory.vectorstore import index_lore
from app.world.models import Player, Quest, get_engine
from app.world.seed import seed


def bootstrap() -> None:
    """建表 → 空库灌种子 → lore 索引。三步都幂等。"""
    engine = get_engine()          # 顺带建表（create_all 幂等）

    with Session(engine) as session:
        has_player = session.execute(select(Player).limit(1)).first() is not None
        has_quest = session.execute(select(Quest).limit(1)).first() is not None

    if not has_player:
        with Session(engine) as session:
            seed(session)
    elif not has_quest:
        # 半初始化状态（有玩家没任务）：只可能是手工改库留下的。
        # 这里**不能** seed——seed 会先清表，会把真实玩家一起冲掉。
        print("[warn] 库里已有玩家但没有任务行，跳过 seed；需要重置请手动删库重来")
    else:
        print("[skip] 世界状态已存在，跳过 seed")

    index_lore()                   # 内部幂等：collection 非空直接 return


def serve() -> None:
    """初始化完把当前进程换成 uvicorn（Web 版入口）。"""
    port = os.getenv("PORT", "8000")
    cmd = ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", port]
    # 注释：单 worker。会话柜 sessions 是**进程内字典**（app/api.py），
    # 多 worker 会让同一个 session_id 落到不同进程、历史互相看不见——要加
    # worker 得先把会话状态挪进数据库/Redis，别只改 --workers 数字。
    print("[serve] " + " ".join(cmd), flush=True)
    try:
        os.execvp(cmd[0], cmd)     # 换进程：容器收到停止信号时直达 uvicorn
    except FileNotFoundError:
        sys.exit("[error] 找不到 uvicorn，确认依赖装好了（pip install uvicorn）")


def main() -> None:
    parser = argparse.ArgumentParser(description="Mnemosyne 启动前初始化（幂等）")
    parser.add_argument("--serve", action="store_true",
                        help="初始化完成后启动 Web 服务（容器 CMD 用这个）")
    args = parser.parse_args()

    bootstrap()
    if args.serve:
        serve()


if __name__ == "__main__":
    main()
