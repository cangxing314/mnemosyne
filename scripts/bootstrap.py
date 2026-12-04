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
    if engine.url.get_backend_name() == "sqlite" and engine.url.database not in (None, "", ":memory:"):
        if not engine.url.query.get("uri"):
            Path(engine.url.database).parent.mkdir(parents=True, exist_ok=True)
    upgrade_database(engine)
    with Session(engine) as session:
        seed(session)

    if not os.getenv("DASHSCOPE_API_KEY", "").strip():
        print("使用文字检索世界观。")
        return
    try:
        index_lore()
    except (OpenAIError, OSError, ValueError, TypeError):
        print("世界观向量暂未建立，使用文字匹配。")


def serve(port_override: int | None = None) -> None:
    """初始化完启动 Web 服务（uvicorn）。单 worker，原因见下。"""
    port = str(port_override) if port_override is not None else os.getenv("PORT", "8000")
    # 默认 127.0.0.1，这是浏览器能打开的地址。容器里由 compose 覆盖成 0.0.0.0
    # （容器必须绑所有网卡），但 0.0.0.0 本身访问不了，不能打给用户看。
    host = os.getenv("MNEMOSYNE_HOST", "127.0.0.1")
    # 走 sys.executable -m uvicorn 而不是直接调 uvicorn：前者不依赖 PATH，
    # 虚拟环境装出来的 uvicorn.exe 不一定在 PATH 上。
    if os.getenv("DASHSCOPE_API_KEY", "").strip():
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
    parser.add_argument("--port", type=int, help="覆盖 Web 端口，默认读取 PORT 或使用 8000")
    args = parser.parse_args()
    if args.port is not None and (not args.serve or not 1 <= args.port <= 65535):
        parser.error("--port 需与 --serve 一起使用，范围为 1 到 65535")
    model_key = os.getenv("MNEMOSYNE_API_KEY") or os.getenv("DEEPSEEK_API_KEY") or ""
    if args.serve and not model_key.strip():
        parser.error("请在项目根目录的 .env 填写 DEEPSEEK_API_KEY 或 MNEMOSYNE_API_KEY")

    bootstrap()
    if args.serve:
        serve(args.port)


if __name__ == "__main__":
    main()
