"""临时跑批启动器：逐格跑消融矩阵。

为什么需要它（而不是直接 --grid）：
  1. 本环境的后台任务会被超时杀掉，无法一口气跑完 5 格 → 拆成"一格一个 JSON"，
     并让启动器**自动跳过已完成的格子**，被杀后重新拉起即可接着跑。
  2. 日志由 python 自己写 UTF-8 文件，绕开 PowerShell 管道把中文按 GBK 解码的乱码。
  3. 必须串行：5 格共用一个全局 Chroma（data/chroma）与 data/sandbox/{场景}，
     并行会互相污染。

用法：python scripts/_grid_run.py [格名...]   （不传则跑全部 5 格）
"""
import json
import os
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(BASE)
sys.path.insert(0, BASE)

from scripts.eval_runner import ABLATION_GRID, REPEAT, ablation_ids

IDS = ",".join(ablation_ids())
OUT_DIR = "data/reports/ablation"
os.makedirs(OUT_DIR, exist_ok=True)

master = open("data/reports/_grid_master.log", "a", encoding="utf-8", buffering=1)
master.write(f"\n########## 启动 {time.strftime('%Y-%m-%d %H:%M:%S')} "
             f"pid={os.getpid()} ##########\n")

names = sys.argv[1:] or list(ABLATION_GRID)
for name in names:
    out = f"{OUT_DIR}/{name}.json"
    if os.path.exists(out):
        try:
            json.load(open(out, encoding="utf-8"))
            master.write(f"[skip] {name} 已有完整结果，跳过\n")
            continue
        except Exception:
            master.write(f"[warn] {name} 的 JSON 损坏，重跑\n")
    cmd = [sys.executable, "-u", "scripts/eval_runner.py", "--ablation", name,
           "--only", IDS, "--repeat", str(REPEAT),
           "--out", out, "--label", f"ablation:{name}"]
    master.write(f"\n[start] {name} {time.strftime('%H:%M:%S')} cfg={ABLATION_GRID[name]}\n")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    with open(f"data/reports/_grid_{name}.log", "w", encoding="utf-8") as lg:
        rc = subprocess.call(cmd, stdout=lg, stderr=subprocess.STDOUT, env=env)
    master.write(f"[end]   {name} exit={rc} {time.strftime('%H:%M:%S')}\n")

master.write(f"ALL_DONE {time.strftime('%H:%M:%S')}\n")
