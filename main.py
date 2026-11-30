"""CLI 入口：.venv\\Scripts\\python.exe main.py，quit / exit / q / 退出 任一退出。

记忆不在循环变量里、在数据库里，所以同一个人跨会话是连续的。
"""

from uuid import uuid4

from app.agent.graph import build_graph, new_turn_state
from app.world.sessions import get_turn_context, save_reply
from app.world.state import get_or_create_player
from scripts.bootstrap import bootstrap


def main() -> None:
    bootstrap()
    player_id = get_or_create_player("旅行者")
    app = build_graph(use_checkpoint=False)
    print("\n你来到铁溪镇，铁匠铺门口站着个中年男人。"
          "\n（铺子炉边挂着一副小号皮护手，墙上刻着几个歪扭的字。）")

    conversation = uuid4().hex
    while True:
        user_message = input("你：").strip()
        if user_message.lower() in {"quit", "exit", "q", "退出"}:
            print("（你转身离开了铁匠铺）")
            break
        if not user_message:
            continue
        round_no, history = get_turn_context(player_id, conversation)
        result = app.invoke(new_turn_state(player_id, user_message, round_no, history, conversation_key=conversation))
        npc_reply = result.get("npc_reply", "（老陈没说话）")
        save_reply(player_id, round_no, uuid4().hex, user_message, npc_reply, key=conversation)
        print(f"\n老陈：{npc_reply}\n")


if __name__ == "__main__":
    main()
