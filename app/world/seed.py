"""种子数据。

seed() 只干一件事：往空库里放进"开局的世界"——
  1 个演示玩家 + 1 条初始态度 + 10 件物品（全在 NPC 手里）+ 1 个初始任务。

设计要点：
  · seed 自己不开会话（依赖注入）：会话由调用方传入，
    评测跑批（D8 沙盒 DB）时传临时库的 session，同一个 seed 两处可用
  · 角色定案后（D2b）只改这个文件的内容，schema 与读取逻辑一行不动
  · flush 拿自增 id：Relationship 的外键要用 player.id，
    必须先让数据库执行 INSERT 生成 id（add 只是记账，flush 才发给库）
"""

from sqlalchemy.orm import Session
from sqlalchemy import delete
from app.world.models import InventoryItem, Player, Quest, Relationship, get_engine


def seed(session: Session) -> None:
    # 0. 清空旧数据，让 seed 可重复执行（先子后父）
    session.execute(delete(Relationship))  # 子：引用 players
    session.execute(delete(InventoryItem))
    session.execute(delete(Quest))
    session.execute(delete(Player))  # 父：最后删

    # 1. 演示玩家（占位名，角色定案后换）
    player = Player(name="旅行者")
    session.add(player)
    session.flush()  # 立刻执行 INSERT，让 player.id 拿到自增值

    # 2. 初始态度：全 0（既无好感也无恶感）
    session.add(Relationship(player_id=player.id, trust=0, affection=0))

    # 3. 初始物品：10 件全在 NPC 手里（对齐角色设定-老陈.md 第六节物品清单）
    #    前 3 件是早期占位物品，key/name 保持不变（评测断言 C1 已依赖 iron_dagger）；
    #    apprentice_pendant 是 D6 的断言标的：stage 2 后由 NPC 主动转给玩家。
    session.add_all(
        [
            InventoryItem(item_key="iron_dagger", item_name="铁匕首", holder="npc"),
            InventoryItem(item_key="healing_herb", item_name="止血草药", holder="npc"),
            InventoryItem(item_key="lucky_charm", item_name="幸运符", holder="npc"),
            InventoryItem(item_key="harvest_sickle", item_name="新打好的镰刀", holder="npc"),
            InventoryItem(item_key="whetstone", item_name="磨刀石", holder="npc"),
            InventoryItem(item_key="iron_hoe", item_name="铁锄头", holder="npc"),
            InventoryItem(item_key="nine_fold_steel", item_name="附魔刀坯", holder="npc"),
            InventoryItem(item_key="old_bellows", item_name="旧风箱", holder="npc"),
            InventoryItem(item_key="apprentice_pendant", item_name="学徒铜牌", holder="npc"),
            InventoryItem(item_key="mountain_ore", item_name="灰烬魔铁矿", holder="npc"),
        ]
    )

    # 4. 目标任务：stage=0（无线索）—— 找阿福（角色设定 v2）
    session.add(
        Quest(quest_key="find_apprentice", title="寻找阿福", stage=0, clues=[])
    )

    session.commit()
    print("种子数据写入完成：1 玩家 / 10 物品 / 1 任务")


def main() -> None:
    with Session(get_engine()) as session:
        seed(session)


if __name__ == "__main__":
    main()
