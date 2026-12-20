"""Recognize recent Codex hook retries across processes and same-turn updates."""

import hashlib


def new_message(facts: dict, kind: str, turn: str, text: str) -> bool:
    """A steer or a second Stop can reuse the turn ID. Keep only fingerprints
    of the redacted messages, so a late retry cannot replace newer text."""
    if not turn:
        return True
    stamp = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    seen = facts.setdefault(f"{kind}_seen", [])
    if [turn, stamp] in seen:
        return False
    if facts.get(f"{kind}_turn") != turn and any(previous == turn for previous, _ in seen):
        return False  # A late revision of a turn already superseded.
    seen.append([turn, stamp])
    del seen[:-64]
    return True
