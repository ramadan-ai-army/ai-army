"""Unified Agent Office — FastAPI backend.

Single SQLite DB (`office.db` WAL + FTS5), Unified Memory, Leader-first Orchestrator,
Quota Relay, Approvals, Attention Board (Kanban), and Live Dashboard.
"""
import asyncio
import base64
import hashlib
import hmac
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*_a, **_kw):
        return False
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app import config, db, llm, memory, orchestrator, persist, telegram_bot, telegram_hub
from app.llm import SUPPORTED_PROVIDERS
from app.models import (
    AgentCreate,
    AgentUpdate,
    ApprovalCreate,
    ChatRequest,
    CommanderAvatarUpload,
    CommanderUpdate,
    HallCreate,
    HubSettingsUpdate,
    LogCreate,
    MemoryCreate,
    MemoryUpdate,
    TaskCreate,
    TaskStatus,
    TelegramAccountCreate,
    TelegramBotCreate,
    ToolConnectionCreate,
)

load_dotenv()
BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
log = logging.getLogger("army.main")
logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Restore state, seed, start the Telegram bot, then serve."""
    if persist.enabled():
        restored = await asyncio.to_thread(persist.pull)
        log.info("turso restore: %s", restored)
    db.init_db()
    await telegram_bot.start()
    try:
        yield
    finally:
        await telegram_bot.stop()
        if persist.enabled():
            await persist.flush()


app = FastAPI(title="AI ARMY — Military Command Base", version="3.0.0", lifespan=lifespan)
UPLOADS_DIR = STATIC_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

# ---- dashboard access control -------------------------------------------------
COOKIE_NAME = "army_session"
_login_hits: dict = {}
PUBLIC_PREFIXES = ("/login", "/logout", "/static/", "/favicon", "/healthz", "/links")

LOGIN_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>دخول القاعدة</title><style>
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#070b0f;color:#f1f5f9;
font-family:"Segoe UI",system-ui,sans-serif;padding:20px}}
.box{{width:100%;max-width:360px;background:#111c19;border:1px solid rgba(34,197,94,.25);
border-radius:16px;padding:26px}}
h1{{font-size:19px;margin:0 0 6px}}p{{color:#94a3b8;font-size:13px;margin:0 0 18px}}
input{{width:100%;padding:13px;border-radius:10px;border:1px solid rgba(34,197,94,.25);
background:#0d141b;color:#f1f5f9;font-size:16px;margin-bottom:12px}}
button{{width:100%;padding:13px;border:0;border-radius:10px;background:#22c55e;color:#04120a;
font-weight:800;font-size:15px;cursor:pointer}}
.err{{color:#f87171;font-size:13px;margin:0 0 12px}}
</style></head><body><form class="box" method="post" action="/login">
<h1>🪖 القاعدة العسكرية</h1><p>ادخل الباسورد عشان تفتح الداشبورد.</p>
{error}<input type="password" name="password" placeholder="الباسورد" autofocus required autocapitalize="none" autocorrect="off" spellcheck="false" autocomplete="current-password" inputmode="text">
<input type="hidden" name="next" value="{next}"><button type="submit">دخول</button>
</form></body></html>"""


def _secret() -> bytes:
    return hashlib.sha256(
        ("ai-army|" + config.app_password() + "|" + config.app_secret()).encode()
    ).digest()


def make_token() -> str:
    ts = str(int(time.time()))
    sig = hmac.new(_secret(), ts.encode(), hashlib.sha256).hexdigest()[:40]
    return f"{ts}.{sig}"


def token_ok(token: str) -> bool:
    try:
        ts, sig = (token or "").split(".", 1)
        expected = hmac.new(_secret(), ts.encode(), hashlib.sha256).hexdigest()[:40]
        if not hmac.compare_digest(sig, expected):
            return False
        return int(ts) + config.session_days() * 86400 > time.time()
    except Exception:
        return False


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    public = path.startswith(PUBLIC_PREFIXES)
    if config.app_password() and not public and not token_ok(request.cookies.get(COOKIE_NAME, "")):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        return RedirectResponse(f"/login?next={quote(path)}", status_code=303)
    response = await call_next(request)
    if path.startswith("/api/") and request.method in ("POST", "PUT", "PATCH", "DELETE"):
        persist.mark_dirty()
    return response


LINKS_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#0d1117">
<title>لينكات شغلي</title>
<style>
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  body {
    margin: 0; padding: 18px 14px 40px;
    background: #0d1117; color: #e6edf3;
    font-family: "Segoe UI", Tahoma, "Noto Naskh Arabic", system-ui, sans-serif;
    font-size: 18px; line-height: 1.6;
  }
  h1 { font-size: 24px; margin: 6px 4px 4px; }
  .sub { color: #8b949e; font-size: 15px; margin: 0 4px 18px; }
  .card {
    display: flex; align-items: center; gap: 14px;
    background: #161b22; border: 1px solid #30363d; border-radius: 16px;
    padding: 16px 18px; margin-bottom: 12px;
    min-height: 76px; text-decoration: none; color: inherit;
    transition: background .12s, transform .12s;
  }
  .card:active { background: #1f2937; transform: scale(.985); }
  .ico { font-size: 30px; line-height: 1; width: 40px; text-align: center; flex: 0 0 40px; }
  .txt { flex: 1 1 auto; min-width: 0; }
  .name { font-size: 21px; font-weight: 700; display: block; }
  .hint { font-size: 14px; color: #8b949e; display: block; margin-top: 2px;
           overflow: hidden; text-overflow: ellipsis; white-space: nowrap; direction: ltr; text-align: right; }
  .foot { color: #6e7681; font-size: 13px; margin: 22px 4px 0; text-align: center; }
</style>
</head>
<body>
  <h1>لينكات شغلي</h1>
  <p class="sub">دوس على أي واحد يفتح على طول.</p>

  <a class="card" href="https://ai-army-socb.onrender.com/">
    <span class="ico">🪖</span>
    <span class="txt"><span class="name">القاعدة — AI Army</span>
      <span class="hint">ai-army-socb.onrender.com</span></span>
  </a>

  <a class="card" href="https://ronl-luxe.pages.dev/">
    <span class="ico">🌸</span>
    <span class="txt"><span class="name">معرض رونل</span>
      <span class="hint">ronl-luxe.pages.dev</span></span>
  </a>

  <a class="card" href="https://www.youtube.com/channel/UC-LNtFs4amAOSQqpFeY27CQ">
    <span class="ico">📖</span>
    <span class="txt"><span class="name">ترتيل — يوتيوب</span>
      <span class="hint">youtube.com/channel/UC-LNtFs4amAOSQqpFeY27CQ</span></span>
  </a>

  <a class="card" href="https://www.youtube.com/channel/UCG8rl97T27TG6qUn9a7znBA">
    <span class="ico">🪙</span>
    <span class="txt"><span class="name">أول جنية — يوتيوب</span>
      <span class="hint">youtube.com/channel/UCG8rl97T27TG6qUn9a7znBA</span></span>
  </a>

  <a class="card" href="https://github.com/ramadan-ai-army/ai-army">
    <span class="ico">💻</span>
    <span class="txt"><span class="name">الكود</span>
      <span class="hint">github.com/ramadan-ai-army/ai-army</span></span>
  </a>

  <p class="foot">لو عايزها على الشاشة الرئيسية: من كروم ← القائمة ← إضافة إلى الشاشة الرئيسية.</p>
</body>
</html>"""


@app.get("/links", response_class=HTMLResponse)
def links_page():
    return LINKS_HTML


@app.get("/login", response_class=HTMLResponse)
def login_page(next: str = "/"):
    safe_next = next if next.startswith("/") else "/"
    return LOGIN_HTML.format(error="", next=safe_next)


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request):
    raw = (await request.body()).decode("utf-8", "ignore")
    form = parse_qs(raw)
    password = (form.get("password", [""])[0] or "").strip()
    nxt = (form.get("next", ["/"])[0] or "/").strip()
    if not nxt.startswith("/"):
        nxt = "/"
    ip = request.client.host if request.client else "?"
    now = time.time()
    hits = [t for t in _login_hits.get(ip, []) if now - t < 300]
    if len(hits) >= 12:
        return HTMLResponse(
            LOGIN_HTML.format(error='<p class="err">محاولات كتير — استنى ٥ دقايق.</p>', next=nxt),
            status_code=429,
        )
    expected = config.app_password()
    # Phone keyboards: tolerate a stray capital (Android often capitalizes the first
    # letter). The dashboard password is lowercase only, so this costs nothing.
    if expected and (hmac.compare_digest(password, expected)
                     or hmac.compare_digest(password.lower(), expected.lower())):
        _login_hits.pop(ip, None)
        resp = RedirectResponse(nxt, status_code=303)
        resp.set_cookie(
            COOKIE_NAME,
            make_token(),
            max_age=config.session_days() * 86400,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
        return resp
    hits.append(now)
    _login_hits[ip] = hits
    return HTMLResponse(
        LOGIN_HTML.format(error='<p class="err">الباسورد غلط.</p>', next=nxt), status_code=401
    )


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ---- Supreme Commander Profile ----
@app.get("/api/commander")
def get_commander():
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM commander_profile WHERE id=1").fetchone()
    return dict(row) if row else {"id": 1, "name": "القائد الأعلى", "title": "Supreme Commander", "avatar_url": ""}


@app.put("/api/commander")
def update_commander(payload: CommanderUpdate):
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    if not fields:
        return get_commander()
    with db.connect() as conn:
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE commander_profile SET {sets}, updated_at=datetime('now') WHERE id=1", tuple(fields.values()))
        row = conn.execute("SELECT * FROM commander_profile WHERE id=1").fetchone()
    return dict(row)


@app.post("/api/commander/avatar")
def upload_commander_avatar(payload: CommanderAvatarUpload):
    m = re.match(r"^data:image/(png|jpeg|jpg|webp|gif);base64,(.+)$", payload.data_url.strip(), re.DOTALL)
    if not m:
        raise HTTPException(status_code=400, detail="Invalid image data URL")
    ext = "jpg" if m.group(1) == "jpeg" else m.group(1)
    raw = base64.b64decode(m.group(2))
    out = UPLOADS_DIR / f"commander.{ext}"
    out.write_bytes(raw)
    url = f"/static/uploads/commander.{ext}"
    with db.connect() as conn:
        conn.execute("UPDATE commander_profile SET avatar_url=?, updated_at=datetime('now') WHERE id=1", (url,))
        row = conn.execute("SELECT * FROM commander_profile WHERE id=1").fetchone()
    return dict(row)


@app.get("/api/health")
def health():
    with db.connect() as conn:
        agents = conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0]
        leader = conn.execute("SELECT name FROM agents WHERE is_leader=1").fetchone()
    return {"status": "ok", "agents": agents, "leader": leader[0] if leader else None}


@app.get("/api/providers")
def providers():
    return llm.provider_status()


@app.post("/api/providers/{provider_id}/verify")
async def verify_provider(provider_id: str):
    return await telegram_hub.verify_provider_key(provider_id)


@app.get("/api/status")
def full_status():
    return {
        "auth": bool(config.app_password()),
        "persistence": persist.status(),
        "telegram": telegram_bot.status(),
        "providers": llm.provider_status(),
        "db": db.get_db_stats(),
    }


# ---- Single DB Stats & Export ----
@app.post("/api/admin/restore-logs")
async def restore_logs(payload: dict | None = None):
    """One-off: re-insert log rows with their original timestamps."""
    rows = (payload or {}).get("rows") or []
    added = 0
    with db.connect() as conn:
        for r in rows:
            conn.execute(
                "INSERT INTO logs (agent_id, session_id, channel, role, content, created_at) VALUES (?,?,?,?,?,?)",
                (r.get("agent_id"), r.get("session_id"), r.get("channel", "telegram"),
                 r.get("role", "user"), r.get("content", ""), r.get("created_at")),
            )
            added += 1
    return {"inserted": added}


@app.post("/api/admin/prune-traces")
async def prune_traces(payload: dict | None = None):
    """One-off cleanup: drop dashboard-channel log rows made by tests, inside a window."""
    body = payload or {}
    since = str(body.get("since", "2026-12-09 22:50:00"))
    until = str(body.get("until", "9999-12-31 00:00:00"))
    with db.connect() as conn:
        logs = conn.execute(
            "SELECT COUNT(*) FROM logs WHERE channel = 'dashboard' AND created_at >= ? AND created_at <= ?",
            (since, until),
        ).fetchone()[0]
        conn.execute(
            "DELETE FROM logs WHERE channel = 'dashboard' AND created_at >= ? AND created_at <= ?",
            (since, until),
        )
        appr = conn.execute(
            "SELECT COUNT(*) FROM approvals WHERE status = 'pending' AND created_at >= ? AND created_at <= ?",
            (since, until),
        ).fetchone()[0]
        conn.execute(
            "UPDATE approvals SET status = 'rejected' WHERE status = 'pending' AND created_at >= ? AND created_at <= ?",
            (since, until),
        )
    return {"logs_deleted": logs, "approvals_rejected": appr, "since": since, "until": until}


@app.get("/api/db/stats")
def db_stats():
    return db.get_db_stats()


@app.get("/api/db/export")
def db_export():
    return db.export_db_snapshot()


# ---- Agents ----
@app.get("/api/agents")
def list_agents():
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM agents ORDER BY is_leader DESC, id").fetchall()
    return [db.row_to_dict(r) for r in rows]


@app.post("/api/agents", status_code=201)
def create_agent(payload: AgentCreate):
    with db.connect() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO agents (name, role, provider, model, api_key, system_prompt, personality, "
                "telegram_bot_token, telegram_username, fallback_provider, fallback_model, custom_base_url, rank, hall_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    payload.name,
                    payload.role,
                    payload.provider,
                    payload.model,
                    payload.api_key,
                    payload.system_prompt,
                    payload.personality,
                    payload.telegram_bot_token,
                    payload.telegram_username,
                    payload.fallback_provider,
                    payload.fallback_model,
                    payload.custom_base_url,
                    payload.rank,
                    payload.hall_id,
                ),
            )
            agent_id = cur.lastrowid
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Could not create agent (name must be unique): {e}")
        row = conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
    return db.row_to_dict(row)


@app.get("/api/agents/{agent_id}")
def get_agent(agent_id: int):
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Agent not found")
    return db.row_to_dict(row)


@app.put("/api/agents/{agent_id}")
def update_agent(agent_id: int, payload: AgentUpdate):
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    for secret in ("api_key", "telegram_bot_token"):
        if fields.get(secret) == "***":
            fields.pop(secret)
    if not fields:
        return get_agent(agent_id)
    with db.connect() as conn:
        if not conn.execute("SELECT id FROM agents WHERE id=?", (agent_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Agent not found")
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE agents SET {sets} WHERE id=?", (*fields.values(), agent_id))
        row = conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
    return db.row_to_dict(row)


@app.delete("/api/agents/{agent_id}")
def delete_agent(agent_id: int):
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Agent not found")
        if row["is_leader"]:
            raise HTTPException(status_code=400, detail="Cannot delete the leader. Make another agent leader first.")
        conn.execute("DELETE FROM agents WHERE id=?", (agent_id,))
    return {"deleted": agent_id}


@app.post("/api/agents/{agent_id}/make-leader")
def make_leader(agent_id: int):
    with db.connect() as conn:
        if not db.make_leader(conn, agent_id):
            raise HTTPException(status_code=404, detail="Agent not found")
        conn.execute(
            "INSERT INTO logs (agent_id, channel, role, content) VALUES (?,?,?,?)",
            (agent_id, "dashboard", "system", "Agent was set as leader (previous leader unset)."),
        )
        row = conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
    return db.row_to_dict(row)


# ---- Unified Memory Vault ----
@app.get("/api/memory")
def get_memory(q: Optional[str] = None, scope: Optional[str] = None, agent_id: Optional[int] = None, limit: int = 100):
    if q and q.strip():
        return memory.search_memory(q.strip(), agent_id=agent_id, scope=scope, limit=limit)
    return memory.list_memories(scope=scope, agent_id=agent_id, limit=limit)


@app.post("/api/memory", status_code=201)
def create_memory(payload: MemoryCreate):
    return memory.add_memory(
        content=payload.content,
        scope=payload.scope,
        agent_id=payload.agent_id,
        category=payload.category,
        tags=payload.tags,
        importance=payload.importance,
    )


@app.put("/api/memory/{memory_id}")
def edit_memory(memory_id: int, payload: MemoryUpdate):
    updated = memory.update_memory(memory_id, **payload.model_dump())
    if not updated:
        raise HTTPException(status_code=404, detail="Memory item not found")
    return updated


@app.delete("/api/memory/{memory_id}")
def remove_memory(memory_id: int):
    if not memory.delete_memory(memory_id):
        raise HTTPException(status_code=404, detail="Memory item not found")
    return {"deleted": memory_id}


# ---- Tasks (Attention Board / Kanban) ----
@app.get("/api/tasks")
def list_tasks():
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT t.*, a.name AS assignee_name FROM tasks t "
            "LEFT JOIN agents a ON a.id = t.assignee_agent_id ORDER BY t.id DESC"
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/tasks", status_code=201)
def create_task(payload: TaskCreate):
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO tasks (title, description, status, assignee_agent_id) VALUES (?,?,?,?)",
            (payload.title, payload.description, payload.status, payload.assignee_agent_id),
        )
        row = conn.execute(
            "SELECT t.*, a.name AS assignee_name FROM tasks t "
            "LEFT JOIN agents a ON a.id = t.assignee_agent_id WHERE t.id=?",
            (cur.lastrowid,),
        ).fetchone()
    return dict(row)


@app.patch("/api/tasks/{task_id}")
def update_task(task_id: int, payload: TaskStatus):
    with db.connect() as conn:
        if not conn.execute("SELECT id FROM tasks WHERE id=?", (task_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Task not found")
        conn.execute("UPDATE tasks SET status=? WHERE id=?", (payload.status, task_id))
        row = conn.execute(
            "SELECT t.*, a.name AS assignee_name FROM tasks t "
            "LEFT JOIN agents a ON a.id = t.assignee_agent_id WHERE t.id=?",
            (task_id,),
        ).fetchone()
    return dict(row)


# ---- Logs / messages ----
@app.get("/api/logs")
def list_logs(limit: int = 100, channel: Optional[str] = None):
    with db.connect() as conn:
        if channel and channel != "all":
            rows = conn.execute(
                "SELECT l.*, a.name AS agent_name FROM logs l LEFT JOIN agents a ON a.id=l.agent_id "
                "WHERE l.channel=? ORDER BY l.id DESC LIMIT ?",
                (channel, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT l.*, a.name AS agent_name FROM logs l LEFT JOIN agents a ON a.id=l.agent_id "
                "ORDER BY l.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(r) for r in reversed(rows)]


@app.post("/api/logs", status_code=201)
def create_log(payload: LogCreate):
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO logs (agent_id, session_id, channel, role, content) VALUES (?,?,?,?,?)",
            (payload.agent_id, payload.session_id, payload.channel, payload.role, payload.content),
        )
        row = conn.execute("SELECT * FROM logs WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


# ---- Approvals ----
@app.get("/api/approvals")
def list_approvals():
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT ap.*, a.name AS agent_name FROM approvals ap "
            "LEFT JOIN agents a ON a.id = ap.agent_id ORDER BY ap.id DESC"
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/approvals", status_code=201)
def create_approval(payload: ApprovalCreate):
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO approvals (title, description, agent_id) VALUES (?,?,?)",
            (payload.title, payload.description, payload.agent_id),
        )
        row = conn.execute("SELECT * FROM approvals WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


def _set_approval(approval_id: int, status: str):
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Approval not found")
        conn.execute("UPDATE approvals SET status=? WHERE id=?", (status, approval_id))
        row = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    return dict(row)


@app.post("/api/approvals/{approval_id}/approve")
def approve(approval_id: int):
    return _set_approval(approval_id, "approved")


@app.post("/api/approvals/{approval_id}/reject")
def reject(approval_id: int):
    return _set_approval(approval_id, "rejected")


# ---- Chat (Leader-first Orchestrator) ----
@app.post("/api/chat")
async def chat(payload: ChatRequest):
    try:
        res = await orchestrator.run_turn(
            message=payload.message,
            agent_id=payload.agent_id,
            channel=payload.channel,
            session_id=payload.session_id,
            verify=payload.verify,
        )
        salute_ids = [res["agent"]["id"]] if res.get("agent") else []
        res["salute_agents"] = salute_ids
        return res
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/usage")
def usage():
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT a.name AS agent, u.provider, u.model, SUM(u.tokens) AS tokens, "
            "ROUND(SUM(u.cost_usd), 6) AS cost_usd, COUNT(*) AS calls "
            "FROM usage u LEFT JOIN agents a ON a.id=u.agent_id GROUP BY u.agent_id, u.provider, u.model"
        ).fetchall()
    return [dict(r) for r in rows]


# ---- Multi-Hall 3D Base ----
@app.get("/api/halls")
def list_halls():
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT h.*, (SELECT COUNT(*) FROM agents a WHERE a.hall_id = h.id) AS soldier_count "
            "FROM halls h ORDER BY h.id"
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/halls", status_code=201)
def create_hall(payload: HallCreate):
    with db.connect() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO halls (name, name_ar, icon, accent_color, description) VALUES (?,?,?,?,?)",
                (payload.name, payload.name_ar or payload.name, payload.icon, payload.accent_color, payload.description),
            )
            row = conn.execute("SELECT * FROM halls WHERE id=?", (cur.lastrowid,)).fetchone()
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Could not create hall: {e}")
    return dict(row)


# ---- Merged Telegram Accounts & Bots Hub ----
@app.get("/api/telegram-hub/accounts")
def list_tg_accounts():
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM telegram_accounts ORDER BY id DESC").fetchall()
    return [db.row_to_dict(r) for r in rows]


@app.post("/api/telegram-hub/accounts", status_code=201)
def create_tg_account(payload: TelegramAccountCreate):
    with db.connect() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO telegram_accounts (label, phone, username, encrypted_session, status) VALUES (?,?,?,?,?)",
                (payload.label, payload.phone, payload.username, payload.encrypted_session,
                 "CONNECTED" if payload.encrypted_session else "PENDING"),
            )
            row = conn.execute("SELECT * FROM telegram_accounts WHERE id=?", (cur.lastrowid,)).fetchone()
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Could not add Telegram account: {e}")
    return db.row_to_dict(row)


@app.delete("/api/telegram-hub/accounts/{acc_id}")
def delete_tg_account(acc_id: int):
    with db.connect() as conn:
        conn.execute("DELETE FROM telegram_accounts WHERE id=?", (acc_id,))
    return {"deleted": acc_id}


@app.get("/api/telegram-hub/bots")
def list_tg_bots():
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT b.*, a.name AS agent_name, acc.label AS account_label "
            "FROM telegram_bots b "
            "LEFT JOIN agents a ON a.id = b.agent_id "
            "LEFT JOIN telegram_accounts acc ON acc.id = b.account_id "
            "ORDER BY b.id DESC"
        ).fetchall()
    return [db.row_to_dict(r) for r in rows]


@app.post("/api/telegram-hub/bots", status_code=201)
def create_tg_bot(payload: TelegramBotCreate):
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO telegram_bots (account_id, agent_id, name, username, encrypted_token, group_chat_id, auto_reply) "
            "VALUES (?,?,?,?,?,?,?)",
            (payload.account_id, payload.agent_id, payload.name, payload.username,
             payload.encrypted_token, payload.group_chat_id, 1 if payload.auto_reply else 0),
        )
        # Also sync token onto linked soldier if agent_id is provided
        if payload.agent_id and payload.encrypted_token:
            conn.execute(
                "UPDATE agents SET telegram_bot_token=?, telegram_username=? WHERE id=?",
                (payload.encrypted_token, payload.username, payload.agent_id),
            )
        row = conn.execute("SELECT * FROM telegram_bots WHERE id=?", (cur.lastrowid,)).fetchone()
    return db.row_to_dict(row)


@app.post("/api/telegram-hub/bots/{bot_id}/verify")
async def verify_tg_bot(bot_id: int):
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM telegram_bots WHERE id=?", (bot_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Bot not found")
    res = await telegram_hub.verify_telegram_bot_token(row["encrypted_token"])
    with db.connect() as conn:
        conn.execute(
            "UPDATE telegram_bots SET status=?, username=COALESCE(NULLIF(?,''), username) WHERE id=?",
            ("VERIFIED" if res.get("ok") else "ERROR", res.get("username", ""), bot_id),
        )
    return res


@app.delete("/api/telegram-hub/bots/{bot_id}")
def delete_tg_bot(bot_id: int):
    with db.connect() as conn:
        conn.execute("DELETE FROM telegram_bots WHERE id=?", (bot_id,))
    return {"deleted": bot_id}


@app.get("/api/telegram-hub/settings")
def get_hub_settings():
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM hub_settings WHERE id=1").fetchone()
    return db.row_to_dict(row) if row else {}


@app.put("/api/telegram-hub/settings")
def update_hub_settings(payload: HubSettingsUpdate):
    fields = {k: v for k, v in payload.model_dump().items() if v is not None and v != "***"}
    if fields:
        with db.connect() as conn:
            sets = ", ".join(f"{k}=?" for k in fields)
            conn.execute(f"UPDATE hub_settings SET {sets} WHERE id=1", tuple(fields.values()))
    return get_hub_settings()


# ---- Direct Tool Login & Connections Center ----
@app.get("/api/connections")
def list_connections():
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM tool_connections ORDER BY id DESC").fetchall()
    return [db.row_to_dict(r) for r in rows]


@app.post("/api/connections", status_code=201)
def create_connection(payload: ToolConnectionCreate):
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO tool_connections (tool_id, name, auth_type, secret_value, base_url, status) VALUES (?,?,?,?,?,?)",
            (payload.tool_id, payload.name, payload.auth_type, payload.secret_value, payload.base_url, "connected"),
        )
        row = conn.execute("SELECT * FROM tool_connections WHERE id=?", (cur.lastrowid,)).fetchone()
    return db.row_to_dict(row)


@app.post("/api/connections/{conn_id}/verify")
async def verify_connection(conn_id: int):
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM tool_connections WHERE id=?", (conn_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Connection not found")
    res = await telegram_hub.verify_tool_connection(dict(row))
    status = "verified" if res.get("ok") else "error"
    with db.connect() as conn:
        conn.execute(
            "UPDATE tool_connections SET status=?, last_verified_at=datetime('now') WHERE id=?",
            (status, conn_id),
        )
    return res


@app.delete("/api/connections/{conn_id}")
def delete_connection(conn_id: int):
    with db.connect() as conn:
        conn.execute("DELETE FROM tool_connections WHERE id=?", (conn_id,))
    return {"deleted": conn_id}


# ---- Dashboard (static) ----
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")
