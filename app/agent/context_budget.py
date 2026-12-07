"""Approximate token accounting and priority trimming for the prompt context."""

from dataclasses import dataclass
import json
import os
import re

_CJK = re.compile(r"[\u4e00-\u9fff]")
_WORD = re.compile(r"[A-Za-z0-9_]+")
_PUNCT = re.compile(r"[^\sA-Za-z0-9_\u4e00-\u9fff]")
DEFAULT_BUDGET = 3200


def estimate_tokens(text: str) -> int:
    """Heuristic token count: CJK chars + Latin words + punctuation.

    It is not a tokenizer; it is stable across providers and good enough for
    deciding which optional context sections fit.
    """
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    words = len(_WORD.findall(text))
    punct = len(_PUNCT.findall(text))
    return max(1, int(cjk + words * 1.3 + punct * 0.5))


@dataclass(frozen=True)
class Section:
    name: str
    text: str
    priority: int          # higher = keep; >= 80 is mandatory


def _budget(value: int | None) -> int:
    if value is not None:
        return value
    try:
        return int(os.getenv("MNEMOSYNE_CONTEXT_BUDGET", str(DEFAULT_BUDGET)))
    except ValueError:
        return DEFAULT_BUDGET


def select_sections(sections: list[Section], budget: int | None = None) -> list[Section]:
    budget = _budget(budget)
    kept = [section for section in sections if section.text]
    if budget <= 0:
        return kept

    def total(items):
        return sum(estimate_tokens(item.text) for item in items)

    # Drop optional sections from the lowest priority until the budget fits.
    for section in sorted((item for item in kept if item.priority < 80), key=lambda item: item.priority):
        if total(kept) <= budget:
            break
        kept = [item for item in kept if item is not section]

    # Last resort: trim the largest remaining section instead of exceeding the
    # budget by a lot.  Mandatory sections stay until they are the only thing
    # left, which keeps the core prompt usable.
    while total(kept) > budget and kept:
        largest = max(range(len(kept)), key=lambda i: len(kept[i].text))
        section = kept[largest]
        excess = total(kept) - budget
        cut = max(40, int(excess * 1.5))
        if len(section.text) <= cut:
            if section.priority < 80:
                kept.pop(largest)
                continue
            break
        shortened = section.text[:-cut].rstrip()
        kept[largest] = Section(section.name, shortened, section.priority)
        if estimate_tokens(shortened) >= estimate_tokens(section.text):
            break
    return kept


def assemble_sections(sections: list[Section], budget: int | None = None) -> str:
    return "\n\n".join(section.text for section in select_sections(sections, budget))


def build_sections(state: dict) -> list[Section]:
    """Split the assembled context into priority-tagged sections.

    Kept here rather than in graph.py so offline reports can import it without
    constructing the model client.
    """
    world_snapshot = state["world_snapshot"]
    quests_text = "、".join(
        f"{q['title']}(stage {q['stage']}, 回信:{q.get('letter_status', 'not_sent')})"
        for q in world_snapshot["quests"]
    )
    items_text = "、".join(
        f"{i['item_name']}({i['holder']})" for i in world_snapshot["inventory"]
    )
    sections = [
        Section("最近的对话", f"【最近的对话】\n{state.get('history', '')}", 100),
        Section("世界状态", f"""【世界状态】
信任: {world_snapshot["trust"]} | 好感: {world_snapshot["affection"]}
任务: {quests_text}
物品: {items_text}""", 100),
    ]
    if state.get("world_events"):
        sections.append(Section(
            "已发生的来访与交付",
            "【已发生的来访与交付】（服务端记录，玩家问起时以此为准）\n" + "\n".join(state["world_events"]), 75,
        ))
    summary = state.get("summary_text", "")
    if summary:
        sections.append(Section(
            "早前的事（摘要）",
            f"【早前的事（摘要）】\n以下为玩家的历史原话。当前事实、证据和世界状态以生效记录为准。\n{summary}", 85,
        ))
    sections.append(Section("你对这个玩家的记忆", f"【你对这个玩家的记忆】\n{state['memories_text']}", 95))
    sections.append(Section("本轮相关的镇上知识", f"【本轮相关的镇上知识】\n{state['lore_text']}", 40))
    sections.append(Section(
        "可引用的记忆编号",
        "【可引用的记忆编号】\n" + json.dumps(state.get("memory_evidence", []), ensure_ascii=False), 30,
    ))
    sections.append(Section(
        "有效任务线索",
        "【有效任务线索】\n" + json.dumps(world_snapshot.get("evidence", []), ensure_ascii=False), 60,
    ))
    if world_snapshot.get("forge"):
        sections.append(Section(
            "工单与铁料",
            "【工单与铁料】\n" + json.dumps(world_snapshot["forge"], ensure_ascii=False), 55,
        ))
    if state.get("tool_steps"):
        sections.append(Section(
            "本轮工具回执，按顺序",
            "【本轮工具回执，按顺序】\n" + json.dumps(state["tool_steps"], ensure_ascii=False), 80,
        ))
    elif state.get("tool_result"):
        sections.append(Section("工具返回", "【工具返回】\n" + state["tool_result"], 80))
    if state.get("commission_result"):
        sections.append(Section(
            "委托结果",
            "【委托结果】\n" + json.dumps(state["commission_result"], ensure_ascii=False), 90,
        ))
    return sections
