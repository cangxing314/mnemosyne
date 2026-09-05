"""种子数据（D2a —— 角色无关的占位版）。

角色定案后（D2b），只需要改这个文件里的内容：
把占位物品换成真实世界观素材，schema 一行都不用动。

运行（项目根目录下）：
  .venv\\Scripts\\python.exe -m app.world.seed
"""

from sqlalchemy.orm import Session

from app.world.models import InventoryItem, Player, Quest, Relationship, get_engine


def seed(session: Session) -> None:
    # 1. 演示玩家
    p = Player(name="旅行者demo")
    session.add(p)
    session.flush()  # 立即执行 INSERT，拿到自增的 p.id（后面外键要用）

    # 2. 初始态度：全 0（既无好感也无恶感）
    session.add(Relationship(player_id=p.id, trust=0, affection=0))

    # 3. 初始物品：都在 NPC 手里（角色未定，先用占位物品）
    session.add_all(
        [
            InventoryItem(item_key="iron_dagger", item_name="铁匕首", holder="npc"),
            InventoryItem(item_key="healing_herb", item_name="止血草药", holder="npc"),
            InventoryItem(item_key="lucky_charm", item_name="幸运符", holder="npc"),
        ]
    )

    # 4. 目标任务：占位 quest，stage=0（无线索）
    session.add(
        Quest(quest_key="find_apprentice", title="寻找走失的学徒", stage=0, clues=[])
    )

    session.commit()
    print("种子数据写入完成：1 玩家 / 3 物品 / 1 任务")


def main() -> None:
    with Session(get_engine()) as session:
        seed(session)


if __name__ == "__main__":
    main()
