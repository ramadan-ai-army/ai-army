"""Marker parsing and reply cleanup, kept free of app imports so it is easy to test."""
import re

HANDOFF_RE = re.compile(r"HANDOFF:\s*@?([^|\n]+?)\s*\|\s*(.+)", re.IGNORECASE)
REMEMBER_RE = re.compile(r"\[REMEMBER:\s*(.+?)\]", re.IGNORECASE)
APPROVAL_RE = re.compile(r"\[APPROVAL:\s*(.+?)\]", re.IGNORECASE)

# A fence the model left behind after its marker was stripped out.
EMPTY_FENCE_RE = re.compile(r"```[A-Za-z]*\s*```")

# A real hadith citation: a named source, or a source word followed by a number.
# Plain guillemets are NOT a citation: «ترتيل» is a channel name, not a hadith.
HADITH_CITE_RE = re.compile(
    r"(?:صحيح\s*(?:مسلم|البخاري)|سنن\s*(?:أبي\s*داود|الترمذي|النسائي|ابن\s*ماجه)|مسند\s*أحمد|رواه\s+\S+)"
    r"|(?:حديث|صحيح|سنن|رواه|الحديث\s*رقم)\s*[^\n]{0,30}?\d{1,4}"
)


def clean_markers(text: str) -> str:
    """Remove agent markers and the empty leftovers they leave in the visible reply."""
    text = APPROVAL_RE.sub("", text or "")
    text = REMEMBER_RE.sub("", text)
    text = HANDOFF_RE.sub("", text)
    text = EMPTY_FENCE_RE.sub("", text)
    # Leftovers from a marker the model wrapped in markdown emphasis: ****, ** **, a lone *
    text = re.sub(r"\*{3,}", "", text)
    text = re.sub(r"\*\*[ \t]*\*\*", "", text)
    text = re.sub(r"(?m)^[ \t]*\*+[ \t]*$", "", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def cites_hadith(text: str) -> bool:
    """True only when the reply actually cites a hadith or its number."""
    return bool(HADITH_CITE_RE.search(text or ""))
