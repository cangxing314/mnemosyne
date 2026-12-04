"""保存阿福线索，并用游戏记录核对孙六的回信。"""

from hashlib import sha256
import re
from typing import Literal

from pydantic import BaseModel, Field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.memory.models import Memory, MemoryEvent
from app.memory.sources import record_world_event
from app.memory.store import find_active
from app.world.actions import execute_action, lock_save
from app.world.commission import QUEST
from app.world.models import Quest, QuestClue, get_engine

APPRENTICE_INTRO = "apprentice_intro"
SUN_LIU_REPLY = "孙六的回信：货簿记着，阿福随一辆货车往王都方向去了。"
RUMOR = re.compile(r"听[^，。！？]{0,16}说|有人说|听闻|据说|传闻")
EYEWITNESS = re.compile(r"亲眼|我(?:自己)?[^，。！？]{0,14}(?:见到|见过|看到|看见|碰见)")
RECOGNITION = re.compile(r"认得|认出|打过|他给我|跟他聊|一起|在你(?:铺|店)")
DIRECTION = re.compile(r"(?:去|往|朝|向)王都|王都方向|王都那条路")
CORRECTION = re.compile(r"认错|看错|说错|收回|不是阿福")
AFU = re.compile(r"阿福|你(?:的)?(?:徒弟|学徒)")


HEARSAY = re.compile(r"告诉我|跟我说|跟我讲|转告我|捎话|听来的")
NEGATED_SIGHTING = re.compile(r"(?:没(?:有|亲眼)?|从未)(?:见过|看见|看到|见到)|不是亲眼")
QUESTION_OR_HYPOTHESIS = re.compile(r"^(?:如果|假如|要是)|[？?]|[吗么][。！!]*$")


class ClueReport(BaseModel):
    quote: str = Field(min_length=1, max_length=2000, description="本轮原话中包含主张及其来源的连续片段")
    kind: Literal["eyewitness", "rumor", "uncertain"]
    subject: Literal["阿福", "黑斗篷的人"]
    direction: Literal["王都"] | None = None
    recognition_quote: str | None = Field(default=None, max_length=2000,
                                          description="目击原话中能说明如何认出阿福的连续片段")


class ClueWithdrawal(BaseModel):
    clue_id: int = Field(ge=1, description="手记中已存在并且指向明确的线索编号")
    quote: str = Field(min_length=1, max_length=2000, description="本轮表达撤回或更正的连续原话")


def quest_for(session: Session, save_id: int) -> Quest | None:
    return session.scalar(select(Quest).where(Quest.save_id == save_id, Quest.quest_key == QUEST))


def apprentice_introduced(session: Session, save_id: int) -> bool:
    return session.scalar(select(MemoryEvent.id).where(
        MemoryEvent.save_id == save_id, MemoryEvent.kind == APPRENTICE_INTRO,
        MemoryEvent.request_key == "forge_gloves",
    )) is not None


def introduce_apprentice(save_id: int) -> None:
    with Session(get_engine()) as session, session.begin():
        if lock_save(session, save_id):
            record_world_event(session, save_id, APPRENTICE_INTRO, "forge_gloves",
                               "老陈说起护手的主人，他的学徒阿福外出送货后失踪了。")


def clues_for(session: Session, save_id: int, *, include_retracted: bool = False) -> list[QuestClue]:
    query = select(QuestClue).where(QuestClue.save_id == save_id)
    if not include_retracted:
        query = query.where(QuestClue.correction_event_id.is_(None))
    return list(session.scalars(query.order_by(QuestClue.id)))


def clue_view(clue: QuestClue) -> dict:
    return {
        "id": clue.id, "kind": clue.kind, "subject": clue.subject, "direction": clue.direction,
        "quote": clue.quote, "source_event_id": clue.source_event_id,
        "correction_event_id": clue.correction_event_id, "supports_direction": clue.supports_direction,
    }


def _update_stage(session: Session, quest: Quest, *, correction: bool = False) -> None:
    if quest.stage == 3:
        return
    active = clues_for(session, quest.save_id)
    stage = 2 if any(clue.supports_direction for clue in active) else int(bool(active))
    quest.stage = stage if correction else max(quest.stage, stage)
    if quest.stage < 2 and quest.commission_status == "pending":
        quest.commission_status = "unoffered"


def _upsert_clue(session: Session, quest: Quest, source: MemoryEvent, *, fingerprint: str,
                  kind: str, subject: str, direction: str | None, quote: str, confirmed: bool) -> dict:
    digest = sha256(fingerprint.encode()).hexdigest()
    clue = session.scalar(select(QuestClue).where(
        QuestClue.save_id == quest.save_id, QuestClue.fingerprint == digest,
    ))
    if clue is not None:
        return {"ok": False, "code": "duplicate_clue", "stage": quest.stage, **clue_view(clue)}
    clue = QuestClue(
        save_id=quest.save_id, fingerprint=digest, kind=kind, subject=subject,
        direction=direction, quote=quote, source_event_id=source.id, supports_direction=confirmed,
    )
    session.add(clue)
    session.flush()
    _update_stage(session, quest)
    return {"ok": True, "code": "clue_recorded", "stage": quest.stage, **clue_view(clue)}


def _report(session: Session, quest: Quest, source: MemoryEvent, quote: str) -> dict:
    sentence = source.text.strip()
    if not quote or quote not in sentence:
        return {"ok": False, "code": "quote_not_in_player_turn"}
    if re.search(r"^(?:如果|假如|要是)|[吗么][？?。！!]*$|是不是|不是亲眼|没(?:亲眼)?(?:看见|见到)|我没(?:见|看)|我不(?:认识|认得)", sentence):
        return {"ok": False, "code": "unclear_clue"}
    subject = "阿福" if AFU.search(quote) else "黑斗篷的人" if "黑斗篷" in quote else None
    eyewitness = EYEWITNESS.search(quote) and not RUMOR.search(sentence)
    if subject is None or not (eyewitness or RUMOR.search(sentence)):
        return {"ok": False, "code": "unclear_clue"}
    direction = "王都" if DIRECTION.search(quote) else None
    kind = "eyewitness" if eyewitness else "rumor"
    confirmed = bool(eyewitness and subject == "阿福" and direction and RECOGNITION.search(quote))
    speaker = "player" if eyewitness else "sun_liu" if "孙六" in sentence else "reported"
    detail = "黑斗篷" if "黑斗篷" in quote else direction or ("邻镇" if "邻镇" in quote else "见闻")
    return _upsert_clue(
        session, quest, source, fingerprint=f"{kind}:{speaker}:{subject}:{detail}:{confirmed}",
        kind=kind, subject=subject, direction=direction, quote=quote, confirmed=confirmed,
    )


def edit_clue(save_id: int, action_id: str, source_event_id: int | None,
              operation: str, quote: str, clue_id: int | None) -> dict:
    def apply(session):
        quest = quest_for(session, save_id)
        source = session.get(MemoryEvent, source_event_id) if source_event_id else None
        if quest is None or source is None or source.save_id != save_id or source.kind != "player_turn":
            return {"ok": False, "code": "missing_source"}
        if operation == "record":
            return _report(session, quest, source, quote.strip())

        clue = session.get(QuestClue, clue_id) if clue_id is not None else None
        if (clue is None or clue.save_id != save_id or clue.kind == "letter" or
                clue.correction_event_id is not None or not CORRECTION.search(source.text)):
            return {"ok": False, "code": "unclear_correction"}
        clue.correction_event_id = source.id
        _update_stage(session, quest, correction=True)
        return {"ok": True, "code": "clue_retracted", "stage": quest.stage, **clue_view(clue)}

    return execute_action(
        save_id, action_id, "afu_clue",
        {"source": source_event_id, "operation": operation, "quote": quote, "clue_id": clue_id}, apply,
    )


def interpret_clues(save_id: int, action_id: str, source_event_id: int | None,
                    reports: list[ClueReport], withdrawals: list[ClueWithdrawal], *,
                    allowed_clue_ids: set[int] | None = None) -> dict:
    """使用带原话的分类提案更新调查手记，一轮内的多条变更一起提交。"""
    args = {"source": source_event_id, "reports": [report.model_dump() for report in reports],
            "withdrawals": [item.model_dump() for item in withdrawals]}

    def apply(session):
        quest = quest_for(session, save_id)
        source = session.get(MemoryEvent, source_event_id) if source_event_id else None
        if quest is None or source is None or source.save_id != save_id or source.kind != "player_turn":
            return {"ok": False, "code": "missing_source"}

        text = source.text
        spans = []
        for report in reports:
            quote = report.quote.strip()
            offset = text.find(quote) if quote else -1
            if offset < 0 or (report.recognition_quote and report.recognition_quote.strip() not in quote):
                return {"ok": False, "code": "quote_not_in_player_turn"}
            end = offset + len(quote)
            if any(offset < last and start < end for start, last in spans):
                return {"ok": False, "code": "overlapping_clues"}
            spans.append((offset, end))
            if report.direction and report.direction not in quote:
                return {"ok": False, "code": "direction_not_in_quote"}

        to_withdraw = {}
        for item in withdrawals:
            quote = item.quote.strip()
            if not quote or quote not in text:
                return {"ok": False, "code": "quote_not_in_player_turn"}
            clue = session.get(QuestClue, item.clue_id)
            if (clue is None or clue.save_id != save_id or clue.kind == "letter"
                    or (allowed_clue_ids is not None and clue.id not in allowed_clue_ids)
                    or clue.correction_event_id is not None or quote == clue.quote
                    or QUESTION_OR_HYPOTHESIS.search(quote)):
                return {"ok": False, "code": "unclear_correction"}
            to_withdraw[clue.id] = clue

        recorded, duplicates = [], []
        uncertain = False
        for report in reports:
            quote = report.quote.strip()
            if (report.kind == "uncertain" or QUESTION_OR_HYPOTHESIS.search(quote)
                    or (report.kind == "eyewitness" and NEGATED_SIGHTING.search(quote))):
                uncertain = True
                continue
            kind = "rumor" if RUMOR.search(quote) or HEARSAY.search(quote) else report.kind
            # 转述可以留下调查方向的说法。升到可发委托的方向，需要同条目击里的辨认依据。
            recognition = (report.recognition_quote or "").strip()
            confirmed = bool(kind == "eyewitness" and report.subject == "阿福" and report.direction
                             and len(recognition) >= 4 and report.direction not in recognition
                             and not (RUMOR.search(text) or HEARSAY.search(text)))
            normalized = re.sub(r"[\s，。！？、,.!?]+", "", quote)
            result = _upsert_clue(
                session, quest, source, fingerprint=f"interpreted:{report.subject}:{kind}:{normalized}",
                kind=kind, subject=report.subject, direction=report.direction, quote=quote, confirmed=confirmed,
            )
            (recorded if result["ok"] else duplicates).append(result)

        for clue in to_withdraw.values():
            clue.correction_event_id = source.id
        if to_withdraw:
            _update_stage(session, quest, correction=True)

        if not recorded and not to_withdraw:
            if duplicates and not uncertain:
                return duplicates[0]
            return {"ok": False, "code": "unclear_clue"}
        return {
            "ok": True, "code": "clues_updated", "stage": quest.stage, "source_event_id": source.id,
            "clue_ids": [entry["id"] for entry in recorded] + list(to_withdraw),
            "retracted_clue_ids": list(to_withdraw),
            "recorded_kinds": [entry["kind"] for entry in recorded],
            "supports_direction": any(entry["supports_direction"] for entry in recorded),
            "uncertain": uncertain,
        }

    return execute_action(save_id, action_id, "afu_interpret_clues", args, apply)


def is_letter_promise(memory: Memory | None) -> bool:
    if memory is None or memory.key != "promise" or memory.kind != "commitment" or not memory.is_active:
        return False
    text = memory.content_raw
    return ("孙六" in text and "信" in text and bool(re.search(r"送|交|递", text))
            and not re.search(r"不(?:再|准备|会|愿意|打算|想|用|去|送)|取消|作废|拒绝", text))


def _memory_reference(memory: Memory) -> dict:
    return {"memory_id": memory.id, "memory_version": memory.version,
            "memory_source_event_id": memory.source_event_id}


def followup_letter(save_id: int, memory_id: int, allowed_memory_ids: set[int]) -> dict:
    with Session(get_engine()) as session:
        memory = session.get(Memory, memory_id) if memory_id in allowed_memory_ids else None
        if not is_letter_promise(memory) or memory.user_id != str(save_id):
            return {"ok": False, "code": "no_matching_promise"}
        quest = quest_for(session, save_id)
        if quest is None:
            return {"ok": False, "code": "quest_not_found"}
        codes = {"not_sent": "remind_to_send", "sent": "ask_for_reply",
                 "received": "reply_available", "verified": "reply_verified"}
        return {"ok": True, "code": codes[quest.letter_status],
                "letter_status": quest.letter_status, **_memory_reference(memory)}


def courier_action(save_id: int, action_id: str, operation: str) -> dict:
    """游戏端确认实际送达和取回回信，台词不能写入这两个状态。"""
    def apply(session):
        quest = quest_for(session, save_id)
        if quest is None:
            return {"ok": False, "code": "quest_not_found"}
        if operation == "deliver":
            memory = find_active(session, user_id=str(save_id), key="promise")
            if quest.letter_status != "not_sent":
                return {"ok": False, "code": "already_sent", "letter_status": quest.letter_status}
            if not is_letter_promise(memory):
                return {"ok": False, "code": "no_matching_promise"}
            event = record_world_event(session, save_id, "letter_sent", action_id, "询问信已交给货郎孙六。")
            quest.letter_status = "sent"
            return {"ok": True, "code": "letter_sent", "source_event_id": event.id,
                    "letter_status": quest.letter_status, **_memory_reference(memory)}
        if operation == "bring_back" and quest.letter_status == "sent":
            event = record_world_event(session, save_id, "letter_received", action_id, SUN_LIU_REPLY)
            quest.letter_status = "received"
            return {"ok": True, "code": "letter_received", "source_event_id": event.id,
                    "letter_status": quest.letter_status}
        return {"ok": False, "code": "letter_unavailable", "letter_status": quest.letter_status}

    return execute_action(save_id, action_id, "afu_courier", {"operation": operation}, apply)


def verify_letter(save_id: int, action_id: str) -> dict:
    def apply(session):
        quest = quest_for(session, save_id)
        if quest is None or quest.letter_status not in ("received", "verified"):
            return {"ok": False, "code": "letter_not_received"}
        event = session.scalar(select(MemoryEvent).where(
            MemoryEvent.save_id == save_id, MemoryEvent.kind == "letter_received",
        ).order_by(MemoryEvent.id.desc()).limit(1))
        if event is None:
            return {"ok": False, "code": "letter_not_received"}
        result = _upsert_clue(
            session, quest, event, fingerprint="letter:sun_liu:kingdom",
            kind="letter", subject="阿福", direction="王都", quote=event.text, confirmed=True,
        )
        quest.letter_status = "verified"
        return {**result, "ok": True, "code": "letter_verified", "letter_status": quest.letter_status}

    return execute_action(save_id, action_id, "afu_verify_letter", {}, apply)
