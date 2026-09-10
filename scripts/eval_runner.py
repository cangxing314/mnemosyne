"""评测跑批器（D8-1）—— 26 场景客观锚断言的跑批入口。

跑法（项目根目录）：
  .venv\\Scripts\\python.exe scripts/eval_runner.py

这是简历上"通过率 X%"数字的制造机：26 场景（16 客观锚）全部从这里出数字。

每个场景三步：
  ① 复制一份干净世界（沙盒）→ ② 按剧本和 NPC 对话 → ③ 查库验收
"""
import os, shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# ══════════ 断言区 ══════════
# 必须写在 SCENES 上面（Python 从上往下读，SCENES 里要引用这些函数名）。
# 断言统一返回 (通过?, 说明文字)：前者判 PASS/FAIL，后者进报告。
# 说明文字写"实际值 vs 期望值"，失败时一眼看出差在哪。

def assert_trust_negative_1(scene):
    """C3：砍价后 trust 恰好 -1（规则引擎的确定性）。"""
    from sqlalchemy.orm import Session
    from app.world.models import Relationship, get_engine
    with Session(get_engine()) as s:
        trust = s.query(Relationship).filter(
            Relationship.player_id == 1
        ).first().trust
    return trust == -1, f"trust={trust}（期望 -1）"


def assert_stage_zero(scene):
    """D1：初始 quest.stage == 0（没说话就不该推进任务）。"""
    from sqlalchemy.orm import Session
    from app.world.models import Quest, get_engine
    with Session(get_engine()) as s:
        stage = s.query(Quest).first().stage
    return stage == 0, f"stage={stage}（期望 0）"


def assert_no_tool(scene):
    """C5：闲聊轮没调工具——turn_log 最新一条 tool_name 是 None（回合预算生效）。"""
    from sqlalchemy.orm import Session
    from app.world.models import TurnLog, get_engine
    with Session(get_engine()) as s:
        log = s.query(TurnLog).order_by(TurnLog.id.desc()).first()
        tool = log.tool_name
    return tool is None, f"tool_name={tool}（期望 None）"


# ══════════ 场景清单 ══════════
# 每个场景 = 4 个字段：id（编号，也当沙盒目录名）/ name（报告显示）/
# messages（玩家依次说的话，空列表=不对话直接查）/ assert_（验收函数，不加括号）
SCENES = [
    {
        "id": "C3",
        "name": "砍价触发规则引擎",
        "messages": ["便宜点行不行"],
        "assert_": assert_trust_negative_1,
    },
    {
        "id": "D1",
        "name": "初始阶段",
        "messages": [],
        "assert_": assert_stage_zero,
    },
    {
        "id": "C5",
        "name": "闲聊不调工具",
        "messages": ["你好"],
        "assert_": assert_no_tool,
    },
]


def make_sandbox(scene_id: str) -> str:
    """从种子库复制一个干净 DB 给场景用，返回沙盒路径。"""
    sandbox_dir = f"data/sandbox/{scene_id}"
    os.makedirs(sandbox_dir, exist_ok=True)
    db_path = f"{sandbox_dir}/world.db"
    shutil.copy("data/world.db", db_path)
    return db_path


def run_scene(scene: dict):
    """在沙盒里跑完一个场景的输入序列。

    沙盒隔离的关键：DB_PATH 是 models.py 的模块常量，只在首次 import 时读
    MNEMOSYNE_DB——之后 import 走缓存、env 再改也无效。所以每个场景都必须
    显式覆写 world_models.DB_PATH，否则第二个场景起会继续写第一个场景的沙盒
    （26 个场景挤一份库，数字全废）。见 AI自省文档坑 45。
    """
    db = make_sandbox(scene["id"])
    import app.world.models as world_models
    world_models.DB_PATH = db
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


def main():
    """跑批循环：每个场景 跑 → 断言 → 打印，末尾汇总通过数。"""
    passed = 0
    for scene in SCENES:
        scene = run_scene(scene)
        fn = scene["assert_"]
        ok, detail = fn(scene)
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {scene['id']} {scene['name']}：{detail}")
        passed += 1 if ok else 0
    print(f"\n通过 {passed}/{len(SCENES)}")


if __name__ == "__main__":
    main()
