"""启动前迁移数据库、建立演示存档并索引 lore。"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

# 脚本不在包内，直接跑时要把项目根塞进 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from openai import OpenAIError
from sqlalchemy.orm import Session

# override=True：以项目根 .env 为准，防系统里的旧环境变量压住它
load_dotenv(override=True)

from app.memory.vectorstore import index_lore
from app.world.migrations import upgrade_database
from app.world.models import get_engine
from app.world.seed import seed


def bootstrap() -> None:
    """更新数据库结构，建立演示存档，准备世界观索引。"""
    engine = get_engine()
    upgrade_database(engine)
    with Session(engine) as session:
        seed(session)

    try:
        index_lore()
    except (OpenAIError, OSError, ValueError, TypeError):
        print("世界观向量暂未建立，使用文字匹配。")


def serve() -> None:
    """初始化完启动 Web 服务（uvicorn）。单 worker，原因见下。"""
    port = os.getenv("PORT", "8000")
    # 默认 127.0.0.1，这是浏览器能打开的地址。容器里由 compose 覆盖成 0.0.0.0
    # （容器必须绑所有网卡），但 0.0.0.0 本身访问不了，不能打给用户看。
    host = os.getenv("MNEMOSYNE_HOST", "127.0.0.1")
    # 走 sys.executable -m uvicorn 而不是直接调 uvicorn：前者不依赖 PATH，
    # 虚拟环境装出来的 uvicorn.exe 不一定在 PATH 上。
    os.environ.setdefault("MNEMOSYNE_INDEX_WORKER", "embedded")
    cmd = [sys.executable, "-m", "uvicorn", "app.api:app", "--host", host, "--port", port]
    # 每轮的排队仍由当前进程控制，服务以单 worker 启动。
    browse_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    print("[serve] 打开浏览器访问  http://%s:%s" % (browse_host, port), flush=True)

    if os.name == "nt":
        # Windows 上没有真正的 exec：os.execvp 会直接抛 OSError [Errno 22]
        # Invalid argument。改成起子进程并等它，Ctrl+C 照样能传下去。
        try:
            sys.exit(subprocess.call(cmd))
        except KeyboardInterrupt:
            sys.exit(0)

    # POSIX（容器走这条）：真替换进程，停止信号直达 uvicorn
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
