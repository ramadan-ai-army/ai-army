"""Provider-agnostic LLM client: provider registry, free failover chain, cost estimate.

Provider families the commander asked about:
- Google Gemini  -> live (free tier key), primary
- Groq           -> free failover, second in the chain
- OpenRouter     -> free models, third in the chain
- OpenAI / Anthropic Claude / Meta Muse -> slots exist, honestly shown as
  "not connected" until a key is added. None of them has a free grant, so
  nothing is signed up for and nothing is spent.
"""
import os

import httpx

from app import config

PROVIDERS = [
    {
        "id": "gemini",
        "name": "Google Gemini",
        "name_ar": "جوجل جيميني",
        "kind": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "default_model": "gemini-3.5-flash",
        "free": True,
        "note_ar": "المزوّد الأساسي — مجاني بحدود استخدام يومية",
    },
    {
        "id": "groq",
        "name": "Groq",
        "name_ar": "جروق",
        "kind": "openai-compatible",
        "base_url": "https://api.groq.com/openai/v1",
        "default_model": "openai/gpt-oss-120b",
        "free": True,
        "note_ar": "بديل مجاني بيشتغل أوتوماتيك لو Gemini وقف",
    },
    {
        "id": "openrouter",
        "name": "OpenRouter (free models)",
        "name_ar": "أوبن راوتر",
        "kind": "openai-compatible",
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "nvidia/nemotron-3-ultra-550b-a55b:free",
        "free": True,
        "note_ar": "الموديلات المجانية بس",
    },
    {
        "id": "openai",
        "name": "OpenAI (ChatGPT)",
        "name_ar": "أوبن إيه آي (شات جي بي تي)",
        "kind": "openai-compatible",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
        "free": False,
        "note_ar": "مدفوع بالتوكن — محتاج مفتاح وكارت، مش متوصل",
    },
    {
        "id": "anthropic",
        "name": "Anthropic Claude",
        "name_ar": "كلود",
        "kind": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "default_model": "claude-sonnet-4-5",
        "free": False,
        "note_ar": "مدفوع بالتوكن — محتاج مفتاح وكارت، مش متوصل",
    },
    {
        "id": "muse",
        "name": "Meta Muse (Model API)",
        "name_ar": "ميوز من ميتا",
        "kind": "openai-compatible",
        "base_url": "",
        "default_model": "",
        "free": False,
        "note_ar": "محتاج مفتاح وعنوان الـAPI من ميتا، مش متوصل",
    },
]

SUPPORTED_PROVIDERS = PROVIDERS

# Order used when an agent's own provider is down or out of quota.
FREE_CHAIN = [
    ("gemini", "gemini-3.5-flash"),
    ("groq", "openai/gpt-oss-120b"),
    ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free"),
]

# Approximate blended USD per 1M tokens for dashboard tracking.
COST_PER_1M_TOKENS = {
    "gemini": 0.25,
    "groq": 0.15,
    "openrouter": 0.50,
    "openai": 0.60,
    "anthropic": 3.00,
    "muse": 0.50,
    "demo": 0.0,
}


def provider_status() -> list:
    """Registry plus whether a key is present right now."""
    out = []
    for meta in PROVIDERS:
        item = dict(meta)
        key = config.provider_key(meta["id"])
        item["configured"] = bool(key)
        item["status_ar"] = "متوصل" if key else "مش متوصل"
        out.append(item)
    return out


def estimate_cost_usd(provider: str, model: str, tokens: int) -> float:
    rate = COST_PER_1M_TOKENS.get((provider or "").lower(), 0.50)
    return round((max(0, int(tokens or 0)) / 1_000_000.0) * rate, 6)


def demo_reply(agent_name: str, role: str, message: str) -> dict:
    return {
        "content": (
            f"[وضع العرض — مفيش مفتاح API متظبط لـ {agent_name}] "
            f"استلمت: «{message}». ضيف مفتاح من صفحة الإعدادات عشان تاخد رد حقيقي."
        ),
        "provider": "demo",
        "model": "demo",
        "tokens": 0,
        "cost_usd": 0.0,
        "failover_used": False,
        "chain": [],
        "attempts": [],
    }


def _candidates(agent: dict) -> list:
    """Ordered (provider, model) attempts for this agent, keys only."""
    chain = []

    def add(pid, model):
        pid = (pid or "").strip().lower()
        if not pid:
            return
        meta = next((p for p in PROVIDERS if p["id"] == pid), None)
        model = (model or "").strip() or (meta["default_model"] if meta else "")
        if not model:
            return
        if (pid, model) not in chain:
            chain.append((pid, model))

    add(agent.get("provider"), agent.get("model"))
    add(agent.get("fallback_provider"), agent.get("fallback_model"))
    for pid, model in FREE_CHAIN:
        add(pid, model)

    usable = []
    for pid, model in chain:
        meta = next((p for p in PROVIDERS if p["id"] == pid), None)
        if meta is None:
            continue
        if config.provider_key(pid) or (meta.get("base_url") or "").startswith("http://localhost"):
            usable.append((pid, model))
    return usable


async def _invoke_provider(
    provider: str,
    model: str,
    api_key: str,
    system: str,
    messages: list,
    custom_base_url: str = "",
) -> dict:
    meta = next((p for p in PROVIDERS if p["id"] == provider), None)
    kind = meta["kind"] if meta else "openai-compatible"
    base = (custom_base_url or (meta or {}).get("base_url") or "").rstrip("/")

    async with httpx.AsyncClient(timeout=90.0) as client:
        if kind == "anthropic":
            resp = await client.post(
                f"{base or 'https://api.anthropic.com/v1'}/messages",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": 1600,
                    "system": system,
                    "messages": [
                        {"role": m["role"], "content": m["content"]}
                        for m in messages
                        if m["role"] != "system"
                    ],
                },
            )
            resp.raise_for_status()
            data = resp.json()
            text = "".join(b.get("text", "") for b in data.get("content", []))
            usage = data.get("usage", {})
            tokens = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
            return {"content": text, "provider": provider, "model": model, "tokens": tokens}

        if kind == "gemini":
            resp = await client.post(
                f"{base or 'https://generativelanguage.googleapis.com/v1beta'}"
                f"/models/{model}:generateContent?key={api_key}",
                headers={"content-type": "application/json"},
                json={
                    "system_instruction": {"parts": [{"text": system}]},
                    "contents": [
                        {
                            "role": "user" if m["role"] == "user" else "model",
                            "parts": [{"text": m["content"]}],
                        }
                        for m in messages
                    ],
                },
            )
            resp.raise_for_status()
            data = resp.json()
            parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            tokens = data.get("usageMetadata", {}).get("totalTokenCount", 0)
            return {
                "content": "".join(p.get("text", "") for p in parts),
                "provider": provider,
                "model": model,
                "tokens": tokens,
            }

        if not base:
            raise RuntimeError(f"{provider}: مفيش عنوان API متسجل")
        resp = await client.post(
            f"{base}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "content-type": "application/json"},
            json={"model": model, "messages": [{"role": "system", "content": system}] + messages},
        )
        resp.raise_for_status()
        data = resp.json()
        choice = data.get("choices", [{}])[0].get("message", {})
        tokens = data.get("usage", {}).get("total_tokens", 0)
        return {"content": choice.get("content", ""), "provider": provider, "model": model, "tokens": tokens}


async def chat(agent: dict, messages: list, custom_base_url: str = "") -> dict:
    """Call the agent's provider, failing over down the free chain if needed."""
    system = agent.get("system_prompt") or (
        f"You are {agent.get('name', 'Agent')}, role: {agent.get('role', 'assistant')}."
    )
    base_url = agent.get("custom_base_url") or custom_base_url
    candidates = _candidates(agent)

    if not candidates:
        last = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        return demo_reply(agent.get("name", "Agent"), agent.get("role", "assistant"), last)

    attempts = []
    for index, (pid, model) in enumerate(candidates):
        try:
            res = await _invoke_provider(pid, model, config.provider_key(pid), system, messages, base_url)
            if not (res.get("content") or "").strip():
                raise RuntimeError("رد فاضي من المزوّد")
            res["cost_usd"] = estimate_cost_usd(res["provider"], res["model"], res.get("tokens", 0))
            res["failover_used"] = index > 0
            res["chain"] = [f"{p}:{m}" for p, m in candidates]
            res["attempts"] = attempts
            return res
        except Exception as exc:  # noqa: BLE001 - try the next provider
            attempts.append(f"{pid}/{model}: {type(exc).__name__}: {str(exc)[:160]}")

    raise RuntimeError("كل المزوّدين فشلوا — " + " | ".join(attempts))
