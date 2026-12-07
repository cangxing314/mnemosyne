"""Guard dialogue that describes persistent game actions."""

import re

from sqlalchemy.orm import Session

from app.world.commission import PENDANT
from app.world.forge import QUOTE_ACTION
from app.world.models import ActionReceipt, get_engine


UNCONFIRMED_REPLY = "这事我手上还没准信。先核对手记，再跟你说。"
PENDANT_REPLY = "先把阿福的消息说清楚。我好照着手上这点线索找。"

_TOOL_ACTIONS = {
    "tool_update_quest": "afu_clue",
    "tool_interpret_clues": "afu_interpret_clues",
    "tool_verify_letter": "afu_verify_letter",
    "tool_offer_commission": "afu_offer",
    "tool_quote_forge_order": QUOTE_ACTION,
}


def checked_receipt(save_id: int, action_id: str, name: str, result: dict) -> dict:
    """Read the receipt back outside the write transaction, scoped to this save and request."""
    if result.get("action_id") == action_id:
        with Session(get_engine()) as session:
            receipt = session.get(ActionReceipt, (save_id, action_id))
            if receipt is not None and receipt.name == name and receipt.result == result:
                return {**receipt.result, "receipt_verified": True}
    return {"ok": False, "code": "receipt_unconfirmed"}


def checked_tool_result(save_id: int, request_id: str, tool: str, result: dict) -> dict:
    name = _TOOL_ACTIONS.get(tool)
    if name is None:
        return result
    return checked_receipt(save_id, f"{request_id}:tool:{tool.removeprefix('tool_')}", name, result)


# 说话人“给了”和“收回了”要分开判：前者要求铜牌在玩家手里，后者要求还在 NPC 手里。
_PENDANT_GIVE = re.compile(
    r"(?:铜牌|牌子|信物)[^。！？]{0,20}(?:递给你|交给你|塞给你|给你了|递过来|交到你|到手了)"
    r"|(?:递|塞|交|给|放)[^。！？]{0,12}(?:铜牌|牌子|信物)[^。！？]{0,10}(?:你手里|你包里|你掌心)"
    r"|(?:给了你)[^。！？]{0,12}(?:铜牌|牌子|信物)"
)
_PENDANT_TAKE = re.compile(
    r"(?:铜牌|牌子|信物)[^。！？]{0,20}(?:收回了|还回了|收走|已经还回)"
    r"|(?:收回|还回|收走)(?:了)?[^。！？]{0,12}(?:铜牌|牌子|信物)"
)
_PENDANT_HOLDER = re.compile(r"(?:铜牌|牌子|信物)[^。！？]{0,16}(?:在你(?:的)?(?:包|手|腰带)里|在你手上|到你手上了|你已经拿到)")
_PENDANT_NPC_HOLDER = re.compile(
    r"(?:铜牌|牌子|信物)[^。！？]{0,16}(?:还在我(?:这儿|这里|手里|铺子里)|我还没(?:给|交))"
)
_CLUE_CHANGE = re.compile(
    r"(?:划掉|撤回|撤掉|删掉|作废)了|(?:已经|刚刚)[^。！？]{0,12}(?:划掉|撤回|撤掉|删掉)[^。！？]{0,12}(?:线索|手记|那条)"
)
_FORGE_CHANGE = re.compile(
    r"(?:排上|排好|确认排期了|排期已确认|工单已确认|确认了(?:这张|那张|你的)?工单|(?:扣|用了|划走)(?:了)?(?:铁料|铁块)"
    r"|(?:旧单|工单|镰刀|匕首)[^。！？]{0,12}(?:已暂停|暂停了|搁下了))"
)
_FORGE_SCHEDULE = re.compile(r"排上|排好|确认排期了|排期已确认|工单已确认|确认了(?:这张|那张|你的)?工单")
_FORGE_PAUSE = re.compile(r"(?:旧单|工单|镰刀|匕首)[^。！？]{0,12}(?:已暂停|暂停了|搁下了)")
_FORGE_MATERIAL = re.compile(r"(?:扣|用了|划走)(?:了)?(?:铁料|铁块)")
_FORGE_ORDERS = {"镰刀": "sickle", "匕首": "dagger"}
_NON_ASSERTION = re.compile(r"^(?:如果|要是|若|等你|请|别|我还没|还没)")
_NEGATION = re.compile(r"尚未|没有|还没|没能|不能|不会|不在|别把")


def _asserts(pattern, text):
    for match in pattern.finditer(text):
        prefix = re.split(r"[，,；;。！？]", text[:match.start()])[-1].lstrip(" “「『")
        clause = prefix + match.group(0)
        if not _NON_ASSERTION.match(clause) and not _NEGATION.search(clause):
            return True
    return False


def _pendant_holder(world, save_id: int) -> str | None:
    for item in world.get("inventory", []):
        if item.get("item_key") == PENDANT and item.get("quantity", 0) > 0:
            return item.get("holder")
    return None


def _forge_orders(world) -> list[dict]:
    return world.get("forge", {}).get("orders", [])


def _checked_forge_clause(clause, world) -> bool:
    orders = _forge_orders(world)
    queued = {order["work_key"] for order in orders if order.get("status") == "queued"}
    paused = {order["work_key"] for order in orders if order.get("status") == "paused"}
    keys = {key for word, key in _FORGE_ORDERS.items() if word in clause}
    schedule = bool(_FORGE_SCHEDULE.search(clause))
    pause = bool(_FORGE_PAUSE.search(clause))
    material = bool(_FORGE_MATERIAL.search(clause))
    if schedule:
        target = keys or queued
        if not target or not target <= queued:
            return False
    if pause:
        target = keys or paused
        if not target or not target <= paused:
            return False
    if material and not orders:
        return False
    return schedule or pause or material


def _checked_forge(sentence, world) -> bool:
    # 复合句按逗号拆开判：同一句里“暂停匕首 + 排上镰刀”两条都真才放行。
    clauses = [part.strip() for part in re.split(r"[，,；;]", sentence) if part.strip()]
    claimed = [part for part in clauses if _FORGE_CHANGE.search(part)]
    return bool(claimed) and all(_checked_forge_clause(part, world) for part in claimed)


def guard_action_sentence(sentence, save_id, read_world) -> tuple[str, str | None]:
    """Check common action assertions before emitting their text or speech.

    The guard is truth-aware for the three persistent actions it knows:
    pendant handover, clue retraction and forge scheduling.  A claim that
    matches the current world state is allowed; a mismatch is replaced.
    """
    give = _asserts(_PENDANT_GIVE, sentence)
    take = _asserts(_PENDANT_TAKE, sentence)
    holder_claim = _asserts(_PENDANT_HOLDER, sentence)
    npc_holder_claim = _asserts(_PENDANT_NPC_HOLDER, sentence)
    clue_claim = _asserts(_CLUE_CHANGE, sentence)
    forge_claim = _asserts(_FORGE_CHANGE, sentence)
    if not any((give, take, holder_claim, npc_holder_claim, clue_claim, forge_claim)):
        return sentence, None

    world = read_world()
    holder = _pendant_holder(world, save_id)
    player = f"player:{save_id}"

    if give or take:
        if give and take:
            return PENDANT_REPLY, "unverified_pendant_transfer"
        expected = player if give else "npc"
        if holder != expected:
            return PENDANT_REPLY, "unverified_pendant_transfer"
    if holder_claim and holder != player:
        return PENDANT_REPLY, "unverified_pendant_holder"
    if npc_holder_claim and holder != "npc":
        return PENDANT_REPLY, "unverified_pendant_holder"

    if clue_claim and not world.get("retracted_clue_ids"):
        return UNCONFIRMED_REPLY, "unverified_clue_change"

    if forge_claim and not _checked_forge(sentence, world):
        return UNCONFIRMED_REPLY, "unverified_forge_change"
    return sentence, None
