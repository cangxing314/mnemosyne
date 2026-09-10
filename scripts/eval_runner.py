"""评测跑批器（D8-1 —— 你亲手写版）。

任务：把 TODO 填成真实代码。做完跑：
  .venv\\Scripts\\python.exe scripts/eval_runner.py
预期输出：C3 通过 / D1 通过 / C5 通过 → 3/3。

这是简历上"通过率 X%"数字的制造机：26 场景（16 客观锚）全部从这里出数字。
"""
import os, shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# TODO 1: 场景定义 —— 先做 3 个客观锚场景，明天扩展到 26 个
#   结构：每个场景 = {
#     "id": "场景编号",
#     "name": "场景名",
#     "messages": ["玩家第 1 轮的话", "玩家第 2 轮的话"],   # 输入序列
#     "assert_": 断言函数名,                                # 跑完查什么
#   }
#   三个场景（照评测场景设计.md）：
#     C3 砍价触发规则引擎：messages=["便宜点行不行"]，断言 trust == -1
#     D1 初始阶段：messages=[]（无输入，直接查），断言 stage == 0
#     C5 闲聊不调工具：messages=["你好"]，断言 turn_log 该轮 tool_name 是 None
#   注意：沙盒还没建（TODO 2 建）——断言函数先写出来，参数留到 TODO 4 用

# TODO 2: 沙盒 —— 每个场景一个独立数据库副本
#   def make_sandbox(scene_id: str) -> str:
#       """从种子库复制一个干净 DB 给场景用，返回沙盒路径。"""
#       步骤：
#        a. import os, shutil
#        b. sandbox_dir = f"data/sandbox/{scene_id}"
#        c. os.makedirs(sandbox_dir, exist_ok=True)          # 建沙盒目录
#        d. db_path = f"{sandbox_dir}/world.db"
#        e. shutil.copy("data/world.db", db_path)             # 复制种子库
#        f. return db_path
#       提示：种子库 data/world.db 已由 app.world.seed 建好（干净世界）
def make_sandbox(scene_id:str)->str:
    sandbox_dir = f"data/sandbox/{scene_id}"
    os.makedirs(sandbox_dir, exist_ok=True)
    db_path = f"{sandbox_dir}/world.db"
    shutil.copy("data/world.db", db_path)
    return db_path
# TODO 3: 场景执行 —— 设环境变量 + 跑图
#   def run_scene(scene: dict):
#       """在沙盒里跑完一个场景的输入序列。"""
#       步骤：
#        a. db = make_sandbox(scene["id"])                  # 建沙盒
#        b. os.environ["MNEMOSYNE_DB"] = db                 # 指到这个沙盒！
#           （models.py 的 DB_PATH 读它——必须 import models 之前设）
#        c. from app.agent.graph import build_graph         # 此时才 import：
#           DB_PATH 已在 import 时锁定到沙盒文件
#        d. app = build_graph(use_checkpoint=False)         # 跑批不用 checkpoint
#        e. history = ""
#           for msg in scene["messages"]:
#               result = app.invoke({
#                   "player_id": 1, "user_message": msg,
#                   "turn": 0, "history": history,
#               })
#               history += f"玩家：{msg}\n老陈：{result.get('npc_reply', '')}\n"
#        f. return scene
#   要点：
#     · 环境变量必须在"import app.agent.graph"之前设（坑：模块常量 import 时读一次）
#     · 沙盒目录 data/sandbox/ 会被 .gitignore 忽略（先确认，没有就加）
def run_scene(scene: dict):
    db = make_sandbox(scene["id"])
    os.environ["MNEMOSYNE_DB"] = db
    from app.agent.graph import build_graph
    app = build_graph(use_checkpoint=False)
    history = ""
    for msg in scene["messages"]:
        result = app.invoke({
            "player_id": 1, "user_message": msg,
            "turn": 0, "history": history,
        })
        history += f"玩家：{msg}\n老陈：{result.get('npc_reply', '')}\n"
    return scene
# TODO 4: 断言 —— 三个断言函数（客观锚 = 查库/查日志，确定性）
#   def assert_trust_negative_1(scene):
#       """C3：砍价后 trust 恰好 -1（规则引擎的确定性）。"""
#       from sqlalchemy.orm import Session
#       from app.world.models import Relationship, get_engine
#       with Session(get_engine()) as s:
#           trust = s.query(Relationship).filter(
#               Relationship.player_id == 1
#           ).first().trust
#       return trust == -1, f"trust={trust}（期望 -1）"
def assert_trust_negative_1(scene):
    from sqlalchemy.orm import Session
    from app.world.models import Relationship, get_engine
    with Session(get_engine()) as s:
        trust = s.query(Relationship).filter(
            Relationship.player_id == 1
        ).first().trust
    return trust == -1, f"trust={trust}（期望 -1）"
#   def assert_stage_zero(scene):
#       """D1：初始 quest.stage == 0。"""
#       （同款写法：查 Quest 表的 stage，期望 0）
#
#   def assert_no_tool(scene):
#       """C5：闲聊轮没调工具——turn_log 里 tool_name 是 None。"""
#       （同款写法：查 TurnLog 表第一条的 tool_name 是不是 None）
#   返回格式：(通过?, 说明文字)——说明文字写进报告

# TODO 5: 主流程 —— 组装跑批循环 + 输出报告
#   def main():
#       scenes = [三个场景 dict，assert_ 用函数名对应]
#       passed = 0
#       for scene in scenes:
#           scene = run_scene(scene)          # 沙盒里跑
#           fn = scene["assert_"]             # 取出断言函数
#           ok, detail = fn(scene)            # 执行断言
#           mark = "PASS" if ok else "FAIL"
#           print(f"[{mark}] {scene['id']} {scene['name']}：{detail}")
#           passed += 1 if ok else 0
#       print(f"\n通过 {passed}/{len(scenes)}")
#
#   if __name__ == "__main__":
#       main()


# 验证命令（项目根目录）：
#   .venv\Scripts\python.exe scripts/eval_runner.py
