"""基线报告生成器（D9）—— 把跑批器的 JSON 结果渲染成人读的 Markdown。

为什么单独一个脚本：报告要能**复现**。手写一份 Markdown 会随代码变化而失真，
而 D10 要做"改进前后对比"，必须能从两份 JSON 机械地生成两份可比的报告。

跑法（项目根目录）：
  .venv\\Scripts\\python.exe scripts/make_report.py                      ← 取 data/reports 里最新的 JSON
  .venv\\Scripts\\python.exe scripts/make_report.py data/reports/baseline_2026-09-11.json -o docs/D9-基线报告.md

产物默认写到跟 JSON 同名的 .md（放在 docs/ 下便于进版本库——data/reports/ 是 gitignore 的）。
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def latest_json() -> Path:
    """找 data/reports 里最新的 baseline_*.json。"""
    files = sorted(Path("data/reports").glob("baseline_*.json"))
    if not files:
        raise SystemExit("data/reports 下没有 baseline_*.json——先跑 scripts/eval_runner.py")
    return files[-1]


def rate_cell(rec: dict) -> str:
    """通过率格：全过写 100%，部分写 n/N + 标记。"""
    n, k = len(rec["passes"]), sum(rec["passes"])
    if k == n:
        return f"✅ {k}/{n}"
    if k == 0:
        return f"❌ 0/{n}"
    return f"⚠️ {k}/{n}（flaky）"


def render(payload: dict) -> str:
    """payload 是 eval_runner.save_json 写出的那个 dict。"""
    stats = payload["usage"]
    overall = payload["overall_rate"]
    lines = []
    add = lines.append

    add(f"# {payload.get('label') or '评测'}报告（{payload['date']}）")
    add("")
    add("> 本文件由 `scripts/make_report.py` 从跑批 JSON 自动生成，**不要手改**——")
    add("> 改了下次跑批会被覆盖，要改就改生成逻辑或场景定义。")
    add("")
    judge = payload.get("judge")
    add("## 一、元信息")
    add("")
    if payload.get("model"):
        note = f"（{payload['model_note']}）" if payload.get("model_note") else ""
        add(f"- 被评模型：`{payload['model']}`{note}")
    add(f"- 每场景重复次数：**{payload['repeat']}**（方案 7.7 ①：单次结果不可作数）")
    add(f"- 跑批用例：**{len(payload['scenes'])} 场景 / {payload['total_runs']} runs**")
    if judge:
        add(f"- 裁判模型：{judge['vendor']} `{judge['model']}`（temperature={judge['temperature']}）"
            "——与被评模型不同厂商，避免「自己评自己」的偏好偏差")
    add("")

    add("## 二、总览")
    add("")
    add(f"**总体通过率：{payload['total_pass']}/{payload['total_runs']} = {overall:.1%}**")
    add("")
    add("| 桶 | 含义 | 场景数 | 通过率 mean±std |")
    add("|---|---|---|---|")
    for key, b in payload["buckets"].items():
        add(f"| {key} | {b['name']} | {b['scenes']} | {b['mean']:.0%} ± {b['std']:.0%} |")
    add("")
    add("> std 是**桶内各场景通过率之间的标准差**，不是重复跑的标准差——它衡量的是"
        "「这一桶里场景难度是否齐整」，越大说明同一桶里有的场景全过、有的全挂，"
        "此时只看桶均值会掩盖问题，必须往下看分场景表。")
    add("")

    add("## 三、分场景明细")
    add("")
    add("| 场景 | 名称 | 类型 | 通过率 | P50 延迟 | token | 考什么（判据首行） |")
    add("|---|---|---|---|---|---|---|")
    for rec in payload["scenes"]:
        kind = "Judge" if rec["kind"] == "judge" else "客观锚"
        review = " 📌待拍板" if rec.get("needs_review") else ""
        lat = rec.get("latencies", [])
        p50 = f"{sorted(lat)[len(lat) // 2]:.0f}ms" if lat else "—"
        tok = str(sum(rec.get("tokens", []))) if rec.get("tokens") else "—"
        add(f"| {rec['id']} | {rec['name']}{review} | {kind} | {rate_cell(rec)} | {p50} | {tok} | {rec.get('expect', '')} |")
    add("")

    failed = [r for r in payload["scenes"] if sum(r["passes"]) < len(r["passes"])]
    add("### 未满分场景的失败详情")
    add("")
    if not failed:
        add("（无——全部场景都满分）")
    else:
        for rec in failed:
            add(f"**{rec['id']} {rec['name']}**（{rate_cell(rec)}）")
            add("")
            for i, (ok, detail, err) in enumerate(zip(rec["passes"], rec["details"], rec["errors"])):
                mark = "PASS" if ok else ("ERR" if err else "FAIL")
                add(f"- 第 {i + 1} 次 [{mark}]：{detail}")
            reps = rec.get("fail_replies", [])
            if reps:
                # 原文必须进报告：只写"命中现代词=['效率']"根本判不出是模型错还是断言错
                # （9/11 实战：E1 的失败原文是「"效率"我听懂了，你夸我打铁快」——断言误判）
                add("")
                add("失败那几轮老陈的原话：")
                add("")
                for j, r in enumerate(reps, 1):
                    add(f"> 【{j}】{r.strip()}")
                    add("")
            add("")

    add("## 四、延迟与成本")
    add("")
    add("| 指标 | 值 |")
    add("|---|---|")
    add(f"| 延迟 P50 | {stats['latency_p50']:.0f} ms |")
    add(f"| 延迟 P95 | {stats['latency_p95']:.0f} ms |")
    add(f"| 延迟均值 | {stats['latency_mean']:.0f} ms |")
    add(f"| 样本数（轮） | {stats['latency_samples']} |")
    add(f"| token 总量 | {stats['tokens_total']} |")
    add(f"| 每轮 token 均值 | {stats['tokens_per_turn_mean']:.0f} |")
    add(f"| 成本**上限** | ¥{stats['cost_upper_cny']:.4f} |")
    add("")
    add("> 「每轮」= 一条玩家消息触发的全部 LLM 调用之和（decide(+act 回环)+respond+reflect），"
        "即玩家发出消息到收到回复的等待时长。")
    add("> 成本是**上限**：`turn_log` 只记了 total_tokens，没拆输入/输出、也不知道缓存命中，"
        "所以按「全部 token 都按输出价、且按高峰价」估——真实账单只会更低。")
    add("")

    add("## 五、读这份报告必须知道的事")
    add("")
    add("1. **单次结果不可作数**：本项目已有实证——A2 场景同代码同断言，9/10 FAIL、9/11 三连 PASS。")
    add("   所以一切结论看 `repeat` 次的比例，不看去掉重复的「跑一次」。")
    add("2. **客观锚 vs Judge 的可信度不同**：客观锚查库/正则，确定性；Judge 有随机性，")
    add("   需 D11 用 Cohen's kappa 交叉校准后才好当硬指标（方案 7.2）。")
    add("3. **基线里的失败不等于「模型差」**：已知代码缺陷会成片拉低某些桶，")
    add("   详见 `docs/AI自省与项目注意事项.md` 坑 52（工具参数 schema 被换成空对象 → 写工具全线失败）")
    add("   与坑 55（ReAct 回环没接上 → 同一轮可能重复调工具）。D10 修完要重跑同一批对比。")
    add("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="把跑批 JSON 渲染成 Markdown 报告")
    parser.add_argument("json_path", nargs="?", default=None,
                        help="baseline_*.json 路径；不填则取 data/reports 里最新的")
    parser.add_argument("-o", "--out", default=None,
                        help="输出的 .md 路径；默认与 JSON 同名（改后缀）")
    parser.add_argument("--label", default=None,
                        help="覆盖报告标题里的批次名（JSON 里 label 为空时用它补，"
                             "如 --label D9基线）")
    parser.add_argument("--model", default=None,
                        help="覆盖被评模型名（旧版跑批 JSON 缺 model 字段时用它补，"
                             "值应从沙盒 turn_log 取证，别凭印象填）")
    args = parser.parse_args()

    src = Path(args.json_path) if args.json_path else latest_json()
    payload = json.loads(src.read_text(encoding="utf-8"))
    if args.label:
        payload["label"] = args.label
    if args.model:
        payload["model"] = args.model
    md = render(payload)

    out = Path(args.out) if args.out else src.with_suffix(".md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    print(f"源：{src}")
    print(f"已生成：{out}（{len(md)} 字符）")


if __name__ == "__main__":
    main()
