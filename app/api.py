from fastapi import FastAPI
from pydantic import BaseModel
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from app.agent.graph import build_graph
from collections import defaultdict
from app.world.state import get_or_create_player

# 钥匙 → {"s["history"]ory": [...], "player_id": N}，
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

@app.get("/")
def index():
    return FileResponse("static/index.html")
