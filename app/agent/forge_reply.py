"""工单报价台词以实际报价与拒绝原因生成。"""

from app.world.forge import DAY_NAMES

FORGE_QUOTE_REPLIES = {
    "forge_unknown_order": "你想搁下哪张单？说清楚，我再给你排。",
    "forge_already_scheduled": "这活儿已经排上了。你去工单里看看。",
    "forge_no_iron": "手头没够用的铁了。给猎户留的不能动，旧单先照原样。",
    "forge_no_slot": "这会儿腾不出你要的时段。你要是能晚点拿，再跟我说。",
    "forge_invalid_quote": "你把要做什么、什么时候用，再说一遍。",
}


def forge_quote_reply(result: dict) -> str | None:
    code = result.get("code")
    if code == "forge_over_budget":
        return f"这活儿一口价，{result['price']}个铜币。超了你的预算，先不排。"
    if code == "forge_quoted":
        day = DAY_NAMES[result["delivery_day"]]
        return f"{result['name']}，{result['price']}个铜币，{day}能交。看过工单再确认。"
    return FORGE_QUOTE_REPLIES.get(code)
