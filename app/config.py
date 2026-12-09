"""Central configuration, read from the environment at call time.

Nothing here is stored in the database: the instance is single-tenant (one
commander) so keys live in the host's environment variables, never in code,
never in the repo, never in a JSON dump of the dashboard.
"""
import os


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


# ---- dashboard access ----
def app_password() -> str:
    """Password required to open the dashboard. Empty = local dev, no login."""
    return _env("APP_PASSWORD")


def app_secret() -> str:
    """Extra salt for the session cookie signature (optional)."""
    return _env("APP_SECRET")


def session_days() -> int:
    try:
        return max(1, int(_env("SESSION_DAYS", "30")))
    except ValueError:
        return 30


# ---- telegram ----
def telegram_bot_token() -> str:
    return _env("TELEGRAM_BOT_TOKEN")


def telegram_owner_id() -> str:
    """Optional hard-coded owner chat id. Empty = the first /start claims the bot."""
    return _env("TELEGRAM_OWNER_ID")


# ---- persistence (Turso snapshot store) ----
def turso_url() -> str:
    return _env("TURSO_URL")


def turso_token() -> str:
    return _env("TURSO_TOKEN")


def persistence_enabled() -> bool:
    return bool(turso_url() and turso_token())


# ---- llm keys ----
def provider_key(provider_id: str) -> str:
    return _env(f"{provider_id.upper()}_API_KEY")
