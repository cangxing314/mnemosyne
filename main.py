"""CLI 聊天入口：和老陈对话。

运行：.venv\\Scripts\\python.exe main.py
退出：输入 quit / exit / q / 退出 任意一个。

流程：玩家起名（回车默认"旅行者"）→ 建图 → 循环对话。
每轮 app.invoke 走一遍完整图：perceive（现查记忆/lore/快照）→ decide → act（可选）→ respond。
NPC 的记忆不靠循环变量，靠数据库——换个名字进来就是全新玩家（多用户隔离）。
"""

from app.agent.graph import build_graph
from app.world.state import get_or_create_player


def main() -> None:
    # 开场不强制要名字——名字该在对话里自然出现（"我叫lxy"），
    # D6 的 reflect 会把它写进长期记忆。DB 里的 name 只是技术标识，
    # 固定"旅行者"保证每次启动都是同一个玩家记录（跨会话连续性）。
    player_id = get_or_create_player("旅行者")

    app = build_graph()
    print("\n你来到铁溪镇，铁匠铺门口站着个中年男人。"
          "\n（铺子炉边挂着一副小号皮护手，墙上刻着几个歪扭的字。）")

    history: list[str] = []   # 最近对话（治"失忆"：每轮带上，最多留最近 8 条）
    turn_count = 0            # 对话轮次（一问一答算一轮，日志和记忆的 source_turn 用它）

    while True:
        user_message = input("你：").strip()
        if user_message.lower() in {"quit", "exit", "q", "退出"}:
            print("（你转身离开了铁匠铺）")
            break
        if not user_message:
            continue
        result = app.invoke({
            "player_id": player_id,
            "user_message": user_message,
            "turn": 0,                 # 本轮工具调用次数（每轮归零，防死循环用）
            "ablation": {},
            "round_no": turn_count,    # 玩家第几轮对话（记忆 source_turn / 日志轮次用）
            "used_tools": [],
            "history": "\n".join(history[-8:]),
        })
        npc_reply = result.get("npc_reply", "（老陈没说话）")
        print(f"\n老陈：{npc_reply}\n")
        history.append(f"玩家：{user_message}")
        history.append(f"老陈：{npc_reply}")
        turn_count += 1


if __name__ == "__main__":
    main()
