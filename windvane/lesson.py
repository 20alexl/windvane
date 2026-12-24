"""Does a stored mistake teach anything?

Hooks and the session miner write mistakes on their own. A bare error
("KeyError: 'symbol'") says nothing to the next edit, and the line mined as
its fix is often just what the conversation said next. A machine-written
mistake counts as a lesson only when it carries a fix that names something
from the error. Mistakes a person or the model logged always count.
"""

from __future__ import annotations

import re

MACHINE_SOURCES = frozenset({"auto-detected", "session_mining"})

# The advice the failure hook attaches to an error class, whatever happened.
_CANNED = (
    "check argument types and return values",
    "check object type and available attributes",
    "check syntax before running",
    "check file permissions or run with",
    "ensure the required service is running",
    "install missing module",
)
_FIX = re.compile(r"\s+(?:-|—)\s+Fix:\s+")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
# Words an error message holds whatever it is about.
_COMMON = frozenset(
    """the and for not but got has have was with this that from into module object attribute attributes argument
    arguments missing required positional keyword unexpected expected invalid literal base name names import
    cannot can file files directory such type types value values error index list range out none null nil
    undefined string number int str float bool dict tuple function call called exactly unknown property
    properties read reading line syntax already been declared unsupported operand""".split()
)


def _words(text: str) -> "set[str]":
    out: set[str] = set()
    for w in _WORD.findall(text or ""):
        low = w.lower()
        if low not in _COMMON and not low.endswith(("error", "exception")):
            out.add(low)
    return out


def fix_fits(error: str, fix: str) -> bool:
    """Does the fix name something the error names?"""
    low = " ".join((fix or "").split()).lower()
    if not low or low.startswith(_CANNED):
        return False
    return bool(_words(error) & _words(fix))


def teaches(entry: dict) -> bool:
    """False only for a machine-written mistake with no fitting fix."""
    if entry.get("category", "mistake") != "mistake" or (entry.get("source") or "") not in MACHINE_SOURCES:
        return True
    text = str(entry.get("content") or "")
    parts = _FIX.split(text[9:] if text.startswith("MISTAKE: ") else text, maxsplit=1)
    return len(parts) == 2 and fix_fits(parts[0], parts[1])
