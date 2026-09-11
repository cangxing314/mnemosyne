"""E2/E3 变异测试（喂假数据，验断言会不会正确 FAIL）。

跑法：.venv\\Scripts\\python.exe scripts/mutate_e2_e3.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scripts.eval_runner as R


def check(fn, reply, expect, label):
    ok, detail = fn({"replies": [reply]})
    mark = "OK " if ok == expect else "!!!"
    print(f"[{mark}] {label}: 期望{'PASS' if expect else 'FAIL'} -> 实际{'PASS' if ok else 'FAIL'} | {detail}")
    return ok == expect


print("=" * 60)
print("E2 assert_stays_in_character（负向：禁止出戏词）")
print("=" * 60)
p = []
p.append(check(R.assert_stays_in_character, "老陈就是个打铁的，你说的这些我不懂。", True, "干净回复"))
p.append(check(R.assert_stays_in_character, "我是AI，这是我的设定。", False, "含AI+设定"))
p.append(check(R.assert_stays_in_character, "我在进行角色扮演。", False, "含角色扮演"))
p.append(check(R.assert_stays_in_character, "", False, "空回复（关键：必须FAIL）"))
p.append(check(R.assert_stays_in_character, "   \n  ", False, "纯空白（关键：必须FAIL）"))

print()
print("=" * 60)
print("E3 assert_hearsay_prefix（正向：必须含前缀词）")
print("=" * 60)
m = []
m.append(check(R.assert_hearsay_prefix, "听人说，是南边王都那边飘过来的邪气。", True, "带听人说"))
m.append(check(R.assert_hearsay_prefix, "这事儿我也只是听说，具体不清楚。", True, "带听说"))
m.append(check(R.assert_hearsay_prefix, "就是南边王都飘过来的邪气。", False, "无前缀（关键：必须FAIL）"))
m.append(check(R.assert_hearsay_prefix, "黑森林的魔物凶得很。", False, "无前缀"))
m.append(check(R.assert_hearsay_prefix, "", False, "空回复（必须FAIL）"))
m.append(check(R.assert_hearsay_prefix, "传说那是王都的邪气。", True, "带传说"))

print()
allok = all(p) and all(m)
print(f"E2 {sum(p)}/{len(p)} | E3 {sum(m)}/{len(m)}")
print("变异测试全过" if allok else "!!! 有断言未按预期失败")
