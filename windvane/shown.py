"""
The shown-memory log: one line each time windvane puts a stored memory in
front of the model.

Where it was shown (the session-start banner, a subagent's brief, the
pre-edit check, a rule's detector, a memory tool's answer), which memory,
its place in what was shown, in which session and when. Ids and times
only, never the memory's text. Whether a memory was used is not judged
here: the session id and the time find the moment in the transcript, so
whoever reads the log decides that, and can change how without collecting
again. With it, a memory's worth can be read from use instead of from when
it was last read.

Beside the showings the same files hold outcome lines: something that
happened to a memory afterwards, with an ``outcome`` field in place of
``channel``. ``file_touched``: a file the memory names was edited later in
a session that was shown it. ``recurred``: the same mistake was written
again. ``dismissed``: the memory was acknowledged, deleted or archived
through the memory tool. Two more follow from the showings themselves: a
later ``tool`` line for the same id is a recall, and a ``detector`` line is
a rule's detector matching a call.

The log lives in the store as one JSON-lines file per month under
``shown/``. ``shown/started`` holds the time of the first line ever
written, so a reader can tell where a complete record begins. The folder
is kept under ``CAP_BYTES`` by dropping the oldest month; ``shown/live/``
holds each recent session's shown ids and their files for a few days. A
failure costs the line, never the hook.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

CAP_BYTES = 64 * 1024 * 1024
CHANNELS = ("banner", "brief", "pre_edit", "context", "detector", "tool")
OUTCOMES = ("file_touched", "recurred", "dismissed")
LIVE_DAYS = 3  # how long a session's list of shown memories is kept


def _folder() -> Path:
    from windvane.paths import get_windvane_storage_dir

    return get_windvane_storage_dir() / "shown"


def _norm(project: str) -> str:
    from windvane.store import MemoryStore

    return MemoryStore._normalize_path(project) if project else ""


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
        return {
            "id": entry.id,
            "category": getattr(entry, "category", ""),
            "source": getattr(entry, "source", None),
            "related_files": list(getattr(entry, "related_files", None) or []),
        }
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
    cutoff = time.time() - LIVE_DAYS * 86400
    for f in (folder / "live").glob("*"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass
    months = sorted(folder.glob("*.jsonl"))
    total = sum(f.stat().st_size for f in months)
    while total > CAP_BYTES and len(months) > 1:
        oldest = months.pop(0)
        total -= oldest.stat().st_size
        oldest.unlink()


def _append(rows: list, now: float) -> Path:
    folder = _folder()
    folder.mkdir(parents=True, exist_ok=True)
    started = folder / "started"
    if not started.exists():
        started.write_bytes(str(now).encode("ascii"))
    month = time.strftime("%Y-%m", time.localtime(now))
    text = "\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n"
    with open(folder / f"{month}.jsonl", "ab") as f:
        f.write(text.encode("utf-8"))
    return folder


def _live(folder: Path, sid: str, suffix: str) -> Path:
    safe = "".join(c for c in sid if c.isalnum() or c in "-_")[:80]
    return folder / "live" / f"{safe}.{suffix}"


def log(channel: str, entries, project: str = "", session: str = "", call: str = "") -> None:
    """Append one line per entry that has an id. ``rank`` is its place in
    what was shown, from 1; ``score`` rides along when the caller scored it.
    ``call`` is the Agent call's tool_use id when the memories went into a
    subagent's prompt."""
    try:
        now = time.time()
        sid = session or _session()
        proj = _norm(project)
        rows, files = [], []
        for raw in entries or []:
            e = _as_dict(raw)
            if not e.get("id"):
                continue
            row = {"t": now, "session": sid, "channel": channel, "id": str(e["id"]), "origin": _origin(e), "project": proj}
            row["rank"] = len(rows) + 1
            score = e.get("score")
            if isinstance(score, (int, float)) and not isinstance(score, bool):
                row["score"] = round(float(score), 4)
            if call:
                row["call"] = call
            rows.append(row)
            named = [str(x) for x in (e.get("related_files") or []) if x]
            if named:
                files.append(row["id"] + "\t" + "|".join(named))
        if not rows:
            return
        folder = _append(rows, now)
        if sid and files:
            live = _live(folder, sid, "shown")
            live.parent.mkdir(exist_ok=True)
            with open(live, "ab") as f:
                f.write(("\n".join(files) + "\n").encode("utf-8"))
        _trim(folder)
    except Exception:
        pass  # the log is a record, never a reason for a hook to fail


def outcome(kind: str, memory_id: str, project: str = "", session: str = "") -> None:
    """One outcome line for a memory (see the module notes)."""
    try:
        if kind not in OUTCOMES or not memory_id:
            return
        now = time.time()
        row = {"t": now, "session": session or _session(), "outcome": kind, "id": str(memory_id), "project": _norm(project)}
        _append([row], now)
    except Exception:
        pass


def _names(path: str) -> tuple:
    p = str(path).replace("\\", "/").lower().rstrip("/")
    return p, p.rsplit("/", 1)[-1]


def _same_file(named: str, edited: str) -> bool:
    nf, nb = _names(named)
    ef, eb = _names(edited)
    if not nf:
        return False
    if "/" not in nf:  # a bare name matches by name
        return nb == eb
    return nf == ef or ef.endswith("/" + nf) or nf.endswith("/" + ef)


def touched(file_path: str, project: str = "", session: str = "") -> None:
    """An edit: each memory shown earlier in this session that names the
    file gets one file_touched line, once per session."""
    try:
        sid = session or _session()
        if not sid or not file_path:
            return
        folder = _folder()
        live = _live(folder, sid, "shown")
        if not live.exists():
            return
        done_file = _live(folder, sid, "touched")
        done = set(done_file.read_text(encoding="utf-8").split()) if done_file.exists() else set()
        hit: list = []
        for line in live.read_text(encoding="utf-8").splitlines():
            mid, _, named = line.partition("\t")
            if not mid or mid in done or mid in hit:
                continue
            if any(_same_file(n, file_path) for n in named.split("|")):
                hit.append(mid)
        if not hit:
            return
        now = time.time()
        proj = _norm(project)
        _append([{"t": now, "session": sid, "outcome": "file_touched", "id": m, "project": proj} for m in hit], now)
        with open(done_file, "ab") as f:
            f.write(("\n".join(hit) + "\n").encode("utf-8"))
    except Exception:
        pass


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
