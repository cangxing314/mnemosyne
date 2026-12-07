"""逐格跑消融矩阵，支持断点续跑。

每格单独写一个 JSON，中断后重新拉起会跳过已跑完的格。不传参数跑全部 5 格。
"""
import json
import os
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(BASE)
sys.path.insert(0, BASE)

from app.agent.config import turn_config
from scripts.eval_runner import ABLATION_GRID, REPEAT, SCORING_VERSION, VERSIONED_REPORT_DIR, ablation_ids

IDS = ",".join(ablation_ids())
OUT_DIR = VERSIONED_REPORT_DIR / "ablation"
OUT_DIR.mkdir(parents=True, exist_ok=True)

master = open(OUT_DIR / "_grid_master.log", "a", encoding="utf-8", buffering=1)
master.write(f"\n########## 启动 {time.strftime('%Y-%m-%d %H:%M:%S')} "
             f"pid={os.getpid()} ##########\n")

names = sys.argv[1:] or list(ABLATION_GRID)
for name in names:
    out = f"{OUT_DIR}/{name}.json"
    if os.path.exists(out):
        try:
            with open(out, encoding="utf-8") as report:
                payload = json.load(report)
            if (isinstance(payload, dict) and payload.get("scenario_ids") == ablation_ids()
                    and payload.get("scoring_version") == SCORING_VERSION
                    and payload.get("ablation") == turn_config(ABLATION_GRID[name])
                    and payload.get("completed_runs") == len(ablation_ids()) * REPEAT
                    and payload.get("infra_errors") == 0):
                master.write(f"[skip] {name} 已有完整结果，跳过\n")
                continue
        except (OSError, ValueError):
            pass
        master.write(f"[warn] {name} 的报告不完整或与当前配置不符，重跑\n")
    cmd = [sys.executable, "-u", "scripts/eval_runner.py", "--ablation", name,
           "--only", IDS, "--repeat", str(REPEAT),
           "--out", out, "--label", f"ablation:{name}"]
    master.write(f"\n[start] {name} {time.strftime('%H:%M:%S')} cfg={ABLATION_GRID[name]}\n")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    with open(OUT_DIR / f"_grid_{name}.log", "w", encoding="utf-8") as lg:
        rc = subprocess.call(cmd, stdout=lg, stderr=subprocess.STDOUT, env=env)
    master.write(f"[end]   {name} exit={rc} {time.strftime('%H:%M:%S')}\n")

master.write(f"ALL_DONE {time.strftime('%H:%M:%S')}\n")
