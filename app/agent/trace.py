"""运行痕迹：每轮对话的完整记录（评测的"眼睛"）。

reflect 每轮调 log_turn 把"这轮发生了什么"写进 turn_log 表：
玩家说了啥、NPC 回了啥、调了哪个工具、抽了什么记忆、信任怎么变。
D8 评测跑批时靠回放看过程，而不是只看最终状态。

设计：trace 是"观测层"——只记录不改变任何业务逻辑（观测与业务分离）。
"""

from sqlalchemy.orm import Session

from app.world.models import TurnLog, get_engine


def log_turn(player_id: int, turn: int, user_message: str, npc_reply: str,
             tool_name: str | None = None, facts: list = [],
             trust_delta: int = 0, reason: str | None = None,
             model: str | None = None, latency_ms: int | None = None,
             tokens: int | None = None) -> None:
    """把一轮对话的关键信息写进 turn_log 表（纯追加，不查不改——流水账）。

    facts 直接传 list（表里是 JSON 列，SQLAlchemy 自动序列化）。
    各参数带默认值：没调工具/信任没变时可以不传，调用简单。
    model/latency_ms/tokens 供 D9 报告与 D11 sweep 取数（D8 runner 会传）。
    """
    with Session(get_engine()) as session:
        session.add(TurnLog(player_id=player_id, turn=turn,
                            user_message=user_message, npc_reply=npc_reply,
                            tool_name=tool_name, facts=facts,
                            trust_delta=trust_delta, reason=reason,
                            model=model, latency_ms=latency_ms, tokens=tokens))
        session.commit()
