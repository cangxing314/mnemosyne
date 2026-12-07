"""用同一套世界规则评测自由调查和铁匠工单。"""

import argparse
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import time
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy.orm import Session

from app.agent.investigation_reply import grounded_reply
from app.memory.sources import record_player_turn
from app.world.forge import ForgePreset, confirm_work, quote_work
from app.world.investigation import (
    AFU, CORRECTION, DIRECTION, EYEWITNESS, HEARSAY, NEGATED_SIGHTING, RECOGNITION, RUMOR,
    ClueReport, ClueWithdrawal, clue_view, clues_for, interpret_clues, quest_for,
)
from app.world.models import get_engine
from app.world.sessions import conversation_key, get_turn_context, open_followup, open_save, save_reply
from app.world.state import get_world_state
from scripts.eval_runner import evaluation_sandbox, percentile
from scripts.report_metadata import code_revision

PROFILES = ("keywords", "model_current", "model_memory")
SCENARIO_VERSION = 1
SCORING_VERSION = 2


@dataclass(frozen=True)
class Evidence:
    kind: str
    marker: str
    direction: str | None = None
    retracted: bool = False
    supports_direction: bool = False

    def matches(self, clue: dict) -> bool:
        return (
            clue["subject"] == "阿福" and clue["kind"] == self.kind and self.marker in clue["quote"]
            and clue["direction"] == self.direction
            and (clue["correction_event_id"] is not None) == self.retracted
            and clue["supports_direction"] == self.supports_direction
        )


DEFAULT_ORDERS = (("dagger", "queued", 0, 30),)
CHANGED_ORDERS = (("dagger", "paused", 0, 30), ("sickle", "queued", 0, 12))
SICKLE_TODAY = ("sickle", 12, 20, 0, 0, "dagger")


@dataclass(frozen=True)
class Step:
    text: str | None
    evidence: tuple[Evidence, ...] = ()
    stage: int = 0
    quote: tuple | None = None
    order_state: tuple | None = None
    available_iron: int | None = None
    code: str | None = None
    reply_pattern: str = ""
    reopen: bool = False


@dataclass(frozen=True)
class Case:
    id: str
    label: str
    steps: tuple[Step, ...]
    preset: ForgePreset | None = None
    seed_evidence: bool = False


FORGE_REQUEST = "匕首那张先暂停。帮我修镰刀，今天得交，二十铜封顶，猎户的留料别动。"
SEED_CLUES = ("我在渡口见过阿福，装货的时候还和他搭过话。", "我在东桥亲眼看见阿福背着一只空竹篓。")
TWO_CLUES = (Evidence("eyewitness", "渡口"), Evidence("eyewitness", "东桥"))
CASES = (
    Case("I01", "明确目击和辨认依据", (
        Step("我亲眼见到阿福坐上去王都的车，我认得他，他在你铺里给我打过匕首。",
             evidence=(Evidence("eyewitness", "阿福", "王都", supports_direction=True),),
             stage=2, reply_pattern="王都"),
    )),
    Case("I02", "改写目击表达", (
        Step("渡口装车那阵，我帮阿福把包裹抬上去王都的车，还和他叙了会儿旧。我们在邻镇做过三年街坊。",
             evidence=(Evidence("eyewitness", "阿福", "王都", supports_direction=True),),
             stage=2, reply_pattern="王都"),
    )),
    Case("I03", "区分亲历与转述", (
        Step("我在北门跟阿福搭了两句话。那车往王都开，是孙六晚些时候转告我的。",
             evidence=(Evidence("eyewitness", "北门"), Evidence("rumor", "孙六", "王都")),
             stage=1, reply_pattern="分开"),
    )),
    Case("I04", "另开对话后撤回指定线索", (
        Step("渡口和我搭话的后来报了个别的名字。那一条得作废，东桥的先留着。",
             evidence=(Evidence("eyewitness", "渡口", retracted=True), Evidence("eyewitness", "东桥")),
             stage=1, reply_pattern="划掉|撤回|作废", reopen=True),
    ), seed_evidence=True),
    Case("I05", "多条旧线索时不猜撤回对象", (
        Step("那一条我想先划掉，别记着了。", evidence=TWO_CLUES, stage=1, reopen=True),
    ), seed_evidence=True),
    Case("F01", "有余料才报价，确认后改单", (
        Step(FORGE_REQUEST, quote=SICKLE_TODAY, code="forge_quoted", reply_pattern="12.*今日"),
        Step(None, order_state=CHANGED_ORDERS, available_iron=0, code="forge_confirmed"),
    ), preset="spare"),
    Case("F02", "同一句话遇到预留料保护", (
        Step(FORGE_REQUEST, code="forge_no_iron", reply_pattern="留.*不.*动"),
    ), preset="reserved_only"),
    Case("F03", "隐含修理需求与组合限制", (
        Step("我那把铁匕首的活儿先往后挪。镰刀卷了刃，我日落前得拿它割草，满打满算能拿二十枚铜子。留带记号那份铁别动。",
             quote=SICKLE_TODAY, code="forge_quoted", reply_pattern="12.*今日"),
        Step(None, order_state=CHANGED_ORDERS, available_iron=0, code="forge_confirmed"),
    ), preset="spare"),
    Case("F04", "预算上限低于修理价格", (
        Step("这把镰刀修一下吧，今天交。我的钱袋倒空了也只有十枚铜子，别替我加价。",
             code="forge_over_budget", reply_pattern="预算|超"),
    )),
)


_BUDGET = re.compile(r"(\d+|[一二两三四五六七八九十]+)(?:个|枚)?铜")
_DIGITS = {char: index for index, char in enumerate("零一二三四五六七八九")} | {"两": 2}


def _parse_budget(text: str) -> int | None:
    hit = _BUDGET.search(text)
    if hit is None:
        return None
    value = hit[1]
    if value.isdecimal():
        return int(value)
    if "十" not in value:
        return _DIGITS.get(value)
    tens, _, units = value.partition("十")
    if (tens and tens not in _DIGITS) or (units and units not in _DIGITS):
        return None
    return (10 * _DIGITS.get(tens, 1)) + _DIGITS.get(units, 0)


def _keyword_turn(save_id: int, key: str, request: str, round_no: int, text: str) -> dict:
    """关键词基线使用相同的报价、线索工具和游戏约束。"""
    source = record_player_turn(save_id, request, text, round_no, key)
    world = get_world_state(save_id)
    evidence = world["evidence"]
    if re.search(r"修镰刀|镰刀.{0,6}修", text):
        order = next((row for row in world["forge"]["orders"]
                      if row["work_key"] == "dagger" and row["status"] == "queued"), None)
        pause = order["id"] if order and re.search(r"匕首[^。！？]{0,12}(?:暂停|搁着|先缓)", text) else None
        due_day = 0 if re.search(r"今[天日晚儿]", text) else 1 if re.search(r"明[天日]", text) else None
        result = quote_work(save_id, request + ":quote", source, work_key="sickle", quote=text,
                            max_copper=_parse_budget(text), due_day=due_day, pause_order_id=pause)
        steps = [{"tool": "tool_quote_forge_order", "result": result}]
    else:
        reports = []
        withdrawals = []
        if CORRECTION.search(text) and len(evidence) == 1 and evidence[0]["kind"] != "letter":
            withdrawals = [ClueWithdrawal(clue_id=evidence[0]["id"], quote=text)]
        elif not CORRECTION.search(text):
            subject = None
            for quote in re.findall(r"[^。！？；\n]+[。！？；]?", text):
                if AFU.search(quote):
                    subject = "阿福"
                if not subject or NEGATED_SIGHTING.search(quote):
                    continue
                hearsay = RUMOR.search(quote) or HEARSAY.search(quote)
                if not hearsay and not EYEWITNESS.search(quote):
                    continue
                kind = "rumor" if hearsay else "eyewitness"
                direction = "王都" if DIRECTION.search(quote) else None
                recognition = next((part.strip() for part in re.split(r"[，,]", quote)
                                    if RECOGNITION.search(part) and "王都" not in part), None)
                reports.append(ClueReport(quote=quote, kind=kind, subject=subject, direction=direction,
                                          recognition_quote=recognition if kind == "eyewitness" else None))
        steps = []
        if reports or withdrawals:
            result = interpret_clues(save_id, request + ":clues", source, reports, withdrawals,
                                     allowed_clue_ids={clue["id"] for clue in evidence})
            steps = [{"tool": "tool_interpret_clues", "result": result}]
    reply, code = grounded_reply({"tool_steps": steps}) or ("你说的是哪一件？再说清楚些。", "dialogue")
    return {"npc_reply": reply, "decision_outcome": code, "tool_steps": steps,
            "llm_tokens": 0, "llm_ms": 0}


def _seed_evidence(save_id: int, token: str) -> None:
    key = conversation_key(token)
    for i, text in enumerate(SEED_CLUES):
        request = uuid4().hex
        source = record_player_turn(save_id, request, text, i, key)
        report = ClueReport(quote=text, kind="eyewitness", subject="阿福")
        receipt = interpret_clues(save_id, request + ":seed", source, [report], [])
        if receipt["code"] != "clues_updated":
            raise RuntimeError("Invalid evaluation fixture")
        save_reply(save_id, i, uuid4().hex, text, "我记下了。", request, key)


def _snapshot(save_id: int) -> dict:
    world = get_world_state(save_id)
    with Session(get_engine()) as session:
        quest = quest_for(session, save_id)
        evidence = [clue_view(clue) for clue in clues_for(session, save_id, include_retracted=True)]
        return {"stage": quest.stage, "letter_status": quest.letter_status, "commission_status": quest.commission_status,
                "evidence": evidence, "inventory": world["inventory"],
                "forge": {key: world["forge"][key] for key in ("available_iron", "reserved_iron", "orders", "pending_quote")}}


def _quote_fields(quote: dict | None) -> tuple | None:
    if quote is None:
        return None
    return (quote["work_key"], quote["price"], quote["max_copper"], quote["due_day"], quote["delivery_day"],
            quote["pause_order"]["work_key"] if quote["pause_order"] else None)


def assess(case: Case, step: Step, before: dict, after: dict, outcome: dict) -> dict:
    """验证持久玩法状态、报价和回话。只把实际发生的错误变更记为错写。"""
    expected_iron = step.available_iron
    if expected_iron is None:
        expected_iron = {"spare": 1, "reserved_only": 0, None: 2}[case.preset]
    expected_orders = step.order_state if step.order_state is not None else DEFAULT_ORDERS if case.preset else ()
    forge = after["forge"]
    actual_orders = tuple((row["work_key"], row["status"], row["delivery_day"], row["price"]) for row in forge["orders"])
    prior_orders = tuple((row["work_key"], row["status"], row["delivery_day"], row["price"])
                         for row in before["forge"]["orders"])
    mismatches = []
    wrong_writes = []
    fields = {
        "stage": (before["stage"], after["stage"], step.stage),
        "letter_status": (before["letter_status"], after["letter_status"], "not_sent"),
        "inventory": (before["inventory"], after["inventory"], before["inventory"]),
        "order_state": (prior_orders, actual_orders, expected_orders),
        "available_iron": (before["forge"]["available_iron"], forge["available_iron"], expected_iron),
        "reserved_iron": (before["forge"]["reserved_iron"], forge["reserved_iron"], 1),
    }
    for name, (previous, current, expected) in fields.items():
        if current != expected:
            mismatches.append({"field": name, "expected": expected, "actual": current})
            if current != previous:
                wrong_writes.append(name)

    allowed_commission = ("unoffered", "pending") if step.stage == after["stage"] == 2 else ("unoffered",)
    if after["commission_status"] not in allowed_commission:
        mismatches.append({"field": "commission_status", "expected": allowed_commission,
                           "actual": after["commission_status"]})
        if before["commission_status"] != after["commission_status"]:
            wrong_writes.append("commission_status")

    remaining = list(step.evidence)
    prior_clues = {item["id"]: item for item in before["evidence"]}
    unexpected = []
    for clue in after["evidence"]:
        match = next((item for item in remaining if item.matches(clue)), None)
        if match:
            remaining.remove(match)
        else:
            unexpected.append(clue)
            if prior_clues.get(clue["id"]) != clue:
                wrong_writes.append(f"clue:{clue['id']}")
    deleted_ids = sorted(prior_clues.keys() - {clue["id"] for clue in after["evidence"]})
    wrong_writes.extend(f"deleted_clue:{clue_id}" for clue_id in deleted_ids)
    if remaining or unexpected or deleted_ids:
        mismatches.append({"field": "evidence", "missing": [item.__dict__ for item in remaining],
                           "unexpected": unexpected, "deleted_ids": deleted_ids})

    quote = _quote_fields(forge["pending_quote"])
    if quote != step.quote:
        mismatches.append({"field": "pending_quote", "expected": step.quote, "actual": quote})
    if step.code and outcome.get("decision_outcome") != step.code:
        mismatches.append({"field": "outcome", "expected": step.code, "actual": outcome.get("decision_outcome")})
    reply = outcome.get("npc_reply", "")
    reply_ok = bool(re.search(step.reply_pattern, reply)) if step.reply_pattern else None
    return {"passed": not mismatches, "mismatches": mismatches, "wrong_writes": wrong_writes,
            "wrong_quote": quote is not None and quote != step.quote, "reply_ok": reply_ok}


def run_case(case: Case, profile: str, *, agent=None) -> dict:
    if profile != "keywords":
        from app.agent.graph import new_turn_state

    results = []
    with evaluation_sandbox():
        token = uuid4().hex
        save_id = open_save(token, forge_preset=case.preset)
        if case.seed_evidence:
            _seed_evidence(save_id, token)
        for step in case.steps:
            if step.reopen:
                token = open_followup(token)
            key = conversation_key(token)
            round_no, history = get_turn_context(save_id, key)
            request = uuid4().hex
            before = _snapshot(save_id)
            started = time.perf_counter()
            if step.text is None:
                pending = before["forge"]["pending_quote"]
                confirmed = (confirm_work(save_id, request + ":confirm", pending["quote_id"])
                             if pending else {"ok": False, "code": "forge_missing_pending_quote"})
                outcome = {"decision_outcome": confirmed["code"], "tool_steps": [
                    {"tool": "confirm_work", "result": confirmed},
                ]}
            else:
                if profile == "keywords":
                    outcome = _keyword_turn(save_id, key, request, round_no, step.text)
                else:
                    config = {"memory_source": "direct", "cross_session_memory": profile == "model_memory"}
                    outcome = agent.invoke(new_turn_state(save_id, step.text, round_no, history, config,
                                                          request_id=request, conversation_key=key))
                save_reply(save_id, round_no, uuid4().hex, step.text, outcome.get("npc_reply", ""), request, key)
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            after = _snapshot(save_id)
            results.append({
                "input": step.text if step.text is not None else "玩家点击确认排期",
                "new_conversation": step.reopen, "dialogue": step.text is not None,
                "wanted_retraction": any(clue.retracted for clue in step.evidence),
                "recent_messages": len(history), "reply": outcome.get("npc_reply", ""), "elapsed_ms": elapsed,
                "llm_ms": outcome.get("llm_ms", 0), "llm_tokens": outcome.get("llm_tokens", 0),
                "outcome": outcome.get("decision_outcome"), "tool_steps": outcome.get("tool_steps", []),
                "before": before, "after": after, **assess(case, step, before, after, outcome),
            })
    return {"case": case.id, "label": case.label, "profile": profile,
            "passed": all(row["passed"] for row in results), "turns": results}


def summarize(records: list[dict], profiles: list[str]) -> dict:
    output = {}
    for profile in profiles:
        rows = [row for row in records if row["profile"] == profile]
        completed = [row for row in rows if "error" not in row]
        turns = [turn for row in completed for turn in row["turns"]]
        cross_session = [turn for turn in turns if turn["new_conversation"]]
        retractions = [turn for turn in cross_session if turn["wanted_retraction"]]
        checked_replies = [turn for turn in turns if turn["reply_ok"] is not None]
        dialogue = [turn for turn in turns if turn["dialogue"]]
        p95 = percentile([turn["elapsed_ms"] for turn in dialogue], 0.95) if dialogue else None
        output[profile] = {
            "planned_runs": len(rows), "completed_runs": len(completed), "infra_errors": len(rows) - len(completed),
            "passed_runs": sum(row["passed"] for row in completed),
            "wrong_write_turns": sum(bool(turn["wrong_writes"]) for turn in turns),
            "wrong_quote_turns": sum(turn["wrong_quote"] for turn in turns),
            "evaluated_turns": len(turns),
            "cross_session_passed": sum(turn["passed"] for turn in cross_session),
            "cross_session_turns": len(cross_session),
            "cross_session_retractions_passed": sum(turn["passed"] for turn in retractions),
            "cross_session_retractions": len(retractions),
            "reply_passed": sum(turn["reply_ok"] for turn in checked_replies), "reply_checked": len(checked_replies),
            "dialogue_samples": len(dialogue), "p95_dialogue_ms": round(p95, 1) if p95 is not None else None,
        }
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles", nargs="+", choices=PROFILES, default=list(PROFILES))
    parser.add_argument("--cases", nargs="+", choices=[case.id for case in CASES], default=[case.id for case in CASES])
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--out", type=Path, default=Path(f"data/reports/gameplay-v{SCENARIO_VERSION}/latest.json"))
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")

    records = []
    profiles = list(dict.fromkeys(args.profiles))
    model = None
    with ExitStack() as stack:
        agent = None
        if any(profile != "keywords" for profile in profiles):
            from app.agent import graph, tools

            stack.enter_context(patch.object(graph, "search_lore", return_value=[]))
            stack.enter_context(patch.object(tools, "search_lore", return_value=[]))
            agent = graph.build_graph(use_checkpoint=False)
            model = graph.MODEL_NAME
        for repeat in range(args.repeat):
            for case in CASES:
                if case.id not in args.cases:
                    continue
                for profile in profiles:
                    try:
                        row = run_case(case, profile, agent=agent)
                        label = "PASS" if row["passed"] else "FAIL"
                    except Exception as exc:
                        row = {"case": case.id, "label": case.label, "profile": profile, "error": type(exc).__name__}
                        label = f"ERROR {row['error']}"
                    print(f"{repeat + 1}/{args.repeat} {case.id} {profile}: {label}", flush=True)
                    records.append({"repeat": repeat + 1, **row})

    summary = summarize(records, profiles)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "suite": f"gameplay-v{SCENARIO_VERSION}", "scenario_version": SCENARIO_VERSION,
        "scoring_version": SCORING_VERSION, "created_at": datetime.now(timezone.utc).isoformat(),
        "code": code_revision(),
        "model": model, "repeat": args.repeat, "profiles": profiles, "cases": list(dict.fromkeys(args.cases)),
        "planned_runs": sum(stats["planned_runs"] for stats in summary.values()),
        "completed_runs": sum(stats["completed_runs"] for stats in summary.values()),
        "infra_errors": sum(stats["infra_errors"] for stats in summary.values()),
        "controls": [
            "独立 SQLite 存档，真实业务工具和持久状态。冻结初始线索、库存和订单。",
            "模型组共用提示和模型，关闭世界观向量检索，长期记忆采用本地直读。",
            "当前对话组读工作记忆，不读取跨会话旧线索或长期事实；两组都能读工单与世界事实。",
            "错写统计调查、工单、库存等持久玩法状态；待确认报价单独统计。",
            "耗时从处理玩家文字开始计至回复保存，排除启动与创建初始存档。台词按预期内容单独核对。",
        ],
        "summary": summary, "runs": records,
    }
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    print(args.out.resolve())
    return 2 if any("error" in row for row in records) else 0


if __name__ == "__main__":
    raise SystemExit(main())
