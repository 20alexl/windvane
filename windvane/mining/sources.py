"""Bind mined transcripts to their host, project and on-disk revision."""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re

from windvane import atomic
from windvane.codex.rollout import metadata, read_rollout
from windvane.codex.session import session_key
from windvane.config import store_dir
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


def _directory_key(path: Path) -> str:
    return hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest()


def _ownership(path: Path) -> tuple[list[str], bool]:
    """Persist only the thread key and hashes of possible project roots.
    Branches and other header contents stay out of the shared discovery cache."""
    with path.open("rb") as stream:
        header = metadata(stream, None, None)
    if not header:
        return [], True
    recorded = Path(header["cwd"])
    cwd = recorded.resolve()
    # A junction can change target without touching the rollout.
    owners = [_directory_key(p) for p in (cwd, *cwd.parents)]
    return [session_key(header["id"]), *owners], recorded == cwd


def _valid_entry(entry) -> bool:
    if not isinstance(entry, list):
        return False
    if not entry:
        return True  # An excluded session, e.g. a review.
    return (len(entry) > 1 and isinstance(entry[0], str) and bool(re.fullmatch(r"[0-9a-f]{32}-codex", entry[0]))
            and all(isinstance(k, str) and re.fullmatch(r"[0-9a-f]{64}", k) for k in entry[1:]))


def discover(project: str, storage: Path | None = None) -> dict[str, Source]:
    """Pick one live file per thread, never concatenate copies or fork histories."""
    root = _sessions()
    if not root.is_dir():
        return {}
    # Each mining pass can run in a new process. Share ownership hints across
    # projects but revalidate the actual header before consuming any messages.
    cache = (storage or store_dir()) / "codex_rollouts.json"
    try:
        previous = json.loads(cache.read_bytes())
        if not isinstance(previous, dict):
            previous = {}
    except (OSError, ValueError, RecursionError):
        previous = {}
    entries = {}
    owner = _directory_key(Path(project).resolve())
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
                key = _revision(str(path.absolute()), info)
                entry = previous.get(key)
                cacheable = True
                if not _valid_entry(entry):
                    entry, cacheable = _ownership(path)
                if cacheable:
                    entries[key] = entry
                if not entry or owner not in entry:
                    continue
                sid = entry[0]
                source = Source(sid, relative, _revision(relative, info), info.st_size, info.st_mtime_ns)
                old = found.get(sid)
                if not old or (source.modified, relative) > (old.modified, old.jsonl_file):
                    found[sid] = source
            except (OSError, RuntimeError, ValueError, TypeError):
                continue
    if entries != previous:
        try:
            atomic.write_json(cache, entries)
        except OSError:
            pass  # A read-only cache costs another header pass.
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
