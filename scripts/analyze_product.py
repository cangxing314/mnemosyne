"""离线生成聚合分析，不请求模型，不改业务数据库。

python scripts/analyze_product.py --output outputs/product-analysis.md
自定义来源：--db data/world.db --runs data/runs.jsonl --reports data/reports
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.analytics import (read_evaluations, read_runs, read_turns_readonly,
                           summarize_runs, summarize_turns)


def _value(value, suffix="") -> str:
    return "未记录" if value is None else f"{value:,.2f}{suffix}"


def _rate(value) -> str:
    return "未记录" if value is None else f"{value * 100:.1f}%"


def render_markdown(summary: dict) -> str:
    turns, runs = summary["turns"], summary["runs"]
    lines = [
        "# NPC 项目历史数据分析", "",
        f"生成时间：{summary['generated_at']}（本地时间）。仅离线读取现有数据，未重新调用模型。", "",
        "## 数据范围与边界", "",
        f"- 业务库：{'已读取' if summary['sources']['database']['available'] else '不可用'}；"
        f"已记录轮次 {turns['recorded_turns']}，涉及 {turns['distinct_players']} 个玩家记录。",
        f"- 运行日志：{'已读取' if summary['sources']['runs']['available'] else '文件不存在，不能推算历史运行成功率'}；"
        f"有效记录 {runs['record_count']}，跳过坏行 {summary['sources']['runs']['invalid_lines']}。",
        "- 评测只选正式 ablation / sweep 结果，不累计备份、冒烟和无效预检；两组数据也不当独立样本相加。",
        "- 这些是旧版本保留下来的测试与评测数据。没有获客来源、用户分群或试用记录，不能当作上线真实用户数据。",
        "- 未读对话原文，输出不含玩家 ID、会话 ID、密钥或异常原文。", "",
        "## 已落库轮次", "",
    ]
    if turns["date_range"]:
        lines.append(f"记录日期：{turns['date_range']['from']} 至 {turns['date_range']['to']}。")
    lines += [
        "", "| 指标 | 样本数 | 结果 |", "|---|---:|---:|",
        f"| 累计 LLM 调用耗时 P50 | {turns['llm_call_total_ms']['n']} | {_value(turns['llm_call_total_ms']['p50'], ' ms')} |",
        f"| 累计 LLM 调用耗时 P95 | {turns['llm_call_total_ms']['n']} | {_value(turns['llm_call_total_ms']['p95'], ' ms')} |",
        f"| 已记录 token 合计 | {turns['tokens']['n']} | {_value(turns['tokens']['total'])} |",
        f"| 记录中包含工具的轮次 | {turns['recorded_turns']} | {turns['tool_turns']} |",
        f"| 记录中抽取到事实的轮次 | {turns['recorded_turns']} | {turns['fact_extraction_turns']} |", "",
        "分位数定义：排序后对 `(n-1)×q` 位置线性插值。所有缺失指标都保留为空；0 只表示真实记录的 0。", "",
    ]
    for note in turns["limits"]:
        lines.append(f"- {note}")
    lines += ["", "## 运行指标", "", "| 指标 | 有效样本 | 缺失样本 | P50 | P95 |",
              "|---|---:|---:|---:|---:|"]
    for field, metric in runs["metrics"].items():
        lines.append(f"| {field} | {metric['n']} | {metric['missing']} | {_value(metric['p50'])} | {_value(metric['p95'])} |")
    lines += ["", f"状态计数：`{json.dumps(runs['status_counts'], ensure_ascii=False)}`。",
              f"已记录运行的失败率：{_rate(runs['failure_rate'])}；分母为{runs['failure_rate_denominator']}。", ""]
    lines.extend(f"- {note}" for note in runs["limits"])
    for group, title in (("ablation", "消融评测"), ("sweep", "跨模型评测")):
        lines += ["", f"## {title}：历史离线结果", "",
                  "| 结果文件 | 场景 × 重复 | 通过 / 判定样本 | 通过率 | LLM 耗时 P50 / P95（ms） | 已记录 token |",
                  "|---|---:|---:|---:|---:|---:|"]
        for report in summary["evaluations"][group]:
            latency = report["llm_call_total_ms"]
            lines.append(f"| {report['source']} | {report['scene_count']} × {report['repeat']} | "
                         f"{report['passed']} / {report['total_runs']} | {_rate(report['pass_rate'])} | "
                         f"{_value(latency['p50'])} / {_value(latency['p95'])} | {_value(report['tokens']['total'])} |")
        lines.append("")
        for report in summary["evaluations"][group]:
            if report["note"]:
                lines.append(f"- `{report['source']}` 原始备注：{report['note']}")
    ablations = {r["source"].split("/")[-1]: r for r in summary["evaluations"]["ablation"]}
    full, no_reflect = ablations.get("full.json"), ablations.get("no_reflect.json")
    lines += ["", "## 可以作出的判断", ""]
    if full and no_reflect:
        base = full["buckets"].get("A", {}).get("pass_rate")
        disabled = no_reflect["buckets"].get("A", {}).get("pass_rate")
        if base is not None and disabled is not None:
            lines.append(f"- 当前保存的记忆桶结果：完整版本 {_rate(base)}，关闭反思 {_rate(disabled)}，"
                         f"相差 {(base - disabled) * 100:.1f} 个百分点。这支持保留反思路径，但不等于新用户的收益或因果证明。")
    lines += [
        "- 历史评测备注含补跑、替换或判据修订；它们不是一次冻结版本、冻结判据的独立留出实验。新版本发布前应冻结测试集并重新验证。",
        "- 跨模型结果每个模型只有 81 次场景判定，不能据此断言某模型普遍优于其他模型。场景调用轮数也不同，耗时与 token 样本数不等于判定样本数。",
        "- 历史耗时可以帮助发现模型调用开销，不能证明前端等待已经缩短。新埋点需要分别收集首字、回复结束和保存结束，并复测。",
        "- 先按当前需求比较质量、耗时和接入成本；没有输入/输出 token 与价格依据时，不选取最便宜模型、不补造金额。", "",
        "## 下一次试用应补的证据", "",
        "1. 用清晰任务观察参与者能否完成、在哪里受阻，记录版本和测试条件。",
        "2. 区分工具执行、状态核对和台词宣称；正确性以状态验收为准。",
        "3. 每个耗时指标同时展示样本数与缺失数；样本较少时先看原始分布，不将 P95 当稳定 SLA。",
        "4. 保留失败记录并做问题归因，再使用相同任务复测。", "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="data/world.db")
    parser.add_argument("--runs", default="data/runs.jsonl")
    parser.add_argument("--reports", default="data/reports")
    parser.add_argument("--output", default="outputs/product-analysis.md", help="输出 Markdown，同时写入同名 JSON")
    parser.add_argument("--json-output", help="可选，指定聚合 JSON 的输出文件名")
    args = parser.parse_args()
    rows, database = read_turns_readonly(args.db)
    records, runs_source = read_runs(args.runs)
    summary = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "sources": {"database": database, "runs": runs_source},
        "turns": summarize_turns(rows), "runs": summarize_runs(records),
        "evaluations": read_evaluations(args.reports),
    }
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_markdown(summary), encoding="utf-8")
    json_output = Path(args.json_output) if args.json_output else output.with_suffix(".json")
    json_output.parent.mkdir(parents=True, exist_ok=True)
    json_output.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"聚合分析已写入 {output} 与 {json_output}")


if __name__ == "__main__":
    main()
