"""D1 阶段 3：LangGraph hello-world —— 两个节点 + SqliteSaver checkpoint。

要学的 5 个概念全在这个文件里：
  ① State        状态：一个 TypedDict，整个图共享的数据
  ② Node         节点：一个普通 Python 函数，读 state、返回要更新的字段
  ③ Edge         边：决定节点执行顺序
  ④ Reducer      归并器：add_messages —— 新旧消息自动拼接而不是覆盖
  ⑤ Checkpointer SqliteSaver：把每步状态存进 SQLite；
                 同一个 thread_id 再调用时，旧 state 会被读回来（这就是"记得"）

运行（项目根目录下）：
  .venv\\Scripts\\python.exe scripts\\hello_graph.py
"""

import os
import sqlite3
from typing import Annotated, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages


# ① State：整个图共享的数据。
# Annotated[list, add_messages] 的意思是：
#   每个节点返回 messages 时，LangGraph 会把新消息"追加"到旧消息后面（add_messages 干这事），
#   而不是用新列表把旧列表整个覆盖掉。这是对话场景的标准写法。
class ChatState(TypedDict):
    messages: Annotated[list, add_messages]


# ② Node：普通函数，入参是 state，返回值是 dict —— 要更新 state 里的哪些字段。
def hear(state: ChatState) -> dict:
    """节点1：'听到'玩家说话。这里走个过场，什么都不改。"""
    return {}


def reply(state: ChatState) -> dict:
    """节点2：回复。用消息总数证明它'记得'之前说过什么。"""
    count = len(state["messages"])  # 连上之前几轮的消息一起数
    return {"messages": [("assistant", f"这是我们说的第 {count} 句话")]}


# ③ 建图 + 连边：START -> hear -> reply -> END
builder = StateGraph(ChatState)
builder.add_node("hear", hear)
builder.add_node("reply", reply)
builder.add_edge(START, "hear")
builder.add_edge("hear", "reply")
builder.add_edge("reply", END)

# ⑤ Checkpointer：把每步的 state 存进 data/checkpoints.db。
#    同一个 thread_id 再调 invoke 时，LangGraph 会从库里把旧 state 读回来接着算。
os.makedirs("data", exist_ok=True)
conn = sqlite3.connect("data/checkpoints.db", check_same_thread=False)
checkpointer = SqliteSaver(conn)
graph = builder.compile(checkpointer=checkpointer)

# thread_id = 会话编号。一个玩家一个 thread_id，就实现了"会话内短期记忆"。
config = {"configurable": {"thread_id": "demo-user-1"}}


def main() -> None:
    # 第一轮
    r1 = graph.invoke({"messages": [("user", "你好")]}, config=config)
    print("第一轮回复：", r1["messages"][-1].content)

    # 第二轮：同一个 thread_id —— 它应该记得第一轮（消息数会累积）
    r2 = graph.invoke({"messages": [("user", "你还记得我吗")]}, config=config)
    print("第二轮回复：", r2["messages"][-1].content)

    # 换一个 thread_id = 新会话，从头开始数
    r3 = graph.invoke(
        {"messages": [("user", "我是另一个人")]},
        config={"configurable": {"thread_id": "demo-user-2"}},
    )
    print("新会话回复：", r3["messages"][-1].content)


if __name__ == "__main__":
    main()
