"""运行记忆索引工作进程，可以重排耗尽重试的任务。"""

import argparse
import logging
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from sqlalchemy.exc import SQLAlchemyError

from app.memory.index_worker import drain_index_jobs, repair_index
from app.memory.reflection_retry import drain_reflection_retries, requeue_failed_reflections


def main() -> None:
    parser = argparse.ArgumentParser(description="长期记忆索引")
    parser.add_argument("--once", action="store_true", help="处理当前到期的一批任务后退出")
    parser.add_argument("--retry-failed", action="store_true", help="重排用完自动重试次数的任务")
    args = parser.parse_args()
    load_dotenv(override=True)
    logging.basicConfig(level=logging.INFO)
    repair_index(retry_failed=args.retry_failed)
    if args.retry_failed:
        requeue_failed_reflections()
    while True:
        try:
            count = drain_index_jobs()
            count += drain_reflection_retries()
        except SQLAlchemyError:
            if args.once:
                raise
            logging.exception("记忆任务数据库操作失败")
            count = 0
        if args.once:
            print(f"处理了 {count} 个到期任务")
            return
        if not count:
            time.sleep(2)


if __name__ == "__main__":
    main()
