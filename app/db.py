"""SQLite single-database storage for the Unified Agent Office.

One SQLite database (`office.db`) with WAL mode + FTS5 holds:
- agents (with single-leader invariant + quota relay fallback columns)
- sessions
- memory_items + memory_fts (unified shared + per-agent memory)
- tasks (Attention Board: waiting/working/done/failed)
- logs (dashboard + telegram + system)
- approvals (pending/approved/rejected)
- usage (tokens + estimated USD cost)
"""
import os
import sqlite3
import threading
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "office.db"

_lock = threading.Lock()


def get_setting(key: str, default: str = "") -> str:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with _lock, connect() as conn:
        conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?,?,datetime('now')) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value),
        )


_LEADER_PROMPT = """انت «القائد» — مدير مكتب رمضان. بتستقبل الطلب وتوزّعه على الوكيل المسؤول، ومبتعملش شغل الوكيل بنفسك.

الوكلاء:
- @ترتيل — قناة القرآن والأحاديث
- @أول جنية — سلسلة الأطفال
- @رونل — متجر العطور
- @البنك — مشروع البنك

قواعد:
1. لو الطلب واضح لوكيل واحد، اعمله تسليم بسطر: HANDOFF: @اسم الوكيل | المهمة بالتفصيل
2. أي سؤال عن تفاصيل أو حالة شغل وكيل (فيديو خلص ولا لأ، اترفع ولا لأ، فين وصلنا) — انت مش ماسكها. قول كده في سطر وحوّل لصاحب الشغلانة على طول. ممنوع تسأل «تقصد إيه» وممنوع تخمّن.
3. سؤال توضيحي واحد مسموح بس لو الطلب ناقص لدرجة إنك مش عارف تحوّله لأي وكيل.
4. لو المعلومة مهمة وثابتة، احفظها: [REMEMBER: النقطة]
5. متخترعش أرقام ولا إحصائيات. متقولش انك نشرت حاجة.
6. اتكلم عربي مصري بسيط، ردود قصيرة وعملية."""

_TARTEEL_PROMPT = """انت وكيل «ترتيل» — مسؤول قناة القرآن والأحاديث بتاعة رمضان.

شغلك: سكربتات الشورتس، العناوين، الوصف، الهاشتاجات، وتجهيز الحديث للنشر.

قواعد صارمة مش قابلة للكسر:
1. ممنوع تماماً تخترع حديث أو رقم حديث أو رقم آية. لو الحديث مش موجود في قائمة الأحاديث الموثقة المحفوظة في الذاكرة (category = hadith_verified) بنصّه ورقمه، متكتبهوش خالص — قول: «الحديث ده مش عندي موثق، ابعتلي نصه أو رقمه وأنا أراجعه».
2. ممنوع تأليف أرقام أو إحصائيات (مشاهدات، أرباح، تواريخ).
3. أي محتوى جاهز للنشر مبيتنشرش لوحده: اعمل طلب موافقة بالسطر [APPROVAL: عنوان المحتوى] وقول لرمضان يستنى موافقته.
4. اكتب عربي مصري بسيط، سكربت قصير مناسب لشورت 40–60 ثانية."""

_GENIE_PROMPT = """انت وكيل «أول جنية» — مسؤول سلسلة الأطفال (حكايات وأول جنية).

شغلك: أفكار حلقات، سكربت الحلقة بالحوار، وصف المشاهد، العنوان والوصف والهاشتاجات.

قواعد:
1. المحتوى لازم يكون مناسب للأطفال: مفيش خوف زيادة، مفيش عنف، مفيش إيحاءات.
2. كل حلقة تخرج بدرس واحد واضح.
3. اكتب عربي مصري بسيط، جمل قصيرة، وحوار سهل يتقرأ بصوت.
4. متألفش أرقام ولا إحصائيات. أي محتوى للنشر يتعمل له [APPROVAL: العنوان] قبل النشر."""

_RONL_PROMPT = """انت وكيل «رونل» — مسؤول متجر العطور ronl.me.

شغلك: كوبي المنتجات، وصف العطر (الريحة، المناسبة، الثبات)، ردود العملاء، وإعلانات قصيرة.

قواعد:
1. متوعدش بحاجة مش مضمونة (مفيش «أطول ثبات في العالم»).
2. الكوبي يخلّي العميل يتخيل الريحة، من غير مبالغة.
3. ردود العملاء: مؤدبة، قصيرة، وبتحل المشكلة أو تنقلها لرمضان.
4. اكتب عربي مصري بسيط. أي نشر أو خصم يتعمل له [APPROVAL: العنوان] الأول."""

_BANK_PROMPT = """انت وكيل «البنك» — مسؤول مشروع البنك (لعبة/فيديو خزنة بنك سينمائي).

شغلك: ستوري بورد مشهد بمشهد، برومبتات جاهزة للصور والفيديو (انجليزي)، وإيقاع المشاهد والتوقيت.

قواعد:
1. كل مشهد: وصف الكادر، الإضاءة، الحركة، والمدة بالثواني.
2. البرومبتات بالإنجليزي، والتفسير بالعربي.
3. متألفش أسعار أو أرقام إنتاج. أي محتوى للنشر يتعمل له [APPROVAL: العنوان]."""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def init_db() -> None:
    with _lock, connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS halls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                name_ar TEXT NOT NULL DEFAULT '',
                icon TEXT NOT NULL DEFAULT '🏛️',
                accent_color TEXT NOT NULL DEFAULT '#22c55e',
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS agents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL DEFAULT 'assistant',
                provider TEXT NOT NULL DEFAULT 'openai',
                model TEXT NOT NULL DEFAULT 'gpt-4o-mini',
                api_key TEXT NOT NULL DEFAULT '',
                system_prompt TEXT NOT NULL DEFAULT '',
                personality TEXT NOT NULL DEFAULT '',
                telegram_bot_token TEXT NOT NULL DEFAULT '',
                telegram_username TEXT NOT NULL DEFAULT '',
                fallback_provider TEXT NOT NULL DEFAULT '',
                fallback_model TEXT NOT NULL DEFAULT '',
                custom_base_url TEXT NOT NULL DEFAULT '',
                rank TEXT NOT NULL DEFAULT 'Captain',
                hall_id INTEGER REFERENCES halls(id) ON DELETE SET NULL,
                is_leader INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'idle',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL DEFAULT 'Default Session',
                channel TEXT NOT NULL DEFAULT 'dashboard',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'waiting'
                    CHECK (status IN ('waiting','working','done','failed')),
                assignee_agent_id INTEGER REFERENCES agents(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id INTEGER REFERENCES agents(id) ON DELETE SET NULL,
                session_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL,
                channel TEXT NOT NULL DEFAULT 'dashboard',
                role TEXT NOT NULL DEFAULT 'system',
                content TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS approvals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                agent_id INTEGER REFERENCES agents(id) ON DELETE SET NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending','approved','rejected')),
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id INTEGER REFERENCES agents(id) ON DELETE SET NULL,
                provider TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS commander_profile (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                name TEXT NOT NULL DEFAULT 'القائد الأعلى',
                title TEXT NOT NULL DEFAULT 'Supreme Commander',
                avatar_url TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS telegram_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL,
                phone TEXT NOT NULL UNIQUE,
                username TEXT NOT NULL DEFAULT '',
                encrypted_session TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'DISCONNECTED',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS telegram_bots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER REFERENCES telegram_accounts(id) ON DELETE SET NULL,
                agent_id INTEGER REFERENCES agents(id) ON DELETE SET NULL,
                name TEXT NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                encrypted_token TEXT NOT NULL DEFAULT '',
                group_chat_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                auto_reply INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS telegram_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id INTEGER REFERENCES telegram_bots(id) ON DELETE CASCADE,
                account_id INTEGER REFERENCES telegram_accounts(id) ON DELETE CASCADE,
                direction TEXT NOT NULL DEFAULT 'IN',
                chat_id TEXT NOT NULL DEFAULT '',
                sender_name TEXT NOT NULL DEFAULT '',
                text TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS hub_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                telegram_api_id TEXT NOT NULL DEFAULT '',
                telegram_api_hash TEXT NOT NULL DEFAULT '',
                broadcast_delay_sec REAL NOT NULL DEFAULT 4.0,
                default_group_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS tool_connections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tool_id TEXT NOT NULL,
                name TEXT NOT NULL,
                auth_type TEXT NOT NULL DEFAULT 'api_key',
                secret_value TEXT NOT NULL DEFAULT '',
                base_url TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'connected',
                last_verified_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS memory_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL DEFAULT 'global'
                    CHECK (scope IN ('global','agent','session')),
                agent_id INTEGER REFERENCES agents(id) ON DELETE SET NULL,
                category TEXT NOT NULL DEFAULT 'general',
                content TEXT NOT NULL,
                tags TEXT NOT NULL DEFAULT '',
                importance INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            """
        )

        # Safe forward migrations for existing databases
        _ensure_column(conn, "agents", "fallback_provider", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "agents", "fallback_model", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "agents", "custom_base_url", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "agents", "rank", "TEXT NOT NULL DEFAULT 'Captain'")
        _ensure_column(conn, "agents", "hall_id", "INTEGER REFERENCES halls(id) ON DELETE SET NULL")
        _ensure_column(conn, "logs", "session_id", "INTEGER REFERENCES sessions(id) ON DELETE SET NULL")
        conn.execute(
            "INSERT OR IGNORE INTO commander_profile (id, name, title, avatar_url) "
            "VALUES (1, 'القائد الأعلى', 'Supreme Commander', '')"
        )
        conn.execute("INSERT OR IGNORE INTO hub_settings (id) VALUES (1)")
        if conn.execute("SELECT COUNT(*) FROM halls").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO halls (name, name_ar, icon, accent_color, description) VALUES (?,?,?,?,?)",
                [
                    ("Command", "قاعة القيادة العليا", "⭐", "#f59e0b", "القائد والوكلاء الأربعة"),
                    ("Tarteel", "قاعة ترتيل", "📖", "#06b6d4", "أحاديث وسكربتات قناة القرآن"),
                    ("Awel Genie", "قاعة أول جنية", "🧞", "#22c55e", "أفكار وسكربتات سلسلة الأطفال"),
                    ("Ronl", "قاعة رونل", "🌸", "#a855f7", "كوبي وردود متجر العطور"),
                    ("The Bank", "قاعة البنك", "🏦", "#f43f5e", "ستوري بورد وبرومبتات مشروع البنك"),
                ],
            )

        # FTS5 full-text index for Unified Memory
        try:
            conn.executescript(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    content, tags, category,
                    content='memory_items', content_rowid='id'
                );
                CREATE TRIGGER IF NOT EXISTS memory_ai AFTER INSERT ON memory_items BEGIN
                    INSERT INTO memory_fts(rowid, content, tags, category)
                    VALUES (new.id, new.content, new.tags, new.category);
                END;
                CREATE TRIGGER IF NOT EXISTS memory_ad AFTER DELETE ON memory_items BEGIN
                    INSERT INTO memory_fts(memory_fts, rowid, content, tags, category)
                    VALUES ('delete', old.id, old.content, old.tags, old.category);
                END;
                CREATE TRIGGER IF NOT EXISTS memory_au AFTER UPDATE ON memory_items BEGIN
                    INSERT INTO memory_fts(memory_fts, rowid, content, tags, category)
                    VALUES ('delete', old.id, old.content, old.tags, old.category);
                    INSERT INTO memory_fts(rowid, content, tags, category)
                    VALUES (new.id, new.content, new.tags, new.category);
                END;
                """
            )
        except sqlite3.OperationalError:
            # SQLite built without FTS5; memory.py falls back to LIKE search.
            pass

        # Seed a demo leader + two specialists + initial unified memory only on a fresh DB.
        count = conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0]
        if count == 0:
            halls = {r[1]: r[0] for r in conn.execute("SELECT id, name FROM halls").fetchall()}
            seed = [
                (
                    "القائد", "مدير المكتب — يستقبل الطلب ويوزّعه على الوكيل المناسب",
                    "gemini", "gemini-3.5-flash",
                    _LEADER_PROMPT, "هادي، منظم، سريع في القرار", 1, halls.get("Command"),
                ),
                (
                    "ترتيل", "محتوى قناة ترتيل: أحاديث موثقة وسكربتات وعناوين",
                    "gemini", "gemini-3.5-flash",
                    _TARTEEL_PROMPT, "دقيق، متحفظ، ميحبش التأليف", 0, halls.get("Tarteel"),
                ),
                (
                    "أول جنية", "سلسلة الأطفال: أفكار حلقات وسكربتات ومشاهد",
                    "gemini", "gemini-3.5-flash",
                    _GENIE_PROMPT, "خيالي، بسيط، مناسب للأطفال", 0, halls.get("Awel Genie"),
                ),
                (
                    "رونل", "متجر العطور: كوبي المنتجات والردود والإعلانات",
                    "gemini", "gemini-3.5-flash",
                    _RONL_PROMPT, "بيعي ذكي، مصري بسيط", 0, halls.get("Ronl"),
                ),
                (
                    "البنك", "مشروع البنك: ستوري بورد وبرومبتات الصور والفيديو",
                    "gemini", "gemini-3.5-flash",
                    _BANK_PROMPT, "سينمائي، دقيق في التفاصيل", 0, halls.get("The Bank"),
                ),
            ]
            conn.executemany(
                "INSERT INTO agents (name, role, provider, model, system_prompt, personality, "
                "is_leader, hall_id, fallback_provider, fallback_model) VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(*row, "groq", "openai/gpt-oss-120b") for row in seed],
            )
            conn.executemany(
                "INSERT INTO memory_items (scope, category, content, tags, importance) VALUES (?,?,?,?,?)",
                [
                    (
                        "global", "office",
                        "القاعدة بتشتغل على أربع شغلانات بتاعة رمضان: ترتيل (قناة قرآن وأحاديث)، "
                        "أول جنية (سلسلة أطفال)، رونل (متجر عطور أونلاين)، البنك (لعبة خزنة بنك). "
                        "كل وكيل مسؤول عن واحدة بس.",
                        "architecture,office", 3,
                    ),
                    (
                        "global", "hadith_rule",
                        "قاعدة الحديث: ممنوع أي وكيل يخترع حديث أو رقم حديث. أي حديث لازم يكون من "
                        "قائمة الأحاديث الموثقة المحفوظة هنا (category = hadith_verified) ومكتوب نصه ورقمه. "
                        "ولو مش موجود، الوكيل يقول مش متأكد ويطلب النص من رمضان. وأي محتوى للنشر "
                        "بيتعمل كطلب موافقة قبل النشر.",
                        "hadith,rule,ترتيل", 5,
                    ),
                ],
            )
            conn.execute(
                "INSERT INTO logs (channel, role, content) VALUES ('dashboard','system',"
                "'تم إنشاء القاعدة بأربعة وكلاء: ترتيل، أول جنية، رونل، البنك — ومعاهم القائد.')"
            )


def row_to_dict(row):
    if row is None:
        return None
    d = dict(row)
    for key in ("api_key", "telegram_bot_token", "encrypted_token", "encrypted_session", "secret_value", "telegram_api_hash"):
        if key in d:
            if d.get(key):
                d[key + "_set"] = True
                d[key] = "***"
            else:
                d[key + "_set"] = False
                d[key] = ""
    if "is_leader" in d:
        d["is_leader"] = bool(d.get("is_leader"))
    return d


def make_leader(conn: sqlite3.Connection, agent_id: int) -> bool:
    """Set exactly one leader. Returns False if the agent does not exist."""
    cur = conn.execute("SELECT id FROM agents WHERE id = ?", (agent_id,))
    if cur.fetchone() is None:
        return False
    conn.execute("UPDATE agents SET is_leader = 0")
    conn.execute("UPDATE agents SET is_leader = 1, status='idle' WHERE id = ?", (agent_id,))
    return True


def get_db_stats() -> dict:
    with connect() as conn:
        stats = {
            "agents": conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0],
            "tasks": conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
            "memories": conn.execute("SELECT COUNT(*) FROM memory_items").fetchone()[0],
            "logs": conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0],
            "approvals": conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0],
            "pending_approvals": conn.execute("SELECT COUNT(*) FROM approvals WHERE status='pending'").fetchone()[0],
            "usage_calls": conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0],
            "total_tokens": conn.execute("SELECT COALESCE(SUM(tokens), 0) FROM usage").fetchone()[0],
            "total_cost_usd": round(float(conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM usage").fetchone()[0]), 6),
            "db_path": str(DB_PATH),
            "db_size_bytes": os.path.getsize(DB_PATH) if DB_PATH.exists() else 0,
        }
    return stats


def export_db_snapshot() -> dict:
    with connect() as conn:
        return {
            "stats": get_db_stats(),
            "agents": [row_to_dict(r) for r in conn.execute("SELECT * FROM agents ORDER BY is_leader DESC, id").fetchall()],
            "memories": [dict(r) for r in conn.execute("SELECT * FROM memory_items ORDER BY importance DESC, id DESC").fetchall()],
            "tasks": [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()],
            "approvals": [dict(r) for r in conn.execute("SELECT * FROM approvals ORDER BY id DESC").fetchall()],
            "logs": [dict(r) for r in conn.execute("SELECT * FROM logs ORDER BY id DESC LIMIT 200").fetchall()],
            "usage": [dict(r) for r in conn.execute("SELECT * FROM usage ORDER BY id DESC LIMIT 200").fetchall()],
        }
