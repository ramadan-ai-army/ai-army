"""Durable storage for hosts with an ephemeral disk (Render free, Koyeb, ...).

The app keeps using one local SQLite file (WAL + FTS5), and this module copies
that whole file into a Turso database over plain HTTPS as a base64 snapshot.

Why a snapshot instead of rewriting every query against Turso:
- the app's SQL, triggers and FTS5 index keep working untouched;
- the free Turso plan (5 GB, 500M reads, 10M writes) fits this easily;
- one write per save instead of one write per query.

Trade-off, stated plainly: anything written in the last few seconds before a
hard crash is lost. Every write is pushed within a few seconds, and a final
push runs on shutdown.
"""
import asyncio
import base64
import logging
import sqlite3
from pathlib import Path

import httpx

from app import config, db

log = logging.getLogger("army.persist")

SNAPSHOT_TABLE = (
    "CREATE TABLE IF NOT EXISTS army_snapshot ("
    "id INTEGER PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT)"
)
SNAPSHOT_UPSERT = (
    "INSERT INTO army_snapshot (id, payload, updated_at) VALUES (1, ?, datetime('now')) "
    "ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at"
)

_dirty = False
_pump_task = None


def enabled() -> bool:
    return config.persistence_enabled()


def _endpoint() -> str:
    base = config.turso_url().replace("libsql://", "https://").rstrip("/")
    return base + "/v2/pipeline"


def _run(statements: list) -> list:
    """Run [(sql, args), ...] in one Turso HTTP pipeline call."""
    requests = []
    for sql, args in statements:
        requests.append(
            {
                "type": "execute",
                "stmt": {"sql": sql, "args": [{"type": "text", "value": str(a)} for a in args]},
            }
        )
    requests.append({"type": "close"})
    resp = httpx.post(
        _endpoint(),
        json={"requests": requests},
        headers={"Authorization": f"Bearer {config.turso_token()}"},
        timeout=45.0,
    )
    resp.raise_for_status()
    data = resp.json()
    results = []
    for item in data.get("results", []):
        if item.get("type") != "ok":
            raise RuntimeError(f"turso error: {item}")
        results.append(item.get("response", {}).get("result", {}))
    return results


def pull() -> bool:
    """Restore the local database from the Turso snapshot. True if restored."""
    if not enabled():
        return False
    try:
        results = _run([("SELECT payload FROM army_snapshot WHERE id = 1", [])])
        rows = results[0].get("rows") or []
        if not rows:
            return False
        raw = base64.b64decode(rows[0][0]["value"])
        tmp = Path(str(db.DB_PATH) + ".pull")
        tmp.write_bytes(raw)
        conn = sqlite3.connect(tmp)
        conn.execute("SELECT COUNT(*) FROM agents").fetchone()
        conn.close()
        for ext in ("-wal", "-shm"):
            side = Path(str(db.DB_PATH) + ext)
            if side.exists():
                side.unlink()
        tmp.replace(db.DB_PATH)
        log.info("restored %s bytes from turso snapshot", len(raw))
        return True
    except Exception as exc:  # noqa: BLE001 - never block startup on this
        log.warning("turso pull failed: %s", exc)
        return False


def push() -> bool:
    """Upload the current database as a snapshot. True on success."""
    if not enabled() or not db.DB_PATH.exists():
        return False
    try:
        with db.connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        raw = db.DB_PATH.read_bytes()
        payload = base64.b64encode(raw).decode("ascii")
        _run([(SNAPSHOT_TABLE, []), (SNAPSHOT_UPSERT, [payload])])
        log.info("pushed %s bytes to turso snapshot", len(raw))
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("turso push failed: %s", exc)
        return False


def status() -> dict:
    return {
        "enabled": enabled(),
        "engine": "turso-snapshot" if enabled() else "local-sqlite",
        "db_path": str(db.DB_PATH),
        "db_bytes": db.DB_PATH.stat().st_size if db.DB_PATH.exists() else 0,
        "pending_push": _dirty,
    }


# ---- debounced background push -------------------------------------------
async def _pump() -> None:
    global _dirty
    while True:
        await asyncio.sleep(4)
        if not _dirty:
            return
        _dirty = False
        ok = await asyncio.to_thread(push)
        if not ok:
            log.warning("snapshot push failed; will retry on next write")


def mark_dirty() -> None:
    """Called after any write; coalesces bursts into one upload."""
    global _dirty, _pump_task
    if not enabled():
        return
    _dirty = True
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _pump_task is None or _pump_task.done():
        _pump_task = loop.create_task(_pump())


async def flush() -> bool:
    """Push immediately (used on shutdown)."""
    return await asyncio.to_thread(push)
