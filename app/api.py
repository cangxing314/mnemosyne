from fastapi import FastAPI
from pydantic import BaseModel
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from app.agent.graph import build_graph
from collections import defaultdict
from app.world.state import get_or_create_player
from app.world.models import TurnLog, get_engine
from sqlalchemy.orm import Session

# 钥匙 → {"history": [...], "player_id": N}，
# 新客人配全新玩家号——记忆/态度/日志全隔离，换人真换人）
sessions: dict[str, dict] = {}

app = FastAPI(title="老陈铁匠铺")
# 挂静态目录：立绘等图片放 static/img/，前端 /img/xxx.png 就能访问到
app.mount("/img", StaticFiles(directory="static/img"), name="img")
graph=build_graph()

class ChatRequest(BaseModel):
    message: str
    session_id: str = "default"  # 前端带钥匙来，默认用 "default"

@app.post("/chat")
def chat(req: ChatRequest):
    s = sessions.get(req.session_id)
    if s is None:
        s = sessions[req.session_id] = {
            "history": [],
            "player_id": get_or_create_player(f"访客{len(sessions) + 1}"),
        }
    result = graph.invoke({
        "player_id": s["player_id"],
        "user_message": req.message,
        "turn": 0,
        "history": "\n".join(s["history"][-8:]),               # 和 CLI 同款：最近 8 条
    }, config={"configurable": {"thread_id": req.session_id}})
    reply = result.get("npc_reply", "")
    s["history"].append(f"玩家：{req.message}")                 # 这轮聊完，记进历史
    s["history"].append(f"老陈：{reply}")
    return {"reply": reply}


@app.get("/history")
#   def history(session_id: str = "default"):
#       """返回这个会话的玩家过往对话（前端刷新后渲染成气泡）。"""
#       步骤：
#        a. s = sessions.get(session_id)      # 拿这个会话的小档案
#        b. if s is None: return []           # 新客人（没注册过）→ 没历史
#        c. from sqlalchemy.orm import Session
#          from app.world.models import TurnLog, get_engine
#          with Session(get_engine()) as db:
#              logs = db.query(TurnLog).filter(
#                  TurnLog.player_id == s["player_id"]   # 只查这个玩家的日志
#              ).order_by(TurnLog.turn).all()            # 按轮次排好
#        d. 展开成气泡列表：每条日志 → 两条气泡（玩家 + 老陈）
#          return [
#              {"who": "user", "text": log.user_message},
#              {"who": "npc", "text": log.npc_reply},
#          ] for log in logs]（两层循环的列表推导，或先建空列表再 append）
#   要点：get 参数用 Query 写法——session_id 从网址里来（/history?session_id=xxx）
@app.get("/history")
def history(session_id: str = "default"):
    s=sessions.get(session_id)
    if s is None:
        return []
    with Session(get_engine()) as session:
        logs=session.query(TurnLog).filter(
            TurnLog.player_id == s["player_id"]
        ).order_by(TurnLog.turn).all()
        result = []
        for log in logs:
            result.append({"who": "user", "text": log.user_message})
            result.append({"who": "npc", "text": log.npc_reply})
        return result


@app.get("/")
def index():
    return FileResponse("static/index.html")
