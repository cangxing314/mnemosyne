"""世界状态读取。

get_world_state()      —— 只读：把四张表组装成一个快照 dict。
                         给 LLM 看的是干净的 dict 而不是 ORM 对象：
                         ORM 对象挂着数据库连接（Session 关了会 DetachedInstanceError），
                         也无法直接 JSON 序列化；dict 是纯数据，跨层传递安全。
get_or_create_player() —— 写：按名字找玩家，找不到就新建，返回玩家 id。
                         会话第一次进来时玩家还不存在，需要"找或建"。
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
