"""世界状态读取。

get_world_state()      —— 只读：把四张表组装成一个快照 dict。
                         给 LLM 看的是干净的 dict 而不是 ORM 对象：
                         ORM 对象挂着数据库连接（Session 关了会 DetachedInstanceError），
                         也无法直接 JSON 序列化；dict 是纯数据，跨层传递安全。
get_or_create_player() —— 写：按名字找玩家，找不到就新建，返回玩家 id。
                         给"要反复复用同一个玩家"的场景用（CLI 的"旅行者"）。
create_player()        —— 写：无条件新建玩家，返回 id。
                         给"每次都要一个全新玩家"的场景用（Web 层每个浏览器会话）。
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.world.models import InventoryItem, Player, Quest, Relationship, get_engine


def get_world_state(player_id: int) -> dict:
    """组装某个玩家的世界状态快照。

    态度记录用 scalar_one_or_none：unique 保证最多一行，可能还没有（None → 记 0）。
    物品和任务用 scalars().all()：多行，取对象列表。
    """
    with Session(get_engine()) as session:
        relationship = session.execute(
            select(Relationship).where(Relationship.player_id == player_id)
        )
        rel = relationship.scalar_one_or_none()

        inventoryitem = session.execute(select(InventoryItem))
        inv = inventoryitem.scalars().all()

        quest = session.execute(select(Quest))
        que = quest.scalars().all()

    snapshot = {
        "player_id": player_id,
        "trust": rel.trust if rel else 0,
        "affection": rel.affection if rel else 0,
        "inventory": [
            {
                "item_key": i.item_key,
                "item_name": i.item_name,
                "holder": i.holder,
                "quantity": i.quantity,
            }
            for i in inv
        ],
        "quests": [
            {
                "quest_key": q.quest_key,
                "title": q.title,
                "stage": q.stage,
                "clues": q.clues,
            }
            for q in que
        ],
    }
    return snapshot


def get_or_create_player(name: str) -> int:
    """按名字找玩家；找不到就新建并返回 id。

    flush 不需要显式调：commit 前 add 的对象在 commit 时自动写入，
    commit 后 refresh 从库里拿回自增 id。
    """
    with Session(get_engine()) as session:
        player = session.execute(
            select(Player).where(Player.name == name)
        ).scalar_one_or_none()

        if player is not None:
            return player.id

        player = Player(name=name)
        session.add(player)
        session.commit()
        session.refresh(player)
        return player.id


def create_player(name: str) -> int:
    """无条件新建一个玩家，返回 id。

    和 get_or_create_player 的区别：那个是"按名字找，找不到才建"（CLI 的
    "旅行者"要反复复用同一个玩家）；这个是"每次都要新的"——Web 层每个浏览器
    会话都该拿到干净的记忆/态度/日志，所以不查重，直接建。

    名字由调用方保证不重（见 api.py 的 _new_visitor_name）。name 列没有唯一
    约束，重名不会报错，但两个会话会读到彼此的历史。
    """
    with Session(get_engine()) as session:
        player = Player(name=name)
        session.add(player)
        session.commit()
        session.refresh(player)
        return player.id


# ══════════ 三个写操作（写工具的落点）══════════
# 这三个函数是红线 1 的代码本体：Agent 通过它们真正改变世界状态。
#   为什么返回 dict：给 LLM 读的结果要干净（和 get_world_state 同款理由）
def transfer_item(player_id:int,item_key:str,direction:str)->dict:
    """物品在 NPC 和玩家之间流转（红线 1 写工具之一）。

    direction 两值约定（D2a 定）：give=NPC给玩家（holder=f"player:{id}"），
    take=玩家给NPC（holder="npc"）。返回 dict 不给对象——给 LLM 读的结果要干净。
    """
    with Session(get_engine()) as session:
        item=session.execute(
            select(InventoryItem).where(InventoryItem.item_key == item_key)
        ).scalar_one_or_none()
        if item is None:
            return {"ok": False, "error": "没有这件物品"}
        if direction == "give":
            item.holder = f"player:{player_id}"  # NPC 给玩家
        elif direction == "take":
            item.holder = "npc"  # 玩家给 NPC
        else:
            return {"ok": False, "error": "direction 只能是 give 或 take"}
        session.commit()
        return {"ok": True, "item_key": item.item_key,
                "item_name": item.item_name, "holder": item.holder}
def update_quest(clue:str)->dict:
    """推进找阿福的任务阶段（红线 1 写工具之二）。

    stage 上限 2：0→1→2 由玩家线索推进；stage 3（正式委托给铜牌）是 NPC 的
    主动行为，不由线索触发——角色设定 v3.1 的规则变成代码边界。
    clues 用赋值式追加（JSON 列就地 append 不被 SQLAlchemy 追踪）。

    ★ 线索一律入账，和 stage 到没到顶无关（9/13 改）：clues 是"玩家给过哪些
      线索"的账本，stage 满了之后玩家再给线索也要留下——旧版把两件事绑在
      一个 if 里，stage 一到 2 就静默丢弃后续线索，账本从此不再增长。
      改后 stage 本身仍只走 0→1→2，只是记录不再被上限掐断。
      去重不变：同一条线索重复给，不重复入账（也不重复推进）。
    """
    with Session(get_engine()) as session:
        quest=session.execute(
            select(Quest).where(Quest.quest_key == "find_apprentice")
        ).scalar_one_or_none()
        if quest is None:
            return {"ok": False, "error": "任务不存在"}
        if clue not in quest.clues:
            quest.clues = quest.clues + [clue]   # 拼出新列表再赋值——赋值能被追踪
            if quest.stage < 2:
                quest.stage += 1
            session.commit()
        return {"ok": True, "stage": quest.stage, "title": quest.title, "clues": quest.clues}

def update_relationship(player_id: int, delta: int, reason: str) -> dict:
    """主动表态，调整信任值（红线 1 写工具之三）。
    trust 加 delta 后钳制在 [-10, 10]（D2a 定的区间）。玩家可能没有态度记录
    （None）——懒创建：新建一行 trust=0 再调整（default=0 只兜字段值，兜不了
    "没有行"）。reason 供 D6 可观测使用（记录"为什么信任变了"），暂不落库。
    """
    with Session(get_engine()) as session:
        rel=session.execute(
            select(Relationship).where(Relationship.player_id == player_id)
        ).scalar_one_or_none()
        if rel is None:
            rel=Relationship(player_id=player_id,trust=0,affection=0)
            session.add(rel)
        new_trust=min(max(-10,rel.trust+delta),10)
        rel.trust=new_trust
        session.commit()
        return {"ok": True, "trust": rel.trust, "affection": rel.affection}