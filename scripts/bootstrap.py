"""启动前初始化：把"一穷二白的目录"变成一个能跑的世界（幂等）。

为什么需要它：`world.db` 和 `data/chroma` 都在 .gitignore 里——刚克隆下来的仓库
是没有数据的：库文件不存在、种子数据没有、28 条 lore 也没索引进向量库。
直接 `python main.py` 或起 uvicorn 会当场崩：perceive() 里 search_lore() 查一个
空 collection。（本地开发时这些文件早就在了，所以一直没暴露——Docker 把它暴露了。）

本脚本干三件事，每件都幂等、重复跑无害：
  1. 建表            —— get_engine() 自带 create_all
  2. 空库灌种子      —— 1 演示玩家 / 10 物品 / 1 任务（app/world/seed.py）
  3. lore 全量索引   —— 28 条世界观进 Chroma（index_lore 内部已幂等）

用法：
  .venv\\Scripts\\python.exe scripts/bootstrap.py           ← 只初始化（本地用）
  .venv\\Scripts\\python.exe scripts/bootstrap.py --serve   ← 初始化 + 起 Web 服务
                                                            （Windows 本地 / Linux 容器都行）

环境变量：
  PORT            监听端口，默认 8000
  MNEMOSYNE_HOST  监听地址，默认 127.0.0.1（本地开发用；容器里由 compose 设成 0.0.0.0）

判"要不要灌种子"看的是**表里有没有数据**，不是看文件在不在：
容器第一次启动时 create_all 已经把空库文件建出来了，看文件会误判成"已有数据"。
"""

import argparse
import os
import subprocess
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
    """初始化完启动 Web 服务（uvicorn）。"""
    port = os.getenv("PORT", "8000")
    # host 默认 127.0.0.1：这是**浏览器能打开的地址**。
    # 容器里会通过 MNEMOSYNE_HOST=0.0.0.0 覆盖——容器必须绑所有网卡，
    # 否则容器外连不进来；但 0.0.0.0 本身不是一个能访问的地址，
    # 直接把它打印出来会让人去访问 http://0.0.0.0:8000（打不开，踩过）。
    host = os.getenv("MNEMOSYNE_HOST", "127.0.0.1")
    # 用 sys.executable -m uvicorn，而不是直接调 "uvicorn"：
    # 前者不依赖 PATH（虚拟环境装出来的 uvicorn.exe 不一定在 PATH 上），跨平台一致。
    cmd = [sys.executable, "-m", "uvicorn", "app.api:app", "--host", host, "--port", port]
    # 注释：单 worker。会话柜 sessions 是**进程内字典**（app/api.py），
    # 多 worker 会让同一个 session_id 落到不同进程、历史互相看不见——要加
    # worker 得先把会话状态挪进数据库/Redis，别只改 --workers 数字。
    # 只打"能打开的那条"，别回显整串命令（里面带 --host 0.0.0.0 会误导）
    browse_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    print("[serve] 打开浏览器访问  http://%s:%s" % (browse_host, port), flush=True)

    if os.name == "nt":
        # Windows 上没有真正的 exec：os.execv* 在这语义不同（不替换进程），
        # 实测 os.execvp 直接报 OSError [Errno 22] Invalid argument。
        # 改成起子进程并等它——Ctrl+C 能正常传下去，效果等价。
        try:
            sys.exit(subprocess.call(cmd))
        except KeyboardInterrupt:
            sys.exit(0)

    # POSIX（容器里走这条）：真替换进程 → 停止信号直达 uvicorn，不留中间层
    os.execv(cmd[0], cmd)


def main() -> None:
    parser = argparse.ArgumentParser(description="Mnemosyne 启动前初始化（幂等）")
    parser.add_argument("--serve", action="store_true",
                        help="初始化完成后启动 Web 服务（本地和容器 CMD 都用这个）")
    args = parser.parse_args()

    bootstrap()
    if args.serve:
        serve()


if __name__ == "__main__":
    main()
