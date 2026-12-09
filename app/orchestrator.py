"""Multi-Agent Orchestrator: Leader-first Triage, Handoff, Unified Memory, and Peer Review."""
import os
import re
from typing import Optional

from app import db, memory
from app.llm import chat as llm_chat, estimate_cost_usd
INTENT_RE = re.compile(r"(هحوّ?ل|بحوّ?ل|هسلّ?م|هسلم|هبعته|يتابع|يتولّ?ى|يسلّ?م)")

from app.textclean import (
    APPROVAL_RE,
    HANDOFF_RE,
    REMEMBER_RE,
    cites_hadith,
    clean_markers,
)


def _norm(name: str) -> str:
    return (name or "").strip().lstrip("@").strip().lower()


def _match_specialist(specialists: list, target: str):
    wanted = _norm(target)
    for spec in specialists:
        if _norm(spec["name"]) == wanted:
            return spec
    for spec in specialists:
        if wanted and (wanted in _norm(spec["name"]) or _norm(spec["name"]) in wanted):
            return spec
    return None


def _load_agent(conn, agent_id: Optional[int]) -> Optional[dict]:
    if agent_id is not None:
        row = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
    else:
        row = conn.execute("SELECT * FROM agents WHERE is_leader = 1").fetchone()
    if not row:
        return None
    d = dict(row)
    d["_api_key"] = row["api_key"]
    return d


def _specialist_roster(conn, exclude_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT id, name, role, provider, model FROM agents WHERE id != ? ORDER BY id",
        (exclude_id,),
    ).fetchall()
    return [dict(r) for r in rows]


async def run_turn(
    message: str,
    agent_id: Optional[int] = None,
    channel: str = "dashboard",
    session_id: Optional[int] = None,
    verify: bool = False,
) -> dict:
    """Execute one orchestrated turn with Unified Memory, Handoffs, and optional Peer Review."""
    with db.connect() as conn:
        agent = _load_agent(conn, agent_id)
        if not agent:
            raise ValueError("No agent / leader found")
        specialists = _specialist_roster(conn, agent["id"])
        conn.execute(
            "INSERT INTO logs (agent_id, session_id, channel, role, content) VALUES (?,?,?,?,?)",
            (agent["id"], session_id, channel, "user", message),
        )

    # 1. Inject Unified Memory + recent conversation context
    ctx = ""
    try:
        ctx = memory.build_context(agent["id"], message, session_id=session_id, limit=8)
    except Exception:
        ctx = ""

    base_sys = agent.get("system_prompt") or f"You are {agent['name']}, role: {agent['role']}."
    parts = [base_sys]
    if agent.get("personality"):
        parts.append(f"Personality: {agent['personality']}")
    if agent.get("is_leader") and specialists:
        roster = "\n".join(f"- @{s['name']}: {s['role']}" for s in specialists)
        parts.append(
            "الفريق المتاح:\n" + roster + "\n\n"
            "قواعد التحويل:\n"
            "- كل وكيل ماسك شغلانة واحدة بس، ومحدش فيهم بيعرف تفاصيل شغل التاني غير اللي مكتوب فوق.\n"
            "- أي سؤال عن تفاصيل أو حالة شغل وكيل معيّن (فيديو خلص ولا لأ، اترفع ولا لأ، فين وصلنا، "
            "إيه الخطوة الجاية): قول في سطر واحد إنك مش ماسك التفاصيل دي، وبعد كده حوّل.\n"
            "- التحويل مش بيحصل غير بالسطر بتاع HANDOFF. لو كتبت اسم الوكيل في الكلام من غير السطر، "
            "مفيش تحويل خالص والرد بيقف عندك.\n"
            "- ممنوع تسأله «تقصد إيه» وممنوع تخمّن. مش عارف = حوّل.\n"
            "- سؤال توضيحي واحد مسموح بس لو الطلب ناقص لدرجة إنك مش عارف تحوّله لأي وكيل.\n"
            "- لو هتحوّل، سطر HANDOFF لازم يكون في الرد. ولو مش هتحوّل، متقولش إنك هتحوّل.\n"
            "- الرد بالمصري، سطر أو اتنين، من غير مقدمات.\n\n"
            "شكل التحويل بالظبط، سطر لوحده في آخر ردك:\n"
            f"HANDOFF: @{specialists[0]['name']} | <المطلوب منه بالتفصيل>\n"
            "لحفظ معلومة في الذاكرة: [REMEMBER: <fact>]"
        )
    else:
        parts.append("To save an important fact to Unified Memory, include: [REMEMBER: <fact>]")
    parts.append(
        "قواعد صارمة على كل الوكلاء:\n"
        "- ممنوع تخترع حالة شغل. مفيش عندك أي معلومة عن فين وصل أي فيديو أو مشروع أو طلب إلا لو هي "
        "محفوظة في الذاكرة أو هو قالهالك بنفسه. لو مش عندك الحالة، قول في سطر: «مش عندي تحديث عن ده» "
        "واسأله هو وصل لفين.\n"
        "- ممنوع تتكلم عن «فريق» أو «مونتاج» أو أي تفاصيل إنتاج أو مواعيد مش موجودة عندك.\n"
        "- ممنوع تقول إن حاجة اترفعت أو اتنشرت إلا لو ده متسجل فعلاً."
    )
    if ctx:
        parts.append(ctx)

    agent_for_call = dict(agent)
    agent_for_call["system_prompt"] = "\n\n".join(parts)

    # 2. Primary LLM call (with automatic Quota Relay inside llm_chat)
    result = await llm_chat(
        agent_for_call,
        [{"role": "user", "content": message}],
        custom_base_url=os.getenv("CUSTOM_BASE_URL", ""),
    )
    reply_text = result["content"]
    total_tokens = result.get("tokens", 0)
    cost_usd = result.get("cost_usd", estimate_cost_usd(result["provider"], result["model"], total_tokens))

    # 3. Auto-save [REMEMBER: ...] facts into Unified Memory
    saved_memories = []
    for fact in REMEMBER_RE.findall(reply_text):
        fact_clean = fact.strip()
        if fact_clean:
            m = memory.add_memory(
                content=fact_clean,
                scope="global",
                agent_id=agent["id"],
                category="auto",
                tags=f"agent:{agent['name'].lower()}",
                importance=2,
            )
            saved_memories.append(m)

    # 4. Execute HANDOFF: @AgentName | <subtask> directives (chain / fan-out)
    directives = HANDOFF_RE.findall(reply_text)
    if not directives:
        # The leader sometimes announces a handoff in prose and forgets the line.
        # If it names a specialist and says it is handing over, do the handoff for it.
        if INTENT_RE.search(reply_text):
            for spec in specialists:
                if spec["name"] in reply_text:
                    directives = [(spec["name"], message)]
                    break

    handoffs = []
    for target_name, subtask in directives:
        spec = _match_specialist(specialists, target_name)
        if not spec:
            continue
        with db.connect() as conn:
            cur = conn.execute(
                "INSERT INTO tasks (title, description, status, assignee_agent_id) VALUES (?,?,?,?)",
                (subtask.strip()[:120], f"Delegated by {agent['name']}", "working", spec["id"]),
            )
            task_id = cur.lastrowid
            spec_full = _load_agent(conn, spec["id"])
        spec_res = await llm_chat(
            spec_full,
            [{"role": "user", "content": subtask.strip()}],
            custom_base_url=os.getenv("CUSTOM_BASE_URL", ""),
        )
        with db.connect() as conn:
            conn.execute("UPDATE tasks SET status='done' WHERE id=?", (task_id,))
            conn.execute(
                "INSERT INTO logs (agent_id, session_id, channel, role, content) VALUES (?,?,?,?,?)",
                (spec["id"], session_id, channel, "assistant", spec_res["content"]),
            )
            conn.execute(
                "INSERT INTO usage (agent_id, provider, model, tokens, cost_usd) VALUES (?,?,?,?,?)",
                (spec["id"], spec_res["provider"], spec_res["model"], spec_res.get("tokens", 0), spec_res.get("cost_usd", 0.0)),
            )
        handoffs.append(
            {"agent": spec["name"], "task_id": task_id, "reply": clean_markers(spec_res["content"])}
        )

    # 4.5 Any [APPROVAL: ...] marker becomes a pending approval the commander decides on.
    approvals = []
    for title in APPROVAL_RE.findall(reply_text):
        clean = title.strip()
        if not clean:
            continue
        with db.connect() as conn:
            cur = conn.execute(
                "INSERT INTO approvals (title, description, agent_id) VALUES (?,?,?)",
                (clean[:180], f"طلب موافقة من {agent['name']} على النشر", agent["id"]),
            )
            approvals.append({"id": cur.lastrowid, "title": clean[:180]})
    reply_text = clean_markers(reply_text)

    # 4.6 Hadith guard for the ترتيل agent: nothing quoted without a verified list.
    if "ترتيل" in (agent.get("name") or ""):
        # Only a real citation counts. «ترتيل» in guillemets is a channel name, and asking
        # him for the hadith text is not quoting one.
        quoted = cites_hadith(reply_text)
        with db.connect() as conn:
            verified = conn.execute(
                "SELECT COUNT(*) FROM memory_items WHERE category='hadith_verified'"
            ).fetchone()[0]
        if quoted and verified == 0:
            reply_text += (
                "\n\n⚠️ تنبيه: الرد فيه حديث مش موثق عندي. القاعدة مش بتسمح بنشر حديث من غير "
                "قائمة موثقة، فده مسودة للمراجعة بس — ابعتلي نص الحديث ورقمه وأنا أثبته في القائمة."
            )
            with db.connect() as conn:
                cur = conn.execute(
                    "INSERT INTO approvals (title, description, agent_id) VALUES (?,?,?)",
                    ("مراجعة حديث قبل النشر", "الرد فيه حديث مش موجود في قائمة الأحاديث الموثقة", agent["id"]),
                )
                approvals.append({"id": cur.lastrowid, "title": "مراجعة حديث قبل النشر"})

    # 5. Optional Cross-Model Peer Verification
    verification = None
    if verify and specialists:
        reviewer_meta = specialists[0]
        with db.connect() as conn:
            reviewer = _load_agent(conn, reviewer_meta["id"])
        rev_prompt = (
            f"Review the following response from {agent['name']} for accuracy, clarity, and safety. "
            f"Reply briefly with APPROVED or concrete corrections:\n\n{reply_text}"
        )
        rev_res = await llm_chat(
            reviewer,
            [{"role": "user", "content": rev_prompt}],
            custom_base_url=os.getenv("CUSTOM_BASE_URL", ""),
        )
        verification = {
            "reviewer": reviewer["name"],
            "provider": rev_res["provider"],
            "model": rev_res["model"],
            "notes": rev_res["content"],
        }

    # 6. Persist primary reply & usage
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO logs (agent_id, session_id, channel, role, content) VALUES (?,?,?,?,?)",
            (agent["id"], session_id, channel, "assistant", reply_text),
        )
        conn.execute(
            "INSERT INTO usage (agent_id, provider, model, tokens, cost_usd) VALUES (?,?,?,?,?)",
            (agent["id"], result["provider"], result["model"], total_tokens, cost_usd),
        )
        row = conn.execute("SELECT * FROM agents WHERE id = ?", (agent["id"],)).fetchone()

    return {
        "agent": db.row_to_dict(row),
        "reply": reply_text,
        "provider": result["provider"],
        "model": result["model"],
        "tokens": total_tokens,
        "cost_usd": cost_usd,
        "failover_used": result.get("failover_used", False),
        "handoffs": handoffs,
        "approvals": approvals,
        "saved_memories": saved_memories,
        "verification": verification,
    }
