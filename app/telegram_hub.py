"""Merged Telegram Accounts & Bots Hub + Direct Tool Connection Verifier."""
import httpx

from app import db


async def verify_telegram_bot_token(token: str) -> dict:
    """Verify a Telegram Bot token via official getMe API."""
    if not token or ":" not in token:
        return {"ok": False, "error": "Invalid bot token format"}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"https://api.telegram.org/bot{token}/getMe")
            data = r.json()
            if data.get("ok"):
                u = data["result"]
                return {"ok": True, "username": u.get("username", ""), "first_name": u.get("first_name", "")}
            return {"ok": False, "error": data.get("description", "Rejected by Telegram")}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


async def verify_tool_connection(conn_row: dict) -> dict:
    """Live-verify a connected tool or LLM provider."""
    tool = (conn_row.get("tool_id") or "").lower()
    secret = conn_row.get("secret_value") or ""
    base = (conn_row.get("base_url") or "").rstrip("/")

    if tool == "telegram_bot":
        return await verify_telegram_bot_token(secret)

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            if tool == "github":
                r = await client.get(
                    "https://api.github.com/user",
                    headers={"Authorization": f"Bearer {secret}", "Accept": "application/vnd.github+json"},
                )
                return {"ok": r.status_code == 200, "detail": r.json().get("login", r.status_code)}
            if tool == "ollama":
                url = (base or "http://localhost:11434") + "/api/tags"
                r = await client.get(url)
                return {"ok": r.status_code == 200, "detail": f"HTTP {r.status_code}"}
            if tool == "gemini":
                r = await client.get(f"https://generativelanguage.googleapis.com/v1beta/models?key={secret}")
                return {"ok": r.status_code == 200, "detail": f"HTTP {r.status_code}"}
            if tool == "anthropic":
                r = await client.get(
                    "https://api.anthropic.com/v1/models",
                    headers={"x-api-key": secret, "anthropic-version": "2023-06-01"},
                )
                return {"ok": r.status_code == 200, "detail": f"HTTP {r.status_code}"}
            # OpenAI / DeepSeek / Groq / OpenRouter / Custom
            ep = base or {
                "openai": "https://api.openai.com/v1",
                "deepseek": "https://api.deepseek.com/v1",
                "groq": "https://api.groq.com/v1",
                "openrouter": "https://openrouter.ai/api/v1",
            }.get(tool, "https://api.openai.com/v1")
            r = await client.get(f"{ep}/models", headers={"Authorization": f"Bearer {secret}"})
            return {"ok": r.status_code == 200, "detail": f"HTTP {r.status_code}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


async def verify_provider_key(provider_id: str) -> dict:
    """Live-check the key this instance holds for a provider family."""
    from app import config
    from app.llm import PROVIDERS

    meta = next((p for p in PROVIDERS if p["id"] == provider_id), None)
    if not meta:
        return {"ok": False, "provider": provider_id, "error": "مزوّد غير معروف"}
    key = config.provider_key(provider_id)
    if not key:
        return {
            "ok": False,
            "provider": provider_id,
            "configured": False,
            "error": "مفيش مفتاح محفوظ للمزوّد ده",
            "model": meta.get("default_model", ""),
        }
    base = (meta.get("base_url") or "").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            if meta["kind"] == "gemini":
                r = await client.get(f"{base}/models?key={key}")
            elif meta["kind"] == "anthropic":
                r = await client.get(
                    f"{base}/models",
                    headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                )
            else:
                if not base:
                    return {"ok": False, "provider": provider_id, "configured": True,
                            "error": "محتاج عنوان الـAPI من المزوّد"}
                r = await client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"})
            return {
                "ok": r.status_code == 200,
                "provider": provider_id,
                "configured": True,
                "http": r.status_code,
                "model": meta.get("default_model", ""),
            }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "provider": provider_id, "configured": True, "error": str(exc)[:200]}
