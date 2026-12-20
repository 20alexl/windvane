"""Keep Codex history fresh without scanning transcripts in a hook."""

import hashlib
import os
from pathlib import Path
import time

from windvane import atomic, config
from windvane.mining import sources
from windvane.paths import _project_hash_dir, get_windvane_storage_dir

# An explicit mine(reindex) can cover a larger backlog. Each automatic pass
# revisits the most recently changed rollouts first, skipping unchanged ones.
_BATCH = 12
_BYTES = 128 * 1024 * 1024
_BANNER_BYTES = 8 * 1024 * 1024
_CANDIDATES = 24


def refresh(project: str, *, final: bool = False) -> None:
    """Coalesce spawn requests. A changed rollout can earn a final pass
    before compaction or at exit even when the periodic tick isn't due."""
    try:
        from windvane.events import common as c
        from windvane.mining import background

        if os.environ.get("WINDVANE_NO_DAEMON", "").strip():
            return
        interval = config.knob_int("live_mine", project)
        root = sources._sessions()
        if interval <= 0 or not root.is_absolute() or not root.is_dir():
            return
        storage = get_windvane_storage_dir()
        identity = os.path.normcase(str(root.resolve())) + "\0" + os.path.normcase(str(Path(project).resolve()))
        marker = storage / "codex_ticks" / (hashlib.sha256(os.fsencode(identity)).hexdigest() + ".json")
        marker.parent.mkdir(parents=True, exist_ok=True)
        transcript = (c.load_state().get("run") or {}).get("codex_transcript_path", "")
        revision = ""
        if transcript and Path(transcript).is_relative_to(root):
            relative = Path(transcript).relative_to(root).as_posix()
            path = sources._local(root, relative)
            if path:
                revision = sources._revision(relative, path.stat())
        with atomic.locked(marker, wait=0):
            last = atomic.read_json(marker, {}) or {}
            age = time.time() - float(last.get("at", 0))
            if 0 <= age < max(60, interval) and not (final and revision and revision != last.get("revision")):
                return
            if background.start_mining_background(project, mode="codex", windvane_storage_dir=str(storage)):
                atomic.write_json(marker, {"at": time.time(), "revision": revision})
    except Exception:
        pass  # A missing cache, busy worker or closing session cannot block a hook.


def refresh_index(project: str, storage: Path):
    """Called only inside the shared miner lock. Preserve other sessions,
    including rows from a different home, when saving the bounded view."""
    from windvane.mining.session_index import _index_codex, get_or_create_index
    from windvane.store import MemoryStore

    found = sources.discover(project, storage)
    if not found:
        return None, None
    directory = MemoryStore(storage_dir=str(storage)).register_project(project)
    index = get_or_create_index(directory)
    selected = {}
    remaining = _BYTES
    for source in sorted(found.values(), key=lambda s: s.modified, reverse=True):
        old = index.get_session(source.session_id)
        if old and "codex_usage" in old and old.get("revision") == source.revision:
            continue
        if source.size > remaining:
            continue
        selected[source.session_id] = source
        remaining -= source.size
        if len(selected) == _BATCH:
            break
    batch = index.view(index.sessions.keys() - selected.keys())
    if selected:
        _index_codex(batch, project, selected)
        batch.save()
        index = get_or_create_index(directory)
    stale = {sid for sid, meta in index.sessions.items() if meta.get("source") == "codex"
             and (sid not in found or meta.get("revision") != found[sid].revision)}
    return index.view(stale), batch


def _current(meta: dict, owner: str, project: str) -> bool:
    from windvane.mining.jsonl_reader import _get_claude_projects_dir, path_to_dir_name

    if meta.get("source") == "codex":
        return sources.belongs(meta, project)
    name = meta.get("jsonl_file", "")
    if not name.endswith(".jsonl") or Path(name).name != name:
        return False
    file = _get_claude_projects_dir() / path_to_dir_name(owner) / name
    return file.is_file() and file.stat().st_size == meta.get("file_size_bytes")


def validated_patterns(directory: Path, report: dict, project: str, owner: str) -> dict:
    """Validate only the sessions behind each pattern. Struggles identify
    those sessions by file rather than carrying a list of IDs."""
    from windvane.mining.session_index import SessionIndex

    path = directory / "session_index.json"
    if not path.is_file() or path.stat().st_size > _BANNER_BYTES:
        return {}
    if path.stat().st_mtime_ns > (directory / "patterns.json").stat().st_mtime_ns:
        return {}
    index = SessionIndex(path)
    valid = {}

    def current(sid):
        if sid not in valid and len(valid) < _CANDIDATES:
            meta = index.get_session(sid)
            valid[sid] = bool(meta and meta.get("session_id") == sid and _current(meta, owner, project))
        return valid.get(sid, False)

    errors = []
    for error in report.get("recurring_errors", [])[:15]:
        ids = error.get("sessions") or []
        if owner != project and not error.get("projects"):
            continue
        if ids and len(ids) == error.get("session_count") and all(current(sid) for sid in ids):
            errors.append(error)
    struggles = []
    for entry in report.get("struggles", [])[:15]:
        path = Path(entry["file_path"])
        ids = [sid for sid, meta in index.sessions.items()
               if any(Path(f) == path for f in meta.get("files_edited", []))]
        if ids and len(ids) == entry["sessions_affected"] and all(current(sid) for sid in ids):
            struggles.append(entry)
    return dict(report, recurring_errors=errors, struggles=struggles)


def _summary(project: str, session: str):
    """Consider only recent, unchanged sources. Never fall through to the
    mine tool's on-demand build, or borrow another project's file names."""
    from windvane.mining.session_index import SessionIndex

    root = Path(project).resolve()
    for owner in (root, *root.parents[:7]):
        directory = _project_hash_dir(str(owner))
        if not directory:
            continue
        path = directory / "session_index.json"
        if not path.is_file() or path.stat().st_size > _BANNER_BYTES:
            continue
        index = SessionIndex(path)
        rows = sorted(index.sessions.items(), key=lambda pair: pair[1].get("last_timestamp", ""), reverse=True)
        for sid, meta in rows[:_CANDIDATES]:
            if sid == session or sid != meta.get("session_id") or not meta.get("files_edited"):
                continue
            if not _current(meta, str(owner), project):
                continue
            scoped = index.view(index.sessions.keys() - {sid})
            summary = scoped.get_latest_session_summary(str(root))
            if summary:
                return summary
    return {}


def orientation(project: str, session: str) -> list[str]:
    from windvane.events import common as c

    lines = []
    try:
        summary = _summary(project, session)
        if summary:
            files = ", ".join(summary["files_edited"][:8])
            age = summary["age_str"]
            prompts, errors = summary["prompt_count"], summary["error_count"]
            lines.extend([f"Last session ({age}):" if age else "Last session:", f"  Worked on: {files}",
                          f"  Activity: {prompts} prompt{'s' if prompts != 1 else ''}, "
                          f"{errors} tool error{'s' if errors != 1 else ''}"])
    except Exception:
        pass
    lines.extend(c._recurring_lines(project, []))
    return lines
