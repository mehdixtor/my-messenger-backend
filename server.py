import os, json, hmac, base64, hashlib, logging, secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from supabase import create_client

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("pink-rabbit")
app = FastAPI(title="Pink Rabbit Messenger", version="3.0")
origins = [x.strip() for x in os.getenv("ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000").split(",") if x.strip()]
app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
OWNERS = {x.strip() for x in os.getenv("OWNERS", "09904590545,09029016512,09193104357,09027699911").split(",") if x.strip()}
SUPABASE_KEY = os.getenv("SUPABASE_KEY") 
SUPABASE_URL = os.getenv("SUPABASE_URL")
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
active_connections = {}
online_users = {}
def now_iran(): return datetime.now(ZoneInfo("Asia/Tehran"))
def db(query):
    try: return query.execute()
    except Exception:
        log.exception("DB Error")
        raise HTTPException(503, "Database Error")
def auth_check(request):
    v = request.headers.get("authorization", "")
    if not v.lower().startswith("bearer "): raise HTTPException(401, "No Token")
    return v[7:].strip()
def get_user(phone):
    r = db(supabase.table("users").select("*").eq("phone", phone))
    if not r.data: raise HTTPException(404, "User Not Found")
    return r.data[0]
def check_ban(u):
    b = u.get("banned_until")
    if b:
        try:
            if datetime.fromisoformat(b) > now_iran(): return True
        except: pass
    return False
class PhoneReq(BaseModel): phone: str
class VerifyReq(BaseModel): phone: str; pin: str
class ProfileReq(BaseModel): phone: str; display_name: str|None=None; username: str|None=None; bio: str|None=None; avatar: str|None=None; privacy: str|None=None
class ChatMsg(BaseModel): receiver_phone: str|None=None; content: str; msg_type: str="text"; file_url: str|None=None
class AdminBan(BaseModel): admin_phone: str; target_phone: str; minutes: int
@app.get("/")
def index():
    try:
        with open("index.html", "r", encoding="utf-8") as f: return HTMLResponse(content=f.read())
    except: return HTMLResponse("index.html missing")
@app.post("/api/login")
def login(req: PhoneReq):
    p = req.phone.strip()
    r = db(supabase.table("users").select("phone").eq("phone", p))
    if r.data: return {"status": "exists"}
    pin = str(secrets.randbelow(900000) + 100000)
    db(supabase.table("users").insert({"phone": p, "pin": pin, "display_name": p, "username": f"u_{p[-4:]}", "bio": "Hi!", "avatar": "", "privacy": "everyone"}))
    return {"status": "new", "pin": pin}
@app.post("/api/verify")
def verify(req: VerifyReq):
    p, pin = req.phone.strip(), req.pin.strip()
    r = db(supabase.table("users").select("*").eq("phone", p).eq("pin", pin))
    if not r.data: raise HTTPException(401, "Invalid PIN")
    u = r.data[0]
    if check_ban(u): raise HTTPException(403, "Banned")
    return {"success": True, "user": {k: v for k, v in u.items() if k != "pin"}}
@app.get("/api/users")
def list_users(request: Request):
    p1 = auth_check(request)
    u1 = get_user(p1)
    r = db(supabase.table("users").select("*"))
    out = []
    for u in (r.data or []):
        if u["phone"] == p1: continue
        if u["privacy"] == "nobody" and p1 not in OWNERS: continue
        out.append({"phone": u["phone"], "name": u["display_name"], "username": u["username"], "avatar": u["avatar"], "is_online": u["phone"] in online_users})
    return out
@app.get("/api/messages/{p2}")
def get_msgs(p2: str, request: Request):
    p1 = auth_check(request)
    if p1 not in (p1, p2): raise HTTPException(403)
    msgs = db(supabase.table("messages").select("*").order("created_at", desc=False))
    history = []
    for m in (msgs.data or []):
        is_direct = (m["sender_phone"] == p1 and m["receiver_phone"] == p2) or (m["sender_phone"] == p2 and m["receiver_phone"] == p1)
        is_pub = m["receiver_phone"] is None and (m["sender_phone"] == p1 or m["sender_phone"] == p2)
        if is_direct or is_pub: history.append(m)
    return history
@app.post("/api/admin/ban")
def ban(req: AdminBan, request: Request):
    if auth_check(request) not in OWNERS: raise HTTPException(403)
    until = now_iran() + timedelta(minutes=req.minutes)
    db(supabase.table("users").update({"banned_until": until.isoformat()}).eq("phone", req.target_phone))
    return {"success": True}
@app.post("/api/admin/unban")
def unban(req: AdminBan, request: Request):
    if auth_check(request) not in OWNERS: raise HTTPException(403)
    db(supabase.table("users").update({"banned_until": None}).eq("phone", req.target_phone))
    return {"success": True}
@app.websocket("/ws/{phone}")
async def ws_endpoint(websocket: WebSocket, phone: str):
    await websocket.accept()
    active_connections[phone] = websocket
    online_users[phone] = now_iran()
    try:
        while True:
            data = await websocket.receive_json()
            t = data.get("type")
            if t == "chat":
                p2 = data.get("receiver_phone")
                row = {"sender_phone": phone, "receiver_phone": p2, "content": data["content"], "msg_type": data.get("msg_type", "text"), "file_url": data.get("file_url"), "created_at": now_iran().isoformat(), "is_edited": False, "deleted_for_everyone": False}
                res = db(supabase.table("messages").insert(row))
                msg = res.data[0] if res.data else row
                if p2:
                    if p2 in active_connections: await active_connections[p2].send_json({"type": "new_msg", "message": msg})
                else:
                    for conn in active_connections.values(): await conn.send_json({"type": "new_pub_msg", "message": msg})
            elif t in ("edit", "delete"):
                mid = data.get("id")
                f = db(supabase.table("messages").select("*").eq("id", mid).eq("sender_phone", phone))
                if not f.data: continue
                old = f.data[0]
                rcp = old.get("receiver_phone")
                ps = set(active_connections) if rcp is None else {phone, rcp}
                if t == "edit":
                    cnt = data.get("content")
                    db(supabase.table("messages").update({"content": cnt, "is_edited": True}).eq("id", mid))
                    for p in ps:
                        if p in active_connections: await active_connections[p].send_json({"type": "edit", "id": mid, "content": cnt})
                else:
                    db(supabase.table("messages").update({"deleted_for_everyone": True, "content": "Deleted"}).eq("id", mid))
                    for p in ps:
                        if p in active_connections: await active_connections[p].send_json({"type": "delete", "id": mid})
    except WebSocketDisconnect:
        active_connections.pop(phone, None)
        online_users.pop(phone, None)
        db(supabase.table("users").update({"last_seen": now_iran().isoformat()}).eq("phone", phone))
    except Exception:
        await websocket.close()
