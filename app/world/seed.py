"""初始化新存档和评测用的种子世界。"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.world.models import InventoryItem, Player, Quest, Relationship, Save, get_engine

STARTING_ITEMS = (
    ("iron_dagger", "铁匕首"),
    ("healing_herb", "止血草药"),
    ("lucky_charm", "幸运符"),
    ("harvest_sickle", "新打好的镰刀"),
    ("whetstone", "磨刀石"),
    ("iron_hoe", "铁锄头"),
    ("nine_fold_steel", "附魔刀坯"),
    ("old_bellows", "旧风箱"),
    ("apprentice_pendant", "学徒铜牌"),
    ("mountain_ore", "灰烬魔铁矿"),
)


def create_player_save(session: Session, name: str) -> int:
    """在调用方的事务里创建玩家及完整初始存档。"""
    player = Player(name=name)
    session.add(player)
    session.flush()
    save_id = player.id
    session.add(Save(id=save_id))
    session.flush()
    session.add(Relationship(player_id=save_id, trust=0, affection=0))
    session.add_all(
        InventoryItem(save_id=save_id, item_key=key, item_name=name, holder="npc")
        for key, name in STARTING_ITEMS
    )
    session.add(Quest(save_id=save_id, quest_key="find_apprentice", title="寻找阿福", stage=0, clues=[]))
    return save_id


def seed(session: Session, *, announce: bool = True) -> int:
    """建立演示存档，重复运行时读回已有存档。"""
    player_id = session.scalar(select(Player.id).join(Save).where(Player.name == "旅行者"))
    if player_id is not None:
        return player_id
    player_id = create_player_save(session, "旅行者")
    session.commit()
    if announce:
        print("演示存档已建立。")
    return player_id


if __name__ == "__main__":
    with Session(get_engine()) as session:
        seed(session)
