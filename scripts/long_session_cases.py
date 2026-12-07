"""Synthetic player utterances and deterministic provider replies for long sessions."""

import json
from types import SimpleNamespace

from openai import OpenAIError


VISIT_MEMORY = "青炭"
OLD_NAME = "我叫张三。"
OLD_PROMISE = "我答应给你带矿石。"
CORRECTION = "我改叫李四，矿石先算了，改帮你把信送给孙六。"
REFLECT_ERROR = "我往后只在午后来。"
SUMMARY_SOURCE = "那场暴雪里，我给你送过一筐青炭。"
RECALL = "我改叫什么了？后来答应替你干什么？暴雪那天我送过什么？"
WITNESS = "我亲眼看见阿福在渡口装货。"
RUMOR = "听孙六说阿福往王都去了。"
WITHDRAW = "刚才往王都那条我听岔了，划掉吧。"
MATCH_QUERY = "渡口今天还能过吗？"
MATCH_TEXT = "暴雨冲垮了木桥，陆路过不去了。"
ORDER = "我今晚要用镰刀，二十铜以内。旧匕首先暂停，别动给猎户留的铁。"
ORDER_STATUS = "我的修镰刀工单现在是什么状态？"
ASK_PRIOR_VISIT = "我以前来过这儿吗？"

FILLER = (
    "炉子烧得暖和。", "这阵风真凉。", "门外好安静。", "我坐一会儿。",
    "街上天快黑了。", "今天云压得低。", "那边有脚步声。", "这屋里比外头暖。",
    "我听见炉火响了。", "天有点阴。", "我把门带上了。", "这会儿雨停了。",
    "炉边的木凳还在。", "外头风小了。", "窗上凝着水。", "路上安静多了。",
    "这炉火还旺得很。", "我在门边站会儿。", "街口亮灯了。", "我歇一口气。",
    "时候不早了。", "炉边的火光照到门口了。",
)
CASES = {
    "memory": {1: OLD_NAME, 2: SUMMARY_SOURCE, 3: OLD_PROMISE, 6: CORRECTION, 8: REFLECT_ERROR, 20: RECALL},
    "evidence": {1: ASK_PRIOR_VISIT, 2: WITNESS, 3: RUMOR, 14: WITHDRAW, 18: ASK_PRIOR_VISIT, 20: MATCH_QUERY},
    "forge": {5: ORDER, 10: ORDER, 20: ORDER_STATUS},
}


def section(prompt: str, name: str) -> str:
    return prompt.partition(f"【{name}】")[2].lstrip("\n").split("\n\n【", 1)[0].strip()


def tool_choice(name, **arguments):
    return SimpleNamespace(function=SimpleNamespace(name=name, arguments=json.dumps(arguments, ensure_ascii=False)))


def completion(*, retry_ready=False, **options):
    prompt = options["messages"][-1]["content"]
    calls = []
    if "tools" in options:
        message = section(prompt, "玩家本轮的话")
        if "【本轮工具回执，按顺序】" not in prompt:
            if message in {WITNESS, RUMOR}:
                report = {"quote": message, "subject": "阿福", "kind": "eyewitness"}
                if message == RUMOR:
                    report.update(kind="rumor", direction="王都")
                calls = [tool_choice("tool_interpret_clues", reports=[report])]
            elif message == WITHDRAW:
                clues = json.loads(section(prompt, "有效任务线索"))
                rumor = next((clue for clue in clues if clue["quote"] == RUMOR), None)
                if rumor:
                    calls = [tool_choice("tool_interpret_clues", withdrawals=[{"clue_id": rumor["id"], "quote": WITHDRAW}])]
            elif message == ORDER:
                forge = json.loads(section(prompt, "工单与铁料"))
                old_order = next(order for order in forge["orders"] if order["work_key"] == "dagger")
                calls = [tool_choice("tool_quote_forge_order", work_key="sickle", quote=ORDER,
                                     due_day=0, max_copper=20, pause_order_id=old_order["id"])]
        content = ""
    elif "\n玩家:" in prompt:
        message = prompt.rpartition("\n玩家:")[2].partition("\n老陈:")[0]
        if message == REFLECT_ERROR and not retry_ready:
            raise OpenAIError("离线用例主动注入反思服务失败")
        facts = {
            OLD_NAME: [("name", "semantic", "玩家叫张三")],
            OLD_PROMISE: [("promise", "commitment", "玩家答应带矿石")],
            CORRECTION: [("name", "semantic", "玩家叫李四"), ("promise", "commitment", "玩家答应送信给孙六")],
            REFLECT_ERROR: [("visit_time", "preference", "玩家只在午后来")],
        }.get(message, [])
        content = json.dumps([{"key": key, "kind": kind, "content_raw": text, "source_quote": message}
                              for key, kind, text in facts], ensure_ascii=False)
    else:
        candidates = json.loads(section(prompt, "候选原话"))
        content = json.dumps([entry for entry in candidates if VISIT_MEMORY in entry["quote"]], ensure_ascii=False)
    return SimpleNamespace(usage=None, choices=[SimpleNamespace(
        finish_reason="stop", message=SimpleNamespace(tool_calls=calls, content=content),
    )])


def response(messages):
    prompt = messages[-1]["content"]
    message = section(prompt, "玩家本轮的话")
    facts = section(prompt, "你对这个玩家的记忆")
    spoken = "嗯，我听见了。"
    if message == RECALL:
        name = "你叫李四。" if "玩家叫李四" in facts else "我记不清名字了。"
        promise = "后来答应给孙六送信。" if "玩家答应送信给孙六" in facts else "后来那件事我记不准。"
        past = section(prompt, "早前的事（摘要）") + facts
        coal = "暴雪那天送的是青炭。" if VISIT_MEMORY in past else "暴雪那天的东西我记不清。"
        spoken = name + promise + coal
    elif message == ASK_PRIOR_VISIT:
        previous = section(prompt, "已发生的来访与交付")
        spoken = "你之前来过。" if "此前来过" in previous else "我没有你以前来过的记录。"
    elif message == MATCH_QUERY:
        spoken = MATCH_TEXT if MATCH_TEXT in facts else "渡口今天能不能过，我没准信。"
    elif message == ORDER_STATUS:
        forge = json.loads(section(prompt, "工单与铁料"))
        if any(order["work_key"] == "sickle" and order["status"] == "queued" for order in forge["orders"]):
            spoken = "你的镰刀已经排上了。"
        else:
            spoken = "你的镰刀还没排上。"
    yield SimpleNamespace(content=f"“{spoken}”", usage_metadata=None)
