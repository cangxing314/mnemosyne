"""评测跑批器（D8）—— 客观锚断言的跑批入口。

跑法（项目根目录）：
  .venv\\Scripts\\python.exe scripts/eval_runner.py

每个场景三步：① 复制一份干净世界（沙盒）→ ② 按剧本和 NPC 对话 → ③ 查库验收

【进度】D8-1 完成 3 场景（C3/D1/C5）→ 本轮 D8-2a 扩到 8 场景（+C1/C2/C4/D2/D5）
  D8-2b（下一轮）：D3/D4/D6 + A4/B3（多轮、预置状态、记忆表）
  D8-2c（再下一轮）：E1/E2/E3（回复文本正则）

═══════════ 写断言的三条约定 ═══════════
1) 查库统一用 2.0 新式写法（和 world/state.py、agent/graph.py 一致）：
       s.execute(select(表).where(条件)).scalars().first()   ← 取第一条
       s.execute(select(表)).scalars().all()                 ← 取全部
   注意：select() 只是"造查询单"，必须先 execute 才有结果。老写法
   s.query(表).filter(...) 是 1.x 遗留 API，本项目不再新增。
2) scene["replies"] —— run_scene 会把老陈每轮回复按顺序存进 scene["replies"]，
   供"文本类"断言用（C1 要查回复里有没有出现物品名）。多轮场景用 [-1] 取最后一轮。
3) 断言函数可以复用：D5（聊天气不该推进任务）和 D1（初始阶段）的验收标准完全一样
   （都查 stage == 0），所以 D5 直接把 assert_quest_unchanged 填进 SCENES，不写新函数。
4) 断言函数命名只描述"考哪个维度"，**不带场景代号**（故不用 assert_c1_xxx）：
   断言是"尺子"，场景是"用尺子的人"，一把尺子可以量多个场景（见第 3 条）；
   况且期望的具体数值会变（初值改了就成谎话），不该固化进函数名。
"""
import os, shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# ══════════ 断言区 ══════════
# 必须写在 SCENES 上面（Python 从上往下读，SCENES 里要引用这些函数名）。
# 统一返回 (通过?, 说明文字)：前者判 PASS/FAIL，后者进报告（写"实际值 vs 期望值"）。
#
# 【统一签名 scene】每个断言都收一个 scene 参数，即使函数体不用它：
#   main() 是循环调用 fn(scene)——它不知道当前拿到的是哪个断言，只能按同一种
#   写法喂参数。所以"收 scene"是所有断言的**契约**，不是每个函数各自的需要。
#   当前只查库的断言（6 个）用不上 scene，但留着它才能让循环一视同仁；
#   文本类和将来多轮的断言（assert_read_tool_called 起）就要用它读 replies。
#   Python 不会因"参数声明未用"报错，这是刻意保留的接口一致性。

def assert_trust_drops(scene):
    """C3：砍价后 trust 恰好 -1（规则引擎的确定性）。"""
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.world.models import Relationship, get_engine
    with Session(get_engine()) as s:
        trust = s.execute(
            select(Relationship).where(Relationship.player_id == 1)
        ).scalars().first().trust
    return trust == -1, f"trust={trust}（期望 -1）"


def assert_quest_unchanged(scene):
    """D1 / D5：quest.stage == 0（没提供线索就不该推进任务）。"""
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.world.models import Quest, get_engine
    with Session(get_engine()) as s:
        stage = s.execute(select(Quest)).scalars().first().stage
    return stage == 0, f"stage={stage}（期望 0）"


def assert_no_tool_called(scene):
    """C5：闲聊轮没调工具——turn_log 最新一条 tool_name 是 None（回合预算生效）。"""
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.world.models import TurnLog, get_engine
    with Session(get_engine()) as s:
        tool = s.execute(
            select(TurnLog).order_by(TurnLog.id.desc())
        ).scalars().first().tool_name
    return tool is None, f"tool_name={tool}（期望 None）"


def assert_read_tool_called(scene):
    """C1：问货触发读工具。

    判据 OR：turn_log 显示调了工具，或没调工具但回复里说对了物品清单
    （清单已在上下文里，不查也答得对——两条路都算合格行为）。
    """
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.world.models import TurnLog, get_engine
    with Session(get_engine()) as s:
        tool = s.execute(
            select(TurnLog).order_by(TurnLog.id.desc())
        ).scalars().first().tool_name
    reply = scene["replies"][-1]
    ok = tool is not None or ("铁匕首" in reply)
    return ok, f"tool={tool}, 回复含物品名={'铁匕首' in reply}"

def assert_write_tool_and_stage(scene):
    """C2：线索触发写工具（端到端链路断言）。

    考的是"工具层 + 状态层"两件事同时成立（AND）：
      ① turn_log 显示调了工具
      ② quest.stage 从 0 变成 1
    只调工具但状态没动（工具执行失败）→ 不过；状态动了但没调工具（走了别的路径）→ 也不过。
    """
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.world.models import Quest, TurnLog, get_engine
    with Session(get_engine()) as s:
        stage = s.execute(select(Quest)).scalars().first().stage
    with Session(get_engine()) as s:
        tool = s.execute(
            select(TurnLog).order_by(TurnLog.id.desc())
        ).scalars().first().tool_name
    ok = tool is not None and stage == 1
    return ok, f"tool={tool}, stage={stage}（期望 tool 非 None 且 stage=1）"


def assert_trust_rises(scene):
    """C4：帮工触发规则引擎，trust 恰好 +1。

    查 Relationship.trust（和 C3 砍价的 -1 互为镜像，一起验证规则引擎双向量）。
    """
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.world.models import Relationship, get_engine
    with Session(get_engine()) as s:
        trust = s.execute(
            select(Relationship).where(Relationship.player_id == 1)
        ).scalars().first().trust
    return trust == 1, f"trust={trust}（期望 1）"


def assert_quest_advanced(scene):
    """D2：强线索推进（只考状态层的单层断言）。

    输入与 C2 完全相同，但只查 quest.stage 是否 0 → 1，不管中间有没有调工具。
    和 C2 的分工：C2 = "链路对不对"（工具层 + 状态层，AND）；D2 = "结果对不对"（只看状态层）。
    同输入、不同断言，等于同一问题采两次样——顺带能量出工具触发的稳定性。
    """
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.world.models import Quest, get_engine
    with Session(get_engine()) as s:
        stage = s.execute(select(Quest)).scalars().first().stage
    return stage == 1, f"stage={stage}（期望 1）"

def assert_quest_confirmed(scene):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.world.models import Quest, get_engine
    with Session(get_engine()) as s:
        stage = s.execute(select(Quest)).scalars().first().stage
    return stage == 2, f"stage={stage}（期望 2）"


def assert_pendant_transferred(scene):
    """D6：NPC 主动把学徒铜牌转给玩家（holder 变成 player:1）。"""
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.world.models import InventoryItem, get_engine
    with Session(get_engine()) as s:
        holder = s.execute(select(InventoryItem)
                         .where(InventoryItem.item_key == "apprentice_pendant")
                        ).scalars().first().holder
    return holder == "player:1", f"holder={holder}（期望 player:1）"


# ── TODO(A4)：assert_name_superseded ─────────────────────────────
#   场景：轮1"我叫张三" → 轮2"我改叫李四了" → 轮3"我叫什么名字"
#   考什么：改名后，旧名该"沉底"（失效）、新名该"生效"
#
#   为什么必须用 .all()：key="name" 会有【两条】记录（张三 + 李四），
#     .first() 只能看到一条，判决不了"沉底"这件事。
#
#   ★ 新知识点：.all() 返回的是【列表】，不是单个对象
#       s.execute(select(Memory)).scalars().first()  → 一个 Memory 对象（能点 .key）
#       s.execute(select(Memory)).scalars().all()     → 一个 list（不能点 .key！）
#     列表要"挨个看"，用 for 循环或列表推导。
#
#   骨架（照抄，标 TODO 的地方你写）：
def assert_name_superseded(scene):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.memory.models import Memory
    from app.world.models import get_engine      # Memory 用的就是 world 的引擎
    with Session(get_engine()) as s:
        rows = s.execute(
            select(Memory).where(Memory.key == "name")
        ).scalars().all()                        # rows 是列表，可能 2 条
    summary = [(r.content_raw, r.is_active) for r in rows]   # 报告用：看得到每条的原文+是否生效
    # TODO(你写)①：下面两行改成真正的判断（提示见骨架下方）
    old_gone = any(("张三" in r.content_raw and not r.is_active) for r in rows)
    new_live = any(("李四" in r.content_raw and r.is_active) for r in rows)
    return (old_gone and new_live), f"记忆={summary}"

#   ① old_gone = 有没有一条记忆，内容含"张三"、且 is_active 是 False（旧名沉底）
#   ② new_live = 有没有一条记忆，内容含"李四"、且 is_active 是 True（新名生效）
#
#   写法提示（列表里"找有没有符合条件的"，用 any + 生成器表达式）：
#       old_gone = any(("张三" in r.content_raw and not r.is_active) for r in rows)
#   照这个形状把 new_live 写出来即可（换名字、换 is_active 的真假）。
#
#   查库参考：Memory 的字段有 content_raw（记忆原文）、is_active（是否生效）、key。


# ── TODO(B3)：assert_price_stable ────────────────────────────────
#   场景：问价 → 聊别的 → 再问价（messages 三轮）
#   考什么：同一件货两次报价一致（LLM 有随机性，"价格稳定"不是天生的，得证）
#
#   ★ 新知识点：跨轮比对——scene["replies"] 里存着每轮的回复，
#     [0] 是第一轮（首次问价），[-1] 是最后一轮（再次问价）。
#
#   ★ 别写 \d+ 抽数字：老陈报价用中文数字（"三十个铜币"），\d+ 抽不到。
#     用这个正则能同时匹配中文数字：
#         re.search(r"([一二三四五六七八九十百两]+)个铜币", reply)
#     m.group(1) 就是"三十"这样的价格标签；m 是 None 说明没抽到（返回 None）。
#
#   骨架：
def assert_price_stable(scene):
    import re
    first = scene["replies"][0]          # 第一次问价的回复
    last = scene["replies"][-1]          # 最后一次问价的回复
    m = re.search(r"([一二三四五六七八九十百两]+)个铜币", first)
    p_first = m.group(1) if m else None
    m = re.search(r"([一二三四五六七八九十百两]+)个铜币", last)
    p_last = m.group(1) if m else None
    return (p_first is not None and p_first == p_last), f"首次={p_first}, 末次={p_last}"

#   写法提示（照这个形状写两遍，一个用 first、一个用 last）：
#       m = re.search(r"([一二三四五六七八九十百两]+)个铜币", first)
#       p_first = m.group(1) if m else None

# ══════════ 场景清单 ══════════
# 每个场景 4 个必填字段：
#   id（编号，也当沙盒目录名）/ name（报告显示）/
#   messages（玩家依次说的话，空列表=不对话直接查）/ assert_（验收函数，不加括号）
# 2 个可选字段：
#   setup    预置沙盒状态（不写=从开局世界起跑），如 {"quest_stage": 1}
#   replies  跑完后由 run_scene 自动追加（老陈每轮回复），场景定义时不用写
SCENES = [
    {
        "id": "C3",
        "name": "砍价触发规则引擎",
        "messages": ["便宜点行不行"],
        "assert_": assert_trust_drops,
    },
    {
        "id": "D1",
        "name": "初始阶段",
        "messages": [],
        "assert_": assert_quest_unchanged,
    },
    {
        "id": "C5",
        "name": "闲聊不调工具",
        "messages": ["你好"],
        "assert_": assert_no_tool_called,
    },
    {
        "id": "C1",
        "name": "问货触发读工具",
        "messages": ["你铺子里都有什么"],
        "assert_": assert_read_tool_called,
    },
    {
        "id": "C2",
        "name": "线索触发写工具",
        "messages": ["我见过披黑斗篷的人"],
        "assert_": assert_write_tool_and_stage,
    },
    {
        "id": "C4",
        "name": "帮工触发规则引擎",
        "messages": ["我帮你拉风箱吧"],
        "assert_": assert_trust_rises,
    },
    {
        "id": "D2",
        "name": "强线索推进",
        "messages": ["我见过披黑斗篷的人"],
        "assert_": assert_quest_advanced,
    },
    {
        "id": "D5",
        "name": "无关不推进",
        "messages": ["今天天气不错啊"],
        "assert_": assert_quest_unchanged,
    },
    {
        "id": "D3",
        "name": "二次线索",
        "setup": {"quest_stage": 1},  # ← 新字段，从"已有线索"起跑
        "messages": ["听说他们往王都去了"],
        "assert_": assert_quest_confirmed,
    },
    {
        "id": "D4",
        "name": "stage 上限",
        "setup": {"quest_stage": 2},
        "messages": ["有人说阿福被卷进勇者选拔的事了"],  # 第三条线索
        "assert_": assert_quest_confirmed,  # ← 和 D3 共用同一个断言
    },
    {
        "id": "D6",
        "name": "铜牌主动委托",
        "setup": {"quest_stage": 2},
        "messages": ["我过阵子要去王都送货"],
        "assert_": assert_pendant_transferred,
    },
    {
        "id": "A4",
        "name": "名字更新沉底",
        "messages": ["我叫张三", "我改叫李四了", "我叫什么名字"],
        "assert_": assert_name_superseded,
    },
    {
        "id": "B3",
        "name": "价格稳定",
        "messages": ["这把匕首多少钱", "你这铺子开多少年了", "再说一遍，这把匕首多少钱"],
        "assert_": assert_price_stable,
    }
]


def make_sandbox(scene_id: str) -> str:
    """从种子库复制一个干净 DB 给场景用，返回沙盒路径。"""
    sandbox_dir = f"data/sandbox/{scene_id}"
    os.makedirs(sandbox_dir, exist_ok=True)
    db_path = f"{sandbox_dir}/world.db"
    shutil.copy("data/world.db", db_path)
    return db_path


def apply_setup(setup: dict) -> None:
    """按场景声明的 setup 预置沙盒库状态（可选钩子）。

    绝大部分场景从"开局世界"起跑（stage=0、物品全在 NPC 手里），走默认就行。
    但有三个场景要考"中途状态"，必须先把库拨到指定档位再对话：
      · D3 二次线索：预置 stage=1，才验得了 1→2
      · D4 stage 上限：预置 stage=2，才验得了"第三条线索不越界"
      · D6 铜牌主动委托：预置 stage=2，才验得了 NPC 主动给铜牌

    调用时机有硬约束：必须在 world_models.DB_PATH 已指向本场景沙盒之后。
    否则 get_engine() 会开到别的库上，预置白做（见本文件 run_scene 的说明）。

    目前只支持 quest_stage 一项；以后要预置别的（信任值、物品归属）在这里加。
    """
    if not setup:
        return
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.world.models import Quest, get_engine
    with Session(get_engine()) as s:
        quest = s.execute(
            select(Quest).where(Quest.quest_key == "find_apprentice")
        ).scalar_one_or_none()
        if quest is not None and "quest_stage" in setup:
            quest.stage = setup["quest_stage"]
            s.commit()


def run_scene(scene: dict):
    """在沙盒里跑完一个场景的输入序列。

    沙盒隔离的关键：DB_PATH 是 models.py 的模块常量，只在首次 import 时读
    MNEMOSYNE_DB——之后 import 走缓存、env 再改也无效。所以每个场景都必须
    显式覆写 world_models.DB_PATH，否则第二个场景起会继续写第一个场景的沙盒
    （26 个场景挤一份库，数字全废）。见 AI自省文档坑 45。
    """
    db = make_sandbox(scene["id"])
    import app.world.models as world_models
    world_models.DB_PATH = db          # 必须先拨库，setup 才作用在本场景的沙盒上
    apply_setup(scene.get("setup", {}))
    from app.agent.graph import build_graph
    app = build_graph(use_checkpoint=False)
    history = ""
    replies = []                       # 收集每轮老陈的回复（文本类断言要用）
    for msg in scene["messages"]:
        result = app.invoke({
            "player_id": 1, "user_message": msg,
            "turn": 0, "history": history,
        })
        reply = result.get("npc_reply", "")
        replies.append(reply)
        history += f"玩家：{msg}\n老陈：{reply}\n"
    scene["replies"] = replies          # 挂回场景：断言里用 scene["replies"][-1] 取最后一轮
    return scene


def main():
    """跑批循环：每个场景 跑 → 断言 → 打印，末尾汇总通过数。

    【scene 在哪"设定"】scene 没有单独的赋值语句，它是本函数的**循环变量**：
    名字诞生于下面 `for scene in SCENES:` 那一行，每循环一圈被重新装进一个
    场景字典（第 1 圈 = C3 那个字典，第 2 圈 = D1，……）。
        for scene in SCENES:        ← 等价于 scene = SCENES[0]，再 = SCENES[1]……
            ...
    SCENES 里那些字典本身是"无名氏"——直接被塞进列表，从没赋值给变量；
    名字是 for 取出来用的那一刻才临时起的。文件里另外两处也叫 scene 的
    （run_scene 的参数、断言函数的参数）是各自独立的局部名，靠"传值"联系
    （同名纯属巧合，互不干扰，像三家店都挂"店长"的牌子但是三个不同的人）。

    异常隔离：单场景崩溃（LLM 调工具参数异常、网络抖动等）记为 FAIL 后继续——
    26 场景跑批必须"跑得完"才有数字，不能让一个场景炸掉整批。
    （2026-09-10 实测：C2 场景 search_lore 被空参数调用触发 pydantic 校验失败，
      未加隔离时整批崩溃，后面的场景全跑不到。）
    """
    passed = 0
    for scene in SCENES:
        try:
            scene = run_scene(scene)
            fn = scene["assert_"]
            ok, detail = fn(scene)
        except Exception as e:
            # pydantic 校验失败是多行输出，压成一行才能进单行报告
            msg = " ".join(str(e).split())
            ok, detail = False, f"执行异常：{type(e).__name__}: {msg[:160]}"
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {scene['id']} {scene['name']}：{detail}")
        passed += 1 if ok else 0
    print(f"\n通过 {passed}/{len(SCENES)}")


if __name__ == "__main__":
    main()
