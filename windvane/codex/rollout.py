"""Read a bounded snapshot of a Codex hook's JSONL file."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import BinaryIO

from windvane.codex.session import session_key

TAIL_BYTES = 4 << 20
_HEADER_BYTES = 1 << 20
_KINDS = ("turn_context", "response_item", "event_msg", "compacted", "token_usage_record")
_ROLLBACK = ("thread_rolled_back", "thread_rollback", "rollback")
_REVERT = ("thread_reverted", "thread_revert", "revert")


@dataclass
class Rollout:
    rows: list[dict] = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    incomplete: bool = True
    valid: bool = False
    offset: int = 0
    identity: tuple[int, int] | None = None
    rewound: bool = False
    # Skipping an old prefix is harmless for pressure. A gap at the end could
    # hide a model switch or compaction, even with a valid measurement before it.
    tail_intact: bool = True


def _review(source) -> bool:
    if isinstance(source, dict):
        return "review" in source or _review(source.get("subagent"))
    return source == "review"


def _metadata(stream: BinaryIO, session_id: str, project: Path) -> dict:
    header = stream.readline(_HEADER_BYTES)
    if not header.endswith(b"\n"):
        return {}
    record = json.loads(header)
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return {}
    meta = record.get("payload")
    if not isinstance(meta, dict) or session_key(meta.get("id")) != session_id:
        return {}
    if _review(meta.get("source")) or _review(meta.get("thread_source")):
        return {}
    cwd = Path(meta.get("cwd"))
    if not cwd.is_absolute() or not cwd.resolve().is_relative_to(project.resolve()):
        return {}
    return meta


def _tail(stream: BinaryIO, size: int, limit: int, result: Rollout) -> list[bytes]:
    start = stream.tell()
    if size - start > limit:
        result.incomplete = True
        # Read the preceding byte to retain a line starting exactly at the limit.
        stream.seek(size - limit - 1)
        skipped = stream.readline(limit + 1)
        if skipped.endswith(b"\n"):
            start = stream.tell()
    data = stream.read(max(0, size - stream.tell()))
    lines = data.split(b"\n")
    partial = lines.pop()
    if partial or stream.tell() != size:
        result.incomplete = True
        result.tail_intact = False
    result.offset = stream.tell() - len(partial) if data else start
    return lines


def _rewind(result: Rollout, starts: list[int], count: int | None) -> None:
    result.rewound = True
    if type(count) is int and 0 < count <= len(starts):
        del result.rows[starts[-count]:]
        del starts[-count:]
    else:
        # The new branch is authoritative. Never keep guesses from its predecessor.
        result.incomplete = True
        result.rows.clear()
        starts.clear()


def _records(lines: list[bytes], result: Rollout) -> None:
    starts = []
    for raw in lines:
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            result.incomplete = True
            result.tail_intact = False
            continue
        if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
            result.incomplete = True
            result.tail_intact = False
            continue
        kind = row.get("type")
        if kind == "session_meta":
            raise ValueError("Multiple session headers in one rollout.")
        payload = row["payload"]
        event = payload.get("type") if kind == "event_msg" else kind
        if event in _ROLLBACK or event in _REVERT:
            _rewind(result, starts, payload.get("num_turns") if event in _ROLLBACK else None)
            continue
        if kind not in _KINDS:
            continue
        if event in ("task_started", "turn_started"):
            starts.append(len(result.rows))
        elif kind == "turn_context":
            # Some writers only give us a context, others emit both for a turn.
            prior = result.rows[starts[-1]]["payload"] if starts else {}
            if not starts or payload.get("turn_id") != prior.get("turn_id"):
                starts.append(len(result.rows))
        if kind == "compacted":
            # The replacement can contain replays of earlier work and injected text.
            message = payload.get("message")
            row["payload"] = {"message": message} if isinstance(message, str) else {}
        result.rows.append(row)


def read_rollout(path: str, session_id: str, project_dir: str, *, limit: int = TAIL_BYTES) -> Rollout:
    """Check the hook's thread and project against this file's own header."""
    try:
        source = Path(path)
        project = Path(project_dir)
        if type(limit) is not int or limit < 0 or not source.is_absolute() or not project.is_absolute():
            return Rollout()
        if any(part.casefold() == "archived_sessions" for part in source.parts + source.resolve().parts):
            return Rollout()
        if not source.is_file():
            return Rollout()
        with source.open("rb") as stream:
            info = os.fstat(stream.fileno())
            meta = _metadata(stream, session_id, project)
            if not meta:
                return Rollout()
            forked = any(meta.get(key) for key in ("forked_from_id", "forked_from", "parent_thread_id"))
            result = Rollout(valid=True, incomplete=forked, identity=(info.st_dev, info.st_ino))
            result.meta = {key: meta[key] for key in ("id", "cwd", "cli_version") if isinstance(meta.get(key), str)}
            _records(_tail(stream, info.st_size, limit, result), result)
            return result
    except (OSError, RuntimeError, TypeError, ValueError):
        return Rollout()
