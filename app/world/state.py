"""世界状态读取（D2a）。

get_world_state() 把四张表组装成一个快照 dict。
D4 做工具时，`get_world_state` 工具就是把它序列化给 LLM 看；
`transfer_item` / `update_quest` 这些写操作也在这个模块里加。
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.world.models import InventoryItem, Player, Quest, Relationship, get_engine


def get_world_state(player_id: int) -> dict:
    """返回某个玩家的世界状态快照（LLM 能直接读的 dict）。"""
    with Session(get_engine()) as session:
        rel = session.execute(
            select(Relationship).where(Relationship.player_id == player_id)
        ).scalar_one_or_none()

        items = session.execute(select(InventoryItem)).scalars().all()
        quests = session.execute(select(Quest)).scalars().all()

        return {
            "player_id": player_id,
            "trust": rel.trust if rel else 0,
            "affection": rel.affection if rel else 0,
            "inventory": [
                {
                    "item_key": i.item_key,
                    "item_name": i.item_name,
                    "holder": i.holder,
                    "qty": i.qty,
                }
                for i in items
            ],
            "quests": [
                {
                    "quest_key": q.quest_key,
                    "title": q.title,
                    "stage": q.stage,
                    "clues": q.clues,
                }
                for q in quests
            ],
        }


def get_or_create_player(name: str) -> int:
    """按名字找玩家，找不到就新建。返回玩家 id。"""
    with Session(get_engine()) as session:
        p = session.execute(select(Player).where(Player.name == name)).scalar_one_or_none()
        if p is None:
            p = Player(name=name)
            session.add(p)
            session.commit()
            session.refresh(p)  # 拿到数据库自增的 id
        return p.id
