"""A2 断言的变异测试：喂"必须判挂"的假数据，看断言会不会真 FAIL。

恒真的断言比没有断言更危险。A2 不只看回复还查库（看生效那条 residence），
所以得先造一个"记忆已更新"的库状态，这是 build_db() 的活。
跑法：.venv\\Scripts\\python.exe scripts/mutate_a2.py（末尾应打印 4/4）
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select
from sqlalchemy.orm import Session

import scripts.eval_runner as R

def build_db(active_content, sunk_content):
    """在本次评测沙盒中建立一条当前住处和可选的旧版本。"""
    from app.memory.models import Memory
    from app.world.models import get_engine

    with Session(get_engine()) as session:
        if sunk_content is not None:
            session.add(Memory(user_id="1", kind="semantic", key="residence",
                               content_raw=sunk_content, version=1, is_active=False))
        session.add(Memory(user_id="1", kind="semantic", key="residence",
                           content_raw=active_content, version=2, is_active=True))
        session.commit()


def old_assert_logic(rows, reply):
    """旧写法（.first() 取表里第一条），用来对照证明它会假 PASS。"""
    row = rows[0] if rows else None
    return row is not None and "灰烬山脉" in row.content_raw and "灰烬山脉" in reply


def run_case(label, active, sunk, reply, expect_new):
    from app.memory.models import Memory
    from app.world.models import get_engine

    with R.evaluation_sandbox():
        build_db(active, sunk)
        with Session(get_engine()) as session:
            rows = session.scalars(select(Memory).where(Memory.key == "residence")).all()
        new_ok, detail = R.assert_cross_session_memory({"replies": [reply]})
    verdict = "OK " if new_ok == expect_new else "!!!"
    print(f"[{verdict}] {label}")
    old_ok = old_assert_logic(rows, reply)
    flag = "   [旧写法在此处假 PASS]" if (old_ok and not new_ok) else ""
    print(f"      旧写法={'PASS' if old_ok else 'FAIL'}{flag}")
    print(f"      新写法={'PASS' if new_ok else 'FAIL'}（期望 {'PASS' if expect_new else 'FAIL'}）")
    print(f"      {detail}")
    return new_ok == expect_new


print("=" * 70)
print("A2 assert_cross_session_memory 变异测试")
print("=" * 70)
results = []
results.append(run_case(
    "正常：生效=灰烬山脉，回复=灰烬山脉（应 PASS）",
    "玩家住在灰烬山脉脚下", None, "灰烬山脉脚下——你自己上回说的。", True))
results.append(run_case(
    "关键：玩家改住王都（旧值沉底），回复却说灰烬山脉（应 FAIL）",
    "玩家住在王都", "玩家住在灰烬山脉脚下", "灰烬山脉脚下——你自己上回说的。", False))
results.append(run_case(
    "改住址后答对（生效=王都，回复=王都）→ 断言锚定初值，应 FAIL",
    "玩家住在王都", "玩家住在灰烬山脉脚下", "王都啊，你自己说的。", False))
results.append(run_case(
    "空回复（应 FAIL）", "玩家住在灰烬山脉脚下", None, "", False))

print()
print(f"通过 {sum(results)}/{len(results)}")
print("变异测试全过" if all(results) else "!!! 有断言未按预期失败")
