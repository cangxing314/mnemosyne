"""Report how the prompt context shrinks under different token budgets.

This is an offline measurement: it builds the same sections as build_context
and applies the priority trimmer.  It does not call a model.
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.agent.context_budget import build_sections, estimate_tokens, select_sections  # noqa: E402


def sample_state() -> dict:
    history = "\n".join(
        f"玩家：第{i}轮闲聊，炉火还旺，外面风小了些。\n老陈：嗯，坐吧。" for i in range(1, 41)
    )
    memories = "\n".join(
        f"· {key}：{text}" for key, text in (
            ("name", "玩家叫林风"), ("residence", "玩家住在灰烬山脉脚下的村子"),
            ("promise", "玩家答应给老陈带灰烬魔铁矿"), ("charcoal", "玩家在暴雪天送过一筐青炭"),
            ("apprentice", "玩家说阿福往王都去了"), ("letter", "玩家把信交给了孙六"),
            ("trust", "玩家帮老陈拉过风箱"), ("price", "玩家嫌匕首三十铜太贵"),
            ("hometown", "玩家从北边的雪原来"), ("food", "玩家爱吃麦饼"),
            ("hunter", "玩家认识猎户赵老三"), ("ore", "玩家认得灰烬魔铁矿"),
            ("sickle", "玩家要修镰刀"), ("dagger", "玩家想打一把匕首"),
            ("cloak", "玩家听说黑斗篷的人往东走"), ("weather", "玩家说那天雪很大"),
            ("job", "玩家是走货的"), ("visit_time", "玩家上次是午后到的"),
            ("fear", "玩家怕黑"), ("weapon_pref", "玩家喜欢用短刀"),
        )
    )
    lore = "\n".join(
        f"铁溪镇设定第{i}条：北境七镇之一，背靠灰烬山脉，冬天雪大，街尾是铁匠铺。" for i in range(1, 9)
    )
    evidence = [
        {"id": i, "kind": "eyewitness", "subject": "阿福", "direction": "王都",
         "quote": f"第{i}条线索原话，玩家在渡口看见阿福装货。", "correction_event_id": None}
        for i in range(1, 13)
    ]
    forge = {
        "available_iron": 1, "reserved_iron": 1,
        "orders": [
            {"id": 1, "work_key": "dagger", "name": "打一把铁匕首", "status": "paused",
             "delivery_day": 0, "price": 30},
            {"id": 2, "work_key": "sickle", "name": "修镰刀", "status": "queued",
             "delivery_day": 0, "price": 12},
        ],
        "pending_quote": None,
    }
    return {
        "history": history,
        "world_snapshot": {
            "trust": 2, "affection": 1,
            "quests": [{"title": "寻找阿福", "stage": 2, "letter_status": "sent"}],
            "inventory": [{"item_name": "学徒铜牌", "holder": "player:1"}],
            "evidence": evidence,
            "forge": forge,
        },
        "world_events": ["2026-12-01（第 1 轮）玩家此前来过铁匠铺"],
        "summary_text": "玩家改叫李四；答应送给孙六；暴雪那天送过一筐青炭。",
        "memories_text": memories,
        "lore_text": lore,
        "memory_evidence": [{"id": i, "key": f"k{i}", "kind": "semantic", "version": 1,
                             "source_event_id": i} for i in range(1, 6)],
        "tool_steps": [{"tool": "tool_interpret_clues", "result": {"ok": True, "stage": 2}}],
        "tool_result": "",
        "commission_result": None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("data/reports/context-budget/latest.json"))
    args = parser.parse_args()

    sections = build_sections(sample_state())
    rows = []
    for budget in (0, 6000, 3200, 2000, 1200):
        kept = select_sections(sections, budget)
        kept_names = [section.name for section in kept]
        dropped = [section.name for section in sections if section.name not in kept_names]
        rows.append({
            "budget": budget,
            "tokens": sum(estimate_tokens(section.text) for section in kept),
            "kept": kept_names,
            "dropped": dropped,
        })

    print(f"{'budget':>8}{'tokens':>8}  kept / dropped")
    for row in rows:
        print(f"{row['budget']:>8}{row['tokens']:>8}  {len(row['kept'])} / {len(row['dropped'])}")
        if row["dropped"]:
            print(f"{'':>16}dropped: {', '.join(row['dropped'])}")

    payload = {"sections": [{"name": s.name, "priority": s.priority, "tokens": estimate_tokens(s.text)}
                            for s in sections], "budgets": rows}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.out.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
