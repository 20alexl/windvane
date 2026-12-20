"""Read a bounded snapshot of a Codex hook's JSONL file."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import BinaryIO, Callable, Iterable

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
    after_rewind: int = 0  # Earlier retained turns no longer measure current pressure.
    removed_turns: set[str] = field(default_factory=set)
    removed_tasks: set[str] = field(default_factory=set)
    # Skipping an old prefix is harmless for pressure. A gap at the end could
    # hide a model switch or compaction, even with a valid measurement before it.
    tail_intact: bool = True


def _review(source) -> bool:
    if isinstance(source, dict):
        return "review" in source or _review(source.get("subagent"))
    return source == "review"


def metadata(stream: BinaryIO, session_id: str | None, project: Path | None) -> dict:
    """Discovery can learn the thread and cwd. Subsequent reads bind both."""
    header = stream.readline(_HEADER_BYTES)
    if not header.endswith(b"\n"):
        return {}
    record = json.loads(header)
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return {}
    meta = record.get("payload")
    if not isinstance(meta, dict):
        return {}
    key = session_key(meta.get("id"))
    if session_id is not None and key != session_id:
        return {}
    if _review(meta.get("source")) or _review(meta.get("thread_source")):
        return {}
    cwd = Path(meta.get("cwd"))
    if not cwd.is_absolute() or (project is not None and not cwd.resolve().is_relative_to(project.resolve())):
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


def _save_receipts(rows: Iterable[dict], thread: str) -> Iterable[str]:
    """Match a legacy task ID only in an actual windvane save result."""
    for row in rows:
        payload = row["payload"]
        if (row["type"] != "event_msg" or payload.get("type") != "item_completed"
                or payload.get("thread_id", thread) != thread):
            continue
        item = payload.get("item")
        if (not isinstance(item, dict) or item.get("type") != "McpToolCall" or item.get("status") != "completed"
                or item.get("server") != "windvane" or item.get("tool") != "checkpoint"):
            continue
        args, result = item.get("arguments"), item.get("result")
        if (not isinstance(args, dict) or args.get("operation", "save") != "save"
                or not isinstance(result, dict) or result.get("isError") or result.get("is_error")):
            continue
        content = result.get("content")
        if not isinstance(content, list):
            continue
        ids = {tid for block in content if isinstance(block, dict) and block.get("type") == "text"
               for tid in re.findall(r"\btask_id: (task_[0-9]+)\b", str(block.get("text") or ""))}
        if len(ids) == 1:
            yield ids.pop()


def _rewind(result: Rollout, starts: list[int], count: int | None, *, projected: bool) -> None:
    result.rewound = True
    if type(count) is int and 0 < count <= len(starts):
        if not projected:
            # Only a counted, in-bounds rollback supplies positive evidence.
            for pos in starts[-count:]:
                opening = result.rows[pos]["payload"]
                turn = opening.get("turn_id")
                if isinstance(turn, str) and turn and opening.get("thread_id", result.meta["id"]) == result.meta["id"]:
                    result.removed_turns.add(turn)
            result.removed_tasks.update(_save_receipts(result.rows[starts[-count]:], result.meta["id"]))
        del result.rows[starts[-count]:]
        del starts[-count:]
    else:
        # The new branch is authoritative. Never keep guesses from its predecessor.
        result.incomplete = True
        result.rows.clear()
        starts.clear()


def _history(stream: BinaryIO, size: int, result: Rollout) -> Iterable[bytes]:
    """Stream through the original snapshot, leaving an unfinished line for later."""
    result.offset = stream.tell()
    while result.offset < size:
        line = stream.readline(size - result.offset)
        if not line.endswith(b"\n"):
            result.incomplete = True
            result.tail_intact = False
            break
        result.offset = stream.tell()
        yield line


def _records(lines: Iterable[bytes], result: Rollout, project_turn=None) -> None:
    # Drafts and pressure keep a bounded tail. History retains only the
    # projected records from older turns. Rewinds use positions in that list.
    active = Rollout(valid=True, meta=result.meta) if project_turn else result

    def finish_turn():
        if project_turn and active.rows:
            result.rows.extend(project_turn(active))
            active.rows.clear()

    starts = []
    turn = None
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
            finish_turn()
            _rewind(result, starts, payload.get("num_turns") if event in _ROLLBACK else None,
                    projected=project_turn is not None)
            result.after_rewind = len(result.rows)
            turn = None
            continue
        if kind not in _KINDS:
            continue
        # Some writers only give us a context, others emit both for a turn.
        if event in ("task_started", "turn_started") or (
                kind == "turn_context" and (not starts or payload.get("turn_id") != turn)):
            finish_turn()
            starts.append(len(result.rows))
            turn = payload.get("turn_id")
            if isinstance(turn, str):
                result.removed_turns.discard(turn)
        if kind == "compacted":
            # The replacement can contain replays of earlier work and injected text.
            message = payload.get("message")
            row["payload"] = {"message": message} if isinstance(message, str) else {}
        active.rows.append(row)
    finish_turn()
    if result.removed_tasks:
        result.removed_tasks.difference_update(_save_receipts(result.rows, result.meta["id"]))


def read_rollout(path: str, session_id: str, project_dir: str, *, limit: int = TAIL_BYTES,
                 project_turn: Callable[[Rollout], Iterable[dict]] | None = None) -> Rollout:
    """Read a bound tail, or the full file projected one turn at a time."""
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
            meta = metadata(stream, session_id, project)
            if not meta:
                return Rollout()
            forked = any(meta.get(key) for key in ("forked_from_id", "forked_from", "parent_thread_id"))
            result = Rollout(valid=True, incomplete=forked, identity=(info.st_dev, info.st_ino))
            result.meta = {key: meta[key] for key in ("id", "cwd", "cli_version") if isinstance(meta.get(key), str)}
            if project_turn:
                from windvane.privacy import redact

                git = meta.get("git")
                if isinstance(git, dict) and isinstance(git.get("branch"), str):
                    result.meta["branch"] = redact(git["branch"])[:256]
                _records(_history(stream, info.st_size, result), result, project_turn)
            else:
                _records(_tail(stream, info.st_size, limit, result), result)
            return result
    except (OSError, RuntimeError, TypeError, ValueError):
        return Rollout()
