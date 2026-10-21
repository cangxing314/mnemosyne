"""只读产品统计。缺失指标保留为空，历史模型调用耗时不等于用户等待时间。"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def distribution(values: Iterable[Any]) -> dict:
    """分位数采用线性插值：排序后在 (n-1)*q 位置取值，n=1 时返回该样本。"""
    raw = list(values)
    numbers = sorted(n for value in raw if (n := _number(value)) is not None)
    count = len(numbers)

    def quantile(q: float) -> float | None:
        if not count:
            return None
        index = (count - 1) * q
        lo, hi = math.floor(index), math.ceil(index)
        return round(numbers[lo] + (numbers[hi] - numbers[lo]) * (index - lo), 2)

    return {
        "n": count, "missing": len(raw) - count,
        "mean": round(sum(numbers) / count, 2) if count else None,
        "p50": quantile(.5), "p95": quantile(.95),
        "min": numbers[0] if count else None, "max": numbers[-1] if count else None,
        "total": round(sum(numbers), 2) if count else None,
    }


def summarize_runs(records: Iterable[dict], player_id: int | None = None) -> dict:
    """只统计指定玩家的运行记录；返回值不包含身份、原文或异常消息。"""
    selected = [r for r in records if isinstance(r, dict)
                and (player_id is None or r.get("player_id") == player_id)]
    statuses = Counter(str(r.get("status") or "unknown") for r in selected)
    finished = sum(n for key, n in statuses.items() if key not in ("running", "unknown"))
    failure_count = statuses["reply_failed"] + statuses["save_failed"]
    evaluated = statuses["ok"] + failure_count
    node_samples: dict[str, list] = defaultdict(list)
    for record in selected:
        for node in record.get("nodes") or []:
            if isinstance(node, dict) and isinstance(node.get("name"), str):
                node_samples[node["name"]].append(node.get("ms"))
    return {
        "record_count": len(selected), "completed_count": finished,
        "status_counts": dict(statuses), "failure_count": failure_count,
        "admission_rejected_count": statuses["busy"] + statuses["queue_timeout"],
        "cancelled_count": statuses["cancelled"],
        "failure_rate": round(failure_count / evaluated, 4) if evaluated else None,
        "failure_rate_samples": evaluated,
        "failure_rate_denominator": "ok、reply_failed、save_failed 三类已记录执行；拒绝、排队超时和取消另列",
        "metrics": {field: distribution(
                        r.get(field) if field != "duration_ms" or r.get("status") not in ("running", None)
                        else None for r in selected)
                    for field in ("duration_ms", "queue_ms", "first_token_ms", "reply_ms", "save_ms")},
        "nodes": {name: distribution(values) for name, values in sorted(node_samples.items())},
        "limits": [
            "duration_ms 是服务端运行记录耗时，未包含浏览器渲染和完整网络往返。",
            "first_token_ms/reply_ms 从服务端请求开始计时；save_ms 是回复产出后的保存段耗时。",
            "缺失埋点不填 0；旧记录不能反推出首字或回复完成时间。",
            "尚在运行的 duration_ms 是临时值，不计入完成耗时分布。",
            "失败率仅覆盖已写入 JSONL 的运行；未记录的失败无法统计。",
        ],
    }


def summarize_turns(rows: Iterable[dict], player_id: int | None = None) -> dict:
    """turn_log 是成功走到记录步骤的轮次；没有落日志不代表没有失败。"""
    selected = [dict(row) for row in rows
                if player_id is None or row["player_id"] == player_id]
    models = Counter(str(row.get("model") or "unknown") for row in selected)
    tools: Counter = Counter()
    fact_turns = 0
    dates = []
    for row in selected:
        if row.get("tool_name"):
            tools.update(part for part in str(row["tool_name"]).split(",") if part)
        facts = row.get("facts")
        if isinstance(facts, str):
            try:
                facts = json.loads(facts)
            except (ValueError, TypeError):
                facts = None
        fact_turns += isinstance(facts, list) and bool(facts)
        if row.get("created_at"):
            dates.append(str(row["created_at"])[:10])
    return {
        "recorded_turns": len(selected),
        "distinct_players": len({r.get("player_id") for r in selected if r.get("player_id") is not None}),
        "date_range": {"from": min(dates), "to": max(dates)} if dates else None,
        "models": dict(models),
        "llm_call_total_ms": distribution(r.get("latency_ms") for r in selected),
        "tokens": distribution(r.get("tokens") for r in selected),
        "tool_turns": sum(bool(r.get("tool_name")) for r in selected),
        "tool_calls_by_name": dict(tools), "fact_extraction_turns": fact_turns,
        "estimated_cost_cny": None,
        "limits": [
            "latency_ms 是本轮被埋点的 LLM 调用累计耗时，不是端到端耗时或首字延迟。",
            "历史实现可能把供应商未返回 token 用量记为 0，因此 token 合计只是记录值。",
            "只记录成功走到 log_turn 的轮次；不能用其推算请求成功率或失败率。",
            "玩家记录可能来自手工测试或评测，不能当作真实用户、DAU 或留存。",
            "total_tokens 未区分输入/输出和缓存；无可核对价格时只报 token，不估算费用。",
        ],
    }


TURN_COLUMNS = "player_id, model, latency_ms, tokens, tool_name, facts, created_at"


def read_turns_readonly(db_path: str | Path) -> tuple[list[dict], dict]:
    """不导入会建表的 get_engine，不创建新库，也不读聊天原文。"""
    path = Path(db_path).resolve()
    if not path.is_file():
        return [], {"available": False, "reason": "database_missing"}
    try:
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            rows = [dict(row) for row in conn.execute(f"SELECT {TURN_COLUMNS} FROM turn_log")]
    except sqlite3.Error as exc:
        return [], {"available": False, "reason": type(exc).__name__}
    return rows, {"available": True, "rows": len(rows), "mode": "ro"}


def read_runs(path: str | Path) -> tuple[list[dict], dict]:
    path = Path(path)
    if not path.is_file():
        return [], {"available": False, "valid_records": 0, "invalid_lines": 0}
    records, invalid, blank = [], 0, 0
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if not line.strip():
                blank += 1
                continue
            try:
                record = json.loads(line)
            except ValueError:
                invalid += 1
                continue
            if not isinstance(record, dict):
                invalid += 1
                continue
            records.append(record)
    return records, {"available": True, "valid_records": len(records),
                     "invalid_lines": invalid, "blank_lines": blank}


def session_metrics(engine, player_id: int, records: Iterable[dict]) -> dict:
    """API 使用现成 engine，只 SELECT 指定玩家；不暴露其他会话的指标。"""
    from sqlalchemy import text

    with engine.connect() as connection:
        rows = connection.execute(text(
            f"SELECT {TURN_COLUMNS} FROM turn_log WHERE player_id = :player_id"
        ), {"player_id": player_id}).mappings().all()
    result = {"turns": summarize_turns(rows, player_id),
              "runs": summarize_runs(records, player_id)}
    result["runs"]["limits"].append(
        "会话运行统计仅覆盖服务保留的近期记录窗口，不能当作该会话完整历史。"
    )
    return result


def summarize_evaluation(report: dict, source: str) -> dict:
    """重新统计布尔判定，忽略历史金额估算，不公开对话和失败回复。"""
    bucket_results: dict[str, list[bool]] = defaultdict(list)
    passes, errors, latency, tokens = [], [], [], []
    for scene in report.get("scenes") or []:
        if not isinstance(scene, dict):
            continue
        scene_passes = [value for value in scene.get("passes", []) if isinstance(value, bool)]
        passes.extend(scene_passes)
        bucket_results[str(scene.get("bucket") or "unknown")].extend(scene_passes)
        errors.extend(value for value in scene.get("errors", []) if isinstance(value, bool))
        latency.extend(scene.get("latencies") or [])
        tokens.extend(scene.get("tokens") or [])
    return {
        "source": source, "date": report.get("date"), "model": report.get("model"),
        "scene_count": len(report.get("scenes") or []), "repeat": report.get("repeat"),
        "total_runs": len(passes), "passed": sum(passes),
        "pass_rate": round(sum(passes) / len(passes), 6) if passes else None,
        "error_flags": sum(errors), "error_flag_samples": len(errors),
        "buckets": {name: {"samples": len(values), "passed": sum(values),
                           "pass_rate": round(sum(values) / len(values), 6) if values else None}
                    for name, values in sorted(bucket_results.items())},
        "llm_call_total_ms": distribution(latency), "tokens": distribution(tokens),
        "ablation": report.get("ablation"), "note": report.get("note"),
        "estimated_cost_cny": None,
    }


def read_evaluations(reports_dir: str | Path) -> dict:
    """只读选定正式结果；排除 _bak、冒烟、失败预检和其他重复文件。"""
    root = Path(reports_dir)
    names = {
        "ablation": ["full", "naive", "no_reflect", "no_decay", "no_importance"],
        "sweep": ["deepseek-flash", "kimi-k2_7-code", "glm-5_2"],
    }
    result: dict[str, Any] = {"ablation": [], "sweep": [], "missing": [], "invalid": []}
    for group, stems in names.items():
        for stem in stems:
            relative = f"{group}/{stem}.json"
            path = root / relative
            if not path.is_file():
                result["missing"].append(relative)
                continue
            try:
                report = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(report, dict):
                    raise ValueError("not an object")
                result[group].append(summarize_evaluation(report, relative))
            except (ValueError, TypeError, AttributeError):
                result["invalid"].append(relative)
    return result
