"""
The shown-memory log: one line each time windvane puts a stored memory in
front of the model.

Where it was shown (the session-start banner, a subagent's brief, the
pre-edit check, a rule's detector, a memory tool's answer), which memory,
in which session and when. Ids and times only, never the memory's text.
Whether a memory was used is not judged here: the session id and the time
find the moment in the transcript, so whoever reads the log decides that,
and can change how without collecting again. With it, a memory's worth can
be read from use instead of from when it was last read.

The log lives in the store as one JSON-lines file per month under
``shown/``. ``shown/started`` holds the time of the first line ever
written, so a reader can tell where a complete record begins. The folder
is kept under ``CAP_BYTES`` by dropping the oldest month. A failure costs
the line, never the hook.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

CAP_BYTES = 64 * 1024 * 1024
CHANNELS = ("banner", "brief", "pre_edit", "context", "detector", "tool")


def _folder() -> Path:
    from windvane.paths import get_windvane_storage_dir

    return get_windvane_storage_dir() / "shown"


def _origin(entry: dict) -> str:
    """rule, miner (the session miner wrote it) or capture (anything else:
    the person, the model, a live hook)."""
    if entry.get("category") == "rule":
        return "rule"
    return "miner" if entry.get("source") == "session_mining" else "capture"


def _as_dict(entry) -> dict:
    if isinstance(entry, dict):
        return entry
    if hasattr(entry, "id"):
        return {"id": entry.id, "category": getattr(entry, "category", ""), "source": getattr(entry, "source", None)}
    return {}


def _session() -> str:
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if sid:
        return sid
    try:
        from windvane.events import common

        return str(getattr(common, "_session_id", "") or "")
    except Exception:
        return ""


def _trim(folder: Path) -> None:
    months = sorted(folder.glob("*.jsonl"))
    total = sum(f.stat().st_size for f in months)
    while total > CAP_BYTES and len(months) > 1:
        oldest = months.pop(0)
        total -= oldest.stat().st_size
        oldest.unlink()


def log(channel: str, entries, project: str = "", session: str = "", call: str = "") -> None:
    """Append one line per entry that has an id. ``call`` is the Agent
    call's tool_use id when the memories went into a subagent's prompt."""
    try:
        from windvane.store import MemoryStore

        now = time.time()
        sid = session or _session()
        proj = MemoryStore._normalize_path(project) if project else ""
        rows = []
        for raw in entries or []:
            e = _as_dict(raw)
            if not e.get("id"):
                continue
            row = {"t": now, "session": sid, "channel": channel, "id": str(e["id"]), "origin": _origin(e), "project": proj}
            if call:
                row["call"] = call
            rows.append(json.dumps(row, separators=(",", ":")))
        if not rows:
            return
        folder = _folder()
        folder.mkdir(parents=True, exist_ok=True)
        started = folder / "started"
        if not started.exists():
            started.write_bytes(str(now).encode("ascii"))
        month = time.strftime("%Y-%m", time.localtime(now))
        with open(folder / f"{month}.jsonl", "ab") as f:
            f.write(("\n".join(rows) + "\n").encode("utf-8"))
        _trim(folder)
    except Exception:
        pass  # the log is a record, never a reason for a hook to fail


def main(argv=None) -> int:
    """``python -m windvane.shown CHANNEL --project P --session S --call C
    --entries JSON``: log entries a caller showed again from its own cache
    (the mod reuses a subagent brief for a minute)."""
    import argparse

    ap = argparse.ArgumentParser(prog="python -m windvane.shown")
    ap.add_argument("channel", choices=CHANNELS)
    ap.add_argument("--project", default="")
    ap.add_argument("--session", default="")
    ap.add_argument("--call", default="")
    ap.add_argument("--entries", default="[]", help="JSON list of {id, category, source}")
    args = ap.parse_args(argv)
    try:
        entries = json.loads(args.entries)
    except ValueError:
        return 1
    log(args.channel, entries if isinstance(entries, list) else [], args.project, args.session, args.call)
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
