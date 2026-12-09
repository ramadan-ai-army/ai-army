"""One Arabic Telegram bot, started inside the web process.

The web process owns the bot: FastAPI's lifespan starts long polling on the same
event loop, so a single container on a free host gives both the dashboard and
the bot. No second process, no public webhook, no extra service.

Who may talk to it: the first chat that sends /start claims the bot and is
stored in the `settings` table; any other chat is politely refused. That keeps
one stranger from spending the commander's free quota.
"""
import asyncio
import logging
import os

from app import db
from app.orchestrator import run_turn

log = logging.getLogger("army.telegram")

_application = None
_status = {"configured": False, "running": False, "username": "", "error": "", "owner": ""}

WELCOME = (
    "أهلاً يا فندم 🫡\n"
    "أنا القاعدة. اكتب طلبك بالعربي وأنا أوزّعه على الوكيل المناسب:\n"
    "• ترتيل — أحاديث وسكربتات قناة القرآن\n"
    "• أول جنية — حكايات وأفكار السلسلة\n"
    "• رونل — كوبي العطور والردود\n"
    "• البنك — ستوري بورد وبرومبتات\n\n"
    "أوامر: /agents تعرض الوكلاء، /status حالة التشغيل، /id رقم الشات."
)


def allowed_ids() -> set:
    """Numeric Telegram user ids allowed to use the bot. Empty = locked."""
    raw = os.getenv("TELEGRAM_OWNER_ID", "") or ""
    return {part.strip() for part in raw.replace(";", ",").split(",") if part.strip()}


def status() -> dict:
    allow = allowed_ids()
    _status["allowlist"] = sorted(allow)
    _status["locked"] = not allow
    return dict(_status)


def route(text: str, agents: list) -> dict:
    """Pick the agent: explicit name mention first, otherwise the leader."""
    lowered = text.lower()
    for agent in agents:
        name = (agent.get("name") or "").lower()
        if name and (name in lowered or f"@{name}" in lowered):
            return {"agent": agent, "reason": f"mention:{agent['name']}"}
    leader = next((a for a in agents if a.get("is_leader")), agents[0] if agents else None)
    return {"agent": leader, "reason": "leader"}


def _agents() -> list:
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM agents ORDER BY is_leader DESC, id").fetchall()
    return [dict(r) for r in rows]


async def _reply(update, text: str) -> None:
    if not update.message:
        return
    await update.message.reply_text(text[:3900])


async def _handle(update, context) -> None:  # noqa: ANN001 - telegram objects
    msg = update.message
    if not msg or not msg.text:
        return
    chat_id = str(msg.chat_id)
    user_id = str(getattr(msg.from_user, "id", "") or "")
    allow = allowed_ids()
    if not allow:
        # Fail closed: no allowlist means nobody, not everybody.
        log.warning("telegram: TELEGRAM_OWNER_ID is not set - refusing chat %s", chat_id)
        return
    if user_id not in allow and chat_id not in allow:
        # Silent drop: no model call, no memory write, no quota spend, and no
        # reply that tells a stranger what this bot is.
        log.warning("telegram: refused chat %s user %s (not allowlisted)", chat_id, user_id)
        return

    text = msg.text.strip()
    lowered = text.lower()
    if lowered.startswith("/start") or lowered.startswith("/help"):
        await _reply(update, WELCOME)
        return
    if lowered.startswith("/id"):
        await _reply(update, f"chat_id: {chat_id}")
        return
    if lowered.startswith("/status"):
        agents = _agents()
        lines = [f"الوكلاء: {len(agents)}"]
        for a in agents:
            lines.append(f"• {a['name']} — {a['provider']}/{a['model']}")
        lines.append(f"الاتصال: {'متوصل' if _status['running'] else 'واقف'}")
        await _reply(update, "\n".join(lines))
        return
    if lowered.startswith("/agents"):
        agents = _agents()
        lines = []
        for a in agents:
            crown = "👑 " if a.get("is_leader") else "• "
            lines.append(f"{crown}{a['name']} — {a['role']}\n   {a['provider']}/{a['model']}")
        await _reply(update, "\n".join(lines) or "مفيش وكلاء.")
        return

    agents = _agents()
    if not agents:
        await _reply(update, "مفيش وكلاء متسجلين في القاعدة.")
        return
    picked = route(text, agents)
    target = picked["agent"]
    try:
        res = await run_turn(message=text, agent_id=target["id"], channel="telegram")
    except Exception as exc:  # noqa: BLE001
        log.exception("turn failed")
        await _reply(update, f"حصلت مشكلة في التشغيل: {str(exc)[:300]}")
        return

    reply = res.get("reply") or ""
    for handoff in res.get("handoffs") or []:
        reply += f"\n\n↪️ {handoff['agent']}:\n{handoff['reply']}"
    for approval in res.get("approvals") or []:
        reply += f"\n\n⏳ محتاج موافقتك: {approval['title']} (طلب #{approval['id']})"
    if res.get("failover_used"):
        reply += f"\n\n(المزوّد الأساسي وقع، ردّيت من {res['provider']})"
    await _reply(update, reply or "مفيش رد.")


async def start() -> None:
    """Long-poll the bot. Safe to call when no token is configured."""
    global _application
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        _status.update({"configured": False, "running": False, "error": "مفيش توكن"})
        log.info("telegram: no TELEGRAM_BOT_TOKEN, bot not started")
        return

    _status["configured"] = True
    try:
        from telegram.ext import Application, CommandHandler, MessageHandler, filters

        application = Application.builder().token(token).build()
        application.add_handler(CommandHandler(["start", "help", "agents", "status", "id"], _handle))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _handle))
        await application.initialize()
        await application.bot.delete_webhook(drop_pending_updates=False)
        me = await application.bot.get_me()
        await application.start()
        await application.updater.start_polling(drop_pending_updates=False)
        _application = application
        _status.update({"running": True, "username": me.username or "", "error": ""})
        log.info("telegram: polling as @%s", me.username)
    except Exception as exc:  # noqa: BLE001 - never take the web app down
        _status.update({"running": False, "error": str(exc)[:300]})
        log.exception("telegram: failed to start")


async def stop() -> None:
    global _application
    application, _application = _application, None
    _status["running"] = False
    if application is None:
        return
    try:
        if application.updater and application.updater.running:
            await application.updater.stop()
        await application.stop()
        await application.shutdown()
    except Exception:  # noqa: BLE001
        log.exception("telegram: failed to stop cleanly")


def run_forever() -> None:
    """Standalone entry point, for running the bot without the web app."""
    logging.basicConfig(level=logging.INFO)
    db.init_db()

    async def _main():
        await start()
        while True:
            await asyncio.sleep(3600)

    asyncio.run(_main())


if __name__ == "__main__":
    run_forever()
