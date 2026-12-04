"""由工具回执决定老陈在任务关键节点可以说什么。"""

import re

from app.agent.forge_reply import forge_quote_reply
from app.world.commission import EVIDENCE_OFFER, REPLIES

ACTION_REPLIES = {
    "remind_to_send": "上回说好替我给孙六送信。你先把信送到，我等他的消息。",
    "ask_for_reply": "信送到了，我记着。孙六若捎了回信，你带回来给我看看。",
    "reply_available": "回信在手了。我先核一眼，再定该往哪儿找。",
    "reply_verified": "孙六的回信核过了，往王都方向查。",
    "letter_verified": "孙六的回信核过了，里头说阿福随货车往王都方向走。先沿这条路打听。",
    "letter_not_received": "我这儿还没见到孙六的回信。等你把信带回来，我再核对。",
    "unclear_clue": "说细点。你亲眼见过，还是听谁说的？",
    "quote_not_in_player_turn": "这句我没听明白。你把亲眼见到的或听来的再说一遍。",
    "overlapping_clues": "这两件事分开说说。一件是你见着的，另一件是哪儿听来的？",
    "direction_not_in_quote": "往哪儿走，你这话还没说准。我先不定方向。",
    "unclear_correction": "你说的是哪条消息？把那段说清楚，我再改手记。",
}


_GLOVE_QUESTION = re.compile(
    r"(?:老陈)?(?:(?:炉边|炉旁)(?:挂着)?(?:的)?)?(?:(?:那|这|一)?副)?(?:小号)?(?:皮)?护手"
    r"(?:是谁(?:的|留下的)?|谁(?:的|留下的)|卖不卖|能卖吗|多少钱|怎么卖|卖吗)"
)


def guided_intent(message: str) -> str | None:
    text = re.sub(r"[\s，。！？、,.!?]", "", message)
    if _GLOVE_QUESTION.fullmatch(text):
        return "apprentice_intro"
    if text in ("我愿意替你给货郎孙六送信", "我帮你给孙六送信"):
        return "promise_letter"
    if text == "孙六的回信在这你瞧一眼":
        return "show_letter"
    return None


_HANDOFF_CLAIM = re.compile(
    r"(?:铜牌|牌子|信物)[^。！？\n]{0,16}(?:递给你|交给你|塞给你|给你了|递过来|交到你|在你(?:包|手)里|到手了)"
    r"|(?:递|塞|交|给|放)[^。！？\n]{0,12}(?:你手里|你包里|你掌心)"
)


def guard_unconfirmed_handoff(reply: str) -> str:
    if _HANDOFF_CLAIM.search(reply):
        return "先把阿福的消息说清楚。我好照着手上这点线索找。"
    return reply


def grounded_reply(state: dict) -> tuple[str, str] | None:
    """关键回复直接读取回执，普通剧情对话仍由角色生成。"""
    evidence = state.get("tool_steps", [])
    for step in reversed(evidence):
        tool = step["tool"]
        result = step["result"]
        code = result.get("code")
        if tool == "tool_quote_forge_order":
            reply = forge_quote_reply(result)
            if reply is not None:
                return reply, code
        if tool == "tool_offer_commission" and code == "offered":
            return EVIDENCE_OFFER, code
        if tool == "tool_offer_commission" and code in REPLIES:
            return REPLIES[code], code
        if code in ACTION_REPLIES:
            return ACTION_REPLIES[code], code
        if code == "clues_updated":
            kinds = set(result["recorded_kinds"])
            if result["retracted_clue_ids"]:
                reply = "旧说法我划掉了，新说法另记。" if kinds else "我把那条划掉了。接着按手上还站得住的线索找。"
            elif result["uncertain"]:
                reply = "能说准的我先记下。还有一句，你是自己见着的，还是听谁说的？"
            elif kinds == {"eyewitness", "rumor"}:
                reply = "你亲眼见的，和听人说的，我分开记。转来的话得再找人核一核。"
            elif result["supports_direction"]:
                reply = "你认得他，这条我记下了。先往王都方向打听。"
            elif kinds == {"rumor"}:
                reply = "这话我按听人说的记着。还得找人核一核。"
            else:
                reply = "你亲眼见的，我记下了。还得弄明白他去了哪儿。"
            return reply, code
        if code == "clue_retracted":
            return "我把那条划掉了。接着按手上还站得住的线索找。", code
        if code in ("duplicate_clue", "clue_recorded"):
            if result.get("kind") == "rumor":
                return "这话我按听人说的记着。你知道最早是谁见到的吗？", code
            if result.get("supports_direction"):
                return "你认得他，这条我记下了。先往王都方向打听。", code
            return "这条我记下了。你怎么认出是阿福的？", code

    commission = state.get("commission_result")
    if commission is not None:
        return REPLIES[commission["code"]], commission["code"]
    return None
