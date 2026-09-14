from fastapi import FastAPI
from pydantic import BaseModel
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from app.agent.graph import build_graph
from collections import defaultdict
from uuid import uuid4

from app.world.state import create_player
from app.world.models import TurnLog, get_engine
from sqlalchemy.orm import Session
from fastapi.responses import StreamingResponse

# 钥匙 → {"history": [...], "player_id": N}，
# 新客人配全新玩家号——记忆/态度/日志全隔离，换人真换人）
sessions: dict[str, dict] = {}


def _new_visitor_name() -> str:
    """给每个浏览器会话起一个不重名的访客名。

    不能再用"访客{第几个会话}"：那个编号来自进程内存 sessions，服务一重启
    就归零，下一个会话又变"访客1"，正好撞上数据库里的旧同名玩家，于是
    /history 把别人的旧对话全拉了出来（9/14 截图时踩到）。改随机后缀，
    名字全局唯一，重启也不会撞。
    """
    return f"访客-{uuid4().hex[:8]}"


app = FastAPI(title="老陈铁匠铺")
# 挂静态目录：立绘等图片放 static/img/，前端 /img/xxx.png 就能访问到
app.mount("/img", StaticFiles(directory="static/img"), name="img")
graph = build_graph()               # POST /chat 用（带 checkpoint 存档）
graph_stream = build_graph(use_checkpoint=False)   # SSE 流式用（SqliteSaver 不支持异步）

class ChatRequest(BaseModel):
    message: str
    session_id: str = "default"  # 前端带钥匙来，默认用 "default"

@app.post("/chat")
def chat(req: ChatRequest):
    s = sessions.get(req.session_id)
    if s is None:
        s = sessions[req.session_id] = {
            "history": [],
            "player_id": create_player(_new_visitor_name()),   # 每个会话一个全新玩家
        }
    result = graph.invoke({
        "player_id": s["player_id"],
        "user_message": req.message,
        "turn": 0,
        "round_no": len(s["history"]) // 2,             # history 一问一答两条，除以 2 = 已完成轮数
        "ablation": {},
        "used_tools": [],                                     # 同 turn：checkpoint 会存着上轮的，每轮开工清空
        "history": "\n".join(s["history"][-8:]),               # 和 CLI 同款：最近 8 条
    }, config={"configurable": {"thread_id": req.session_id}})
    reply = result.get("npc_reply", "")
    s["history"].append(f"玩家：{req.message}")                 # 这轮聊完，记进历史
    s["history"].append(f"老陈：{reply}")
    return {"reply": reply}

@app.get("/history")
def history(session_id: str = "default"):
    s=sessions.get(session_id)
    if s is None:
        return []
    with Session(get_engine()) as session:
        # 按 id 排，不按 turn 排：turn 是"会话内部第几轮"，每个会话都从 0 开始，
        # 一个玩家有多段会话时同号会重复，按它排会互相穿插。id 是入库顺序 = 时间序。
        logs=session.query(TurnLog).filter(
            TurnLog.player_id == s["player_id"]
        ).order_by(TurnLog.id).all()
        result = []
        for log in logs:
            result.append({"who": "user", "text": log.user_message})
            result.append({"who": "npc", "text": log.npc_reply})
        return result


# TODO（D7-2b-2b）: SSE 流式接口 —— 老陈的回复逐字推到浏览器
#   from fastapi.responses import StreamingResponse
#
#   @app.post("/chat/stream")
#   async def chat_stream(req: ChatRequest):
#       """和 /chat 同逻辑，但回复走 SSE：生成一个字推一个字。"""
#       步骤：
#        a. 注册会话（和 chat 函数开头一样：sessions.get → None 就建档）
#        b. async def gen():
#              parts = []
#              # 异步跑图，stream_mode="custom"：只收 respond 节点 writer 广播的 token
#              async for event in graph_stream.astream(
#                  {"player_id": s["player_id"], "user_message": req.message,
#                   "turn": 0, "history": "\n".join(s["history"][-8:])},
#                  stream_mode="custom",
#              ):
#                  # event 是我们广播的 {"token": "..."} 字典
#                  t = event.get("token", "") if isinstance(event, dict) else ""
#                  if t:
#                      parts.append(t)
#                      yield f"data: {t}\n\n"     # SSE 格式：每块 "data: xxx" + 空行
#              reply = "".join(parts)
#              s["history"].append(f"玩家：{req.message}")
#              s["history"].append(f"老陈：{reply}")
#              yield "data: [DONE]\n\n"          # 结束信号
#        c. return StreamingResponse(gen(), media_type="text/event-stream")
#   要点：
#     · StreamingResponse + 生成器：FastAPI 的流式响应标准配方
#     · SSE 格式：每块数据前加 "data: "、后跟两个换行；结束发 [DONE]
#     · graph_stream 不带 checkpointer：SqliteSaver 不支持异步（坑 40），
#       但 reflect 照常写 turn_log/memories——历史恢复不依赖 checkpoint
#     · 前端接法（下一步改 index.html）：fetch 流式读 data: 行，逐块渲染
@app.post("/chat/stream")
async def chat_stream(req: ChatRequest):
    s = sessions.get(req.session_id)
    if s is None:
        s = sessions[req.session_id] = {
            "history": [],
            "player_id": create_player(_new_visitor_name()),   # 每个会话一个全新玩家
        }
    async def generator ():
        parts = []
        async for event in graph_stream.astream(
            {"player_id": s["player_id"], "user_message": req.message,"ablation": {},
             "turn": 0, "round_no": len(s["history"]) // 2, "used_tools": [],
             "history": "\n".join(s["history"][-8:])},
            stream_mode="custom",
        ):
            t = event.get("token", "") if isinstance(event, dict) else ""
            if t:
                parts.append(t)
                yield f"data: {t}\n\n"
        reply = "".join(parts)
        s["history"].append(f"玩家：{req.message}")
        s["history"].append(f"老陈：{reply}")
        yield "data: [DONE]\n\n"

    return StreamingResponse(generator(), media_type="text/event-stream")

@app.get("/")
def index():
    return FileResponse("static/index.html")
