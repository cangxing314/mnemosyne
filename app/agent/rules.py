"""规则引擎（D6-2 —— 你亲手写版）。

任务：填 2 个 TODO。做完红线 2 完整闭环：
    玩家的行为 → 规则表判定 → 信任值自动变化 → 老陈的态度肉眼可见地变。

为什么用"写死的规则表"而不是让 LLM 自由调工具：
    可预测 + 可评测——评测时断言"玩家说X，trust 必须变Y"，规则表是确定性的；
    LLM 自由发挥会随机。这是方案 5.2 的"规则引擎锚"。
"""

# 规则表：[(触发短语列表, trust 变化量, 原因文案), ...]
# 注意短语选窄不选宽："黑斗篷的人"而非"黑斗篷"——问"卖不卖黑斗篷"不算线索，
# 说"见过黑斗篷的人"才算。MVP 接受残余误报，D8 评测测误报率后 v2 升级。
TRUST_RULES = [
    (["见过阿福", "阿福的消息", "你徒弟", "披黑斗篷", "黑斗篷的人",
      "斗篷的人", "邻镇见过", "去了王都", "往王都"], +2, "玩家提供了阿福的线索"),
    (["帮工", "帮忙", "拉风箱", "送信", "干活", "打下手"], +1, "玩家主动提出帮工"),
    (["便宜", "少点", "砍价", "优惠", "赊账"], -1, "玩家砍价"),
    (["卷款", "偷钱", "跑了", "跑路"], -3, "玩家说阿福坏话"),
]


def judge_relationship_change(user_text: str):
    """看玩家的话命中哪条规则。返回 (delta, reason)；没命中返回 (0, None)。

    按规则表顺序从上往下检查，第一条命中的就返回——规则顺序就是优先级
    （线索最重要排最前）。MVP 只取第一条命中，多规则叠加不做（v2 可升级累计制）。
    """
    for patterns, delta, reason in TRUST_RULES:
        if any(p in user_text for p in patterns):
            return delta, reason
    return 0, None
def judge_relationship_change(user_text: str):
    for patterns, delta, reason in TRUST_RULES:
        if any(p in user_text for p in patterns):
            return delta, reason
    return 0, None
