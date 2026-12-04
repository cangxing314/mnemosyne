"""寻找阿福的铜牌委托及其明确的文字指令。"""

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.memory.sources import record_delivery
from app.world.actions import execute_action, find_action
from app.world.models import ActionReceipt, InventoryItem, Quest, QuestClue, get_engine

PENDANT = "apprentice_pendant"
EVIDENCE_OFFER = "有个往王都查的方向了。能替我留意阿福吗？你答应了，我就把铜牌交给你。"
QUEST = "find_apprentice"
ACTION = "afu_commission"

REPLIES = {
    "offered": "既然你要往王都走，能替我留意阿福吗？你答应了，我就把他认得的铜牌给你。",
    "delivered": "铜牌给你了。见着阿福，给他看这牌子，他认得。",
    "already_delivered": "铜牌已经在你包里了。见着阿福，还托你留意。",
    "withdrawn": "好，铜牌我先收着。你改主意了再说。",
    "withdraw_after_delivery": "铜牌已经在你包里了。你想还给我，就说一声。",
    "returned": "铜牌我收回了。这趟先作罢。",
    "already_returned": "铜牌已经还回来了，这趟委托先作罢。",
    "no_direction": "先弄明白该往哪儿找。你亲眼见过阿福，还是听谁说的？",
    "no_offer": "这趟委托还没说定。你要替我找阿福，就明说。",
    "no_pendant": "我这会儿没有能交给你的铜牌。",
    "not_in_bag": "我这儿的账上，你还没领到铜牌。",
    "status": "那是阿福认得的铜牌。真要去找他，再来跟我说。",
    "save_not_found": "这份手记没找到，回铁匠铺再说。",
}


def _intent(message: str) -> str | None:
    # 明确的肯定或撤回才有状态效果。模糊语句留给老陈追问。
    text = re.sub(r"[\s，。！？、,.!?]", "", message)
    if re.fullmatch(r"(?:等等?|等一下|先等等)?(?:先别给我(?:铜牌)?|先不(?:要|接)(?:铜牌|委托)?|我改主意了)", text):
        return "withdraw"
    if re.fullmatch(r"(?:我)?(?:把|想把)?铜牌还(?:给)?你|还你铜牌", text):
        return "return"
    if re.fullmatch(r"(?:行|好|好吧|可以|我答应|答应|我接下(?:委托|这趟差事)|我(?:愿意|来)?替你(?:找|留意)阿福|"
                    r"(?:(?:行|好|可以)?(?:我)?替你留意)?(?:我)?(?:把|会把)?(?:这块)?(?:铜牌|牌子)带上|"
                    r"(?:把)?(?:铜牌|牌子)给我)", text):
        return "accept"
    if re.fullmatch(r"(?:我)?(?:过阵子|过几天|打算|准备|正好|接下来)?(?:要|会)?"
                    r"(?:去|往|到)王都(?:送货|送信|一趟)?", text):
        return "offer"
    if "铜牌" in text or "委托" in text:
        return "status"
    return None


def _apply_commission(session: Session, save_id: int, intent: str, message: str,
                      follows_offer: bool, action_id: str) -> dict | None:
    quest = session.scalar(select(Quest).where(Quest.save_id == save_id, Quest.quest_key == QUEST))
    item = session.scalar(select(InventoryItem).where(InventoryItem.save_id == save_id,
                                                       InventoryItem.item_key == PENDANT))
    if quest is None or item is None:
        return None

    player = f"player:{save_id}"
    status = quest.commission_status
    direct_accept = bool(re.fullmatch(r"(?:我)?(?:愿意|来)?替你(?:找|留意)阿福",
                                      re.sub(r"[\s，。！？、,.!?]", "", message)))
    explicit = direct_accept or "铜牌" in message or "牌子" in message or "委托" in message
    if intent == "accept" and not (explicit or (follows_offer and status == "pending")):
        return None
    if intent == "offer" and quest.stage < 2:
        return None
    if intent == "withdraw" and status == "unoffered" and quest.stage < 2 and "铜牌" not in message:
        return None

    code = "status"
    ok = False
    if status == "returned":
        code = "already_returned"
    elif intent == "return":
        if item.holder == player and item.quantity > 0:
            item.holder = "npc"
            quest.commission_status = "returned"
            code, ok = "returned", True
        else:
            code = "not_in_bag"
    elif item.holder == player:
        code = "withdraw_after_delivery" if intent == "withdraw" else "already_delivered"
    elif status == "delivered":
        code = "no_pendant"
    elif intent == "withdraw":
        quest.commission_status = "withdrawn"
        code, ok = "withdrawn", True
    elif intent in ("offer", "accept"):
        if quest.stage < 2:
            code = "no_direction"
        elif quest.stage != 2 or item.holder != "npc" or item.quantity <= 0:
            code = "no_pendant"
        elif intent == "offer":
            quest.commission_status = "pending"
            code, ok = "offered", True
        elif status == "pending" or (status == "unoffered" and direct_accept):
            item.holder = player
            quest.stage = 3
            quest.commission_status = "delivered"
            record_delivery(session, save_id, action_id)
            code, ok = "delivered", True
        else:
            code = "no_offer"
    result = {
        "ok": ok, "code": code, "item_key": PENDANT, "holder": item.holder,
        "stage": quest.stage, "commission_status": quest.commission_status,
    }
    if code in ("offered", "delivered", "already_delivered"):
        result["clue_ids"] = list(session.scalars(select(QuestClue.id).where(
            QuestClue.save_id == save_id, QuestClue.supports_direction.is_(True),
            QuestClue.correction_event_id.is_(None),
        ).order_by(QuestClue.id)))
    return result


def voice_accepts_commission(save_id: int, message: str, history: list[str]) -> bool:
    if _intent(message) != "accept":
        return False
    offered_replies = ("老陈：" + REPLIES["offered"], "老陈：" + EVIDENCE_OFFER)
    follows_offer = bool(history and history[-1] in offered_replies)
    if not follows_offer and not any(word in message for word in ("阿福", "铜牌", "牌子", "委托")):
        return False
    with Session(get_engine()) as session:
        quest = session.scalar(select(Quest).where(Quest.save_id == save_id, Quest.quest_key == QUEST))
        return quest is not None and quest.stage == 2 and quest.commission_status == "pending"


def is_voice_withdrawal(message: str) -> bool:
    return _intent(message) == "withdraw"


def mark_voice_withdrawal(save_id: int, target: str) -> dict:
    """Order the withdrawal and the delivery using the same save lock."""
    def apply(session):
        receipt = session.get(ActionReceipt, (save_id, f"{target}:commission"))
        delivered = receipt is not None and receipt.result.get("code") == "delivered"
        return {"ok": not delivered, "code": "already_submitted" if delivered else "withdrawal_recorded"}

    return execute_action(save_id, f"{target}:voice-withdraw", "voice_withdraw", {}, apply)


def process_commission(save_id: int, request_id: str, message: str, history: str = "") -> dict | None:
    action_id = f"{request_id}:commission"
    args = {"message": message}
    intent = _intent(message)
    if intent is None:
        return find_action(save_id, action_id, ACTION, args)
    def apply(session):
        action = intent
        if intent == "accept":
            withdrawal = session.get(ActionReceipt, (save_id, f"{request_id}:voice-withdraw"))
            if withdrawal and withdrawal.result["ok"]:
                action = "withdraw"
        return _apply_commission(
            session, save_id, action, message,
            history.endswith(("老陈：" + REPLIES["offered"], "老陈：" + EVIDENCE_OFFER)), action_id,
        )

    return execute_action(save_id, action_id, ACTION, args, apply)


def offer_commission(save_id: int, action_id: str) -> dict:
    def apply(session):
        quest = session.scalar(select(Quest).where(Quest.save_id == save_id, Quest.quest_key == QUEST))
        if quest is None or quest.stage < 2:
            return {"ok": False, "code": "no_direction"}
        result = _apply_commission(session, save_id, "offer", "", False, action_id)
        return result if result is not None else {"ok": False, "code": "no_pendant"}

    return execute_action(save_id, action_id, "afu_offer", {}, apply)
