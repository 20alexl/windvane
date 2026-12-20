"""Bind mined transcripts to their host, project and on-disk revision."""

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path

from windvane.codex.rollout import metadata, read_rollout
from windvane.codex.session import session_key
from windvane.privacy import redact


def _sessions() -> Path:
    home = os.environ.get("CODEX_HOME", "").strip()
    return (Path(home).expanduser() if home else Path.home() / ".codex") / "sessions"


@dataclass(frozen=True)
class Source:
    session_id: str
    jsonl_file: str
    revision: str
    size: int
    modified: int
    branch: str


def _revision(relative: str, stat: os.stat_result) -> str:
    key = (relative, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return hashlib.sha256(repr(key).encode()).hexdigest()


def _local(root: Path, relative: str) -> Path | None:
    """An index is not authority to open a path outside the live sessions tree."""
    rel = Path(relative)
    if rel.anchor or ".." in rel.parts or not rel.match("rollout-*.jsonl"):
        return None
    if len(rel.parts) != 1 and (len(rel.parts) != 4 or not all(p.isdigit() for p in rel.parts[:-1])):
        return None
    path = root / rel
    if path.is_file() and path.resolve() == root.resolve() / rel:
        return path
    return None


def discover(project: str) -> dict[str, Source]:
    """Pick one live file per thread, never concatenate copies or fork histories."""
    root = _sessions()
    found: dict[str, Source] = {}
    for pattern in ("rollout-*.jsonl", "????/??/??/rollout-*.jsonl"):
        for candidate in root.glob(pattern):
            try:
                relative = candidate.relative_to(root).as_posix()
                path = _local(root, relative)
                if not path or redact(relative) != relative:
                    continue
                # Windows can report different ctimes on the handle and the path.
                # Use path.stat for both discovery and subsequent revision checks.
                info = path.stat()
                with path.open("rb") as stream:
                    header = metadata(stream, None, Path(project))
                if not header:
                    continue
                sid = session_key(header["id"])
                git = header.get("git")
                branch = git.get("branch") if isinstance(git, dict) else None
                source = Source(sid, relative, _revision(relative, info), info.st_size, info.st_mtime_ns,
                                redact(branch)[:256] if isinstance(branch, str) else "")
                old = found.get(sid)
                if not old or (source.modified, relative) > (old.modified, old.jsonl_file):
                    found[sid] = source
            except (OSError, RuntimeError, ValueError, TypeError):
                continue
    return found


def _current_path(meta: dict) -> Path | None:
    try:
        relative = meta["jsonl_file"]
        path = _local(_sessions(), relative)
        if path and _revision(relative, path.stat()) == meta["revision"]:
            return path
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        pass
    return None


def current(meta: dict) -> bool:
    return _current_path(meta) is not None


def belongs(meta: dict, project: str) -> bool:
    """An inherited workspace index must not expose a sibling project's rollout."""
    path = _current_path(meta)
    if path:
        try:
            with path.open("rb") as stream:
                return bool(metadata(stream, meta["session_id"], Path(project)))
        except (OSError, RuntimeError, ValueError, TypeError, KeyError):
            pass
    return False


def snapshot(meta: dict, project: str):
    """Return projected messages from an unchanged and still-bound source."""
    from windvane.codex.mining import messages

    path = _current_path(meta)
    if path:
        sid = meta["session_id"]
        rollout = read_rollout(str(path), sid, project, project_turn=lambda turn: messages(turn, sid))
        if rollout.valid and current(meta):
            return rollout
    return None


def iter_session_messages(meta: dict, project_path: str, jsonl_dir: Path | None, *, types=None):
    """Use byte offsets for Claude and normalized record positions for Codex."""
    if meta.get("source") == "codex":
        rollout = snapshot(meta, project_path)
        if rollout:
            for offset, msg in enumerate(rollout.rows):
                if not types or msg["type"] in types:
                    yield offset, msg
    elif jsonl_dir:
        from windvane.mining.jsonl_reader import iter_messages

        yield from iter_messages(jsonl_dir / meta["jsonl_file"], types=types)
