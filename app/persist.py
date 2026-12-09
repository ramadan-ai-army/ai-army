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
    "id INTEGER PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT, seq INTEGER NOT NULL DEFAULT 0)"
)
SNAPSHOT_INSERT = (
    "INSERT INTO army_snapshot (id, payload, updated_at, seq) VALUES (1, ?, datetime('now'), 1) "
    "ON CONFLICT(id) DO NOTHING"
)
# Compare-and-set: only the writer that saw sequence N may publish N+1. A stale instance
# that boots from an old snapshot can no longer overwrite newer data.
SNAPSHOT_CAS = (
    "UPDATE army_snapshot SET payload = ?, updated_at = datetime('now'), seq = seq + 1 "
    "WHERE id = 1 AND seq = ?"
)

_dirty = False
_pump_task = None

# What the last pull told us. "failed" is the important one: if we could not read the
# snapshot we must never push over it, or a fresh local database replaces live data.
_state = "unknown"          # unknown | empty | ok | failed | blocked
_seq = 0
_saved_at = ""
_last_error = ""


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


def pull() -> dict:
    """Restore the local database from the Turso snapshot.

    Returns {status, seq, saved_at, bytes, error}. Status is "ok" (restored),
    "empty" (no snapshot yet, safe to publish a first one) or "failed" (the snapshot
    could not be read; publishing is blocked so live data cannot be clobbered).
    """
    global _state, _seq, _saved_at, _last_error
    if not enabled():
        _state = "empty"
        return {"status": "disabled", "seq": 0, "saved_at": "", "bytes": 0}
    try:
        # Older snapshots were created without the sequence column.
        try:
            _run([("ALTER TABLE army_snapshot ADD COLUMN seq INTEGER NOT NULL DEFAULT 0", [])])
        except Exception:  # noqa: BLE001 - already there
            pass
        _run([(SNAPSHOT_TABLE, [])])
        results = _run([("SELECT payload, COALESCE(seq, 0), COALESCE(updated_at, '') "
                         "FROM army_snapshot WHERE id = 1", [])])
        # _run returns one result per statement, in order; the trailing close() has none.
        rows = results[0].get("rows") or []
        if not rows:
            _state, _seq, _saved_at = "empty", 0, ""
            log.info("turso snapshot: empty, this instance will publish the first one")
            return {"status": "empty", "seq": 0, "saved_at": "", "bytes": 0}
        raw = base64.b64decode(rows[0][0]["value"])
        seq = int(rows[0][1]["value"] or 0)
        saved_at = rows[0][2]["value"] or ""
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
        _state, _seq, _saved_at, _last_error = "ok", seq, saved_at, ""
        log.info("restored %s bytes from turso snapshot (seq=%s, saved %s)", len(raw), seq, saved_at)
        return {"status": "ok", "seq": seq, "saved_at": saved_at, "bytes": len(raw)}
    except Exception as exc:  # noqa: BLE001 - never block startup on this
        _state, _last_error = "failed", str(exc)[:300]
        log.error("turso pull FAILED (%s): publishing is blocked so the stored snapshot is kept", exc)
        return {"status": "failed", "seq": _seq, "saved_at": _saved_at, "bytes": 0, "error": _last_error}


def push() -> bool:
    """Publish the local database as the snapshot. True on success.

    Refused outright when the last pull failed: an unreadable snapshot is still the
    only copy of the user's data, and a fresh local database must never replace it.
    """
    global _state, _seq, _last_error
    if not enabled() or not db.DB_PATH.exists():
        return False
    if _state == "failed":
        log.error("turso push refused: the last pull failed (%s); keeping the stored snapshot", _last_error)
        return False
    if _state == "blocked":
        log.error("turso push refused: this instance no longer owns the snapshot (%s)", _last_error)
        return False
    try:
        with db.connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        raw = db.DB_PATH.read_bytes()
        payload = base64.b64encode(raw).decode("ascii")
        _run([(SNAPSHOT_TABLE, [])])
        if _state == "empty":
            _run([(SNAPSHOT_INSERT, [payload])])
            _state, _seq = "ok", 1
            log.info("published first snapshot (%s bytes)", len(raw))
            return True
        results = _run([(SNAPSHOT_CAS, [payload, str(_seq)])])
        changed = int(results[0].get("affected_row_count") or 0)
        if changed == 0:
            _state = "blocked"
            _last_error = f"snapshot moved past seq {_seq}"
            log.error("turso push refused: another instance published a newer snapshot; reloading is needed")
            return False
        _seq += 1
        log.info("pushed %s bytes to turso snapshot (seq=%s)", len(raw), _seq)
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
        "snapshot_state": _state,
        "snapshot_seq": _seq,
        "snapshot_saved_at": _saved_at,
        "snapshot_error": _last_error,
    }


# ---- debounced background push -------------------------------------------
async def _pump() -> None:
    global _dirty
    while True:
        # Short debounce: a redeploy can kill the container without a graceful
        # shutdown, so waiting long after a write is how data gets lost.
        await asyncio.sleep(1)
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
    """Push immediately. Runs on shutdown so a restart never loses the last writes."""
    return await asyncio.to_thread(push)
