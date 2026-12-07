"""世界状态的读写。

get_world_state 返回 dict 不返回 ORM 对象——ORM 对象挂着 session，关了会
DetachedInstanceError，也没法直接 JSON 序列化。

世界物品和任务归属于存档，存档 ID 与玩家 ID 相同。
"""

from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.memory.models import MemoryEvent
from app.world.actions import execute_action
from app.world.commission import PENDANT
from app.world.forge import forge_view
from app.world.investigation import clue_view, clues_for
from app.world.models import ChatTurn, InventoryItem, Player, Quest, Relationship, Save, get_engine
from app.world.seed import create_player_save


def get_world_state(player_id: int, *, evidence_conversation: str | None = None,
                    current_event_id: int | None = None) -> dict:
    """组装某个玩家的世界状态快照。

    态度用 scalar_one_or_none（player_id unique，最多一行，可能还没有）；
    物品和任务多行，用 scalars().all()。
    """
    with Session(get_engine()) as session:
        relationship = session.execute(
            select(Relationship).where(Relationship.player_id == player_id)
        )
        rel = relationship.scalar_one_or_none()

        inventoryitem = session.execute(select(InventoryItem).where(InventoryItem.save_id == player_id))
        inv = inventoryitem.scalars().all()

        quest = session.execute(select(Quest).where(Quest.save_id == player_id))
        que = quest.scalars().all()
        all_clues = clues_for(session, player_id, include_retracted=True)
        retracted_clue_ids = [clue.id for clue in all_clues if clue.correction_event_id is not None]
        clues = [clue for clue in all_clues if clue.correction_event_id is None]
        if evidence_conversation is not None:
            visible = set(session.scalars(select(MemoryEvent.id).join(
                ChatTurn, (ChatTurn.save_id == MemoryEvent.save_id) & (ChatTurn.request_id == MemoryEvent.request_key),
            ).where(MemoryEvent.save_id == player_id, MemoryEvent.kind == "player_turn",
                    ChatTurn.conversation_key == evidence_conversation)))
            visible.add(current_event_id)
            clues = [clue for clue in clues if clue.kind == "letter" or clue.source_event_id in visible]
        evidence = [clue_view(clue) for clue in clues]
        forge = forge_view(session, player_id)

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
        "evidence": evidence,
        "retracted_clue_ids": retracted_clue_ids,
        "forge": forge,
        "quests": [
            {
                "quest_key": q.quest_key,
                "title": q.title,
                "stage": q.stage,
                "commission_status": q.commission_status,
                "letter_status": q.letter_status,
                "clues": q.clues if evidence_conversation is None else [],
            }
            for q in que
        ],
    }
    return snapshot


def get_or_create_player(name: str) -> int:
    """按名字找玩家，找不到就新建，返回 id。"""
    with Session(get_engine()) as session:
        player = session.execute(
            select(Player).join(Save).where(Player.name == name)
        ).scalar_one_or_none()

        if player is not None:
            return player.id

        player_id = create_player_save(session, name)
        session.commit()
        return player_id


def _write(player_id: int, action_id: str | None, name: str, args: dict,
           apply: Callable[[Session], dict]) -> dict:
    if action_id is not None:
        result = execute_action(player_id, action_id, name, args, apply)
        assert result is not None
        return result
    with Session(get_engine()) as session, session.begin():
        return apply(session)


def transfer_item(player_id: int, item_key: str, direction: str,
                  *, action_id: str | None = None) -> dict:
    """在当前存档内转移普通物品。铜牌通过专门的委托流程交付。"""
    def apply(session: Session) -> dict:
        if item_key == PENDANT:
            return {"ok": False, "code": "commission_required",
                    "error": "学徒铜牌由寻找阿福的委托流程交付或收回"}

        player = f"player:{player_id}"
        if direction == "give":
            source, target = "npc", player
        elif direction == "take":
            source, target = player, "npc"
        else:
            return {"ok": False, "error": "direction 只能是 give 或 take"}

        item = session.scalar(
            select(InventoryItem)
            .where(InventoryItem.save_id == player_id, InventoryItem.item_key == item_key)
            .with_for_update()
        )
        if item is None or item.holder != source or item.quantity <= 0:
            return {"ok": False, "error": "当前持有人没有可转移的物品"}
        item.holder = target
        return {"ok": True, "item_key": item.item_key, "item_name": item.item_name, "holder": target}

    return _write(player_id, action_id, "transfer_item", {"item_key": item_key, "direction": direction}, apply)


def update_quest(player_id: int, clue: str, *, action_id: str | None = None) -> dict:
    """记录新线索并推进调查；正式交付由委托流程推进。"""
    def apply(session: Session) -> dict:
        quest = session.scalar(
            select(Quest).where(Quest.save_id == player_id, Quest.quest_key == "find_apprentice")
            .with_for_update()
        )
        if quest is None:
            return {"ok": False, "error": "任务不存在"}
        if clue not in quest.clues:
            quest.clues = [*quest.clues, clue]
            if quest.stage < 2:
                quest.stage += 1
        return {"ok": True, "stage": quest.stage, "title": quest.title, "clues": quest.clues}

    return _write(player_id, action_id, "update_quest", {"clue": clue}, apply)


def update_relationship(player_id: int, delta: int, reason: str,
                        *, action_id: str | None = None) -> dict:
    """调整信任值并限制在 -10 至 10。"""
    def apply(session: Session) -> dict:
        rel = session.scalar(
            select(Relationship).where(Relationship.player_id == player_id).with_for_update()
        )
        if rel is None:
            rel = Relationship(player_id=player_id, trust=0, affection=0)
            session.add(rel)
        rel.trust = min(max(-10, rel.trust + delta), 10)
        return {"ok": True, "trust": rel.trust, "affection": rel.affection}

    return _write(player_id, action_id, "update_relationship", {"delta": delta, "reason": reason}, apply)
