"""Resolve Codex tool results from the recent rollout."""

import json
from pathlib import Path
import time
from typing import BinaryIO

_TAIL_BYTES = 1 << 20


def _lookup(tail: bytes, tool_use_id: str, item_type: str) -> dict | None:
    match = None
    matched_line = None
    for line in tail.split(b"\n"):
        if b'"item_completed"' not in line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict) or record.get("type") != "event_msg":
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "item_completed":
            continue
        item = payload.get("item")
        if isinstance(item, dict) and item.get("id") == tool_use_id and item.get("type") == item_type:
            if matched_line is not None and line != matched_line:
                # Ambiguous evidence is final. A retry cannot resolve the conflict.
                return {}
            match, matched_line = item, line
    return match


def _tail(stream: BinaryIO, start: int = 0) -> bytes:
    end = stream.seek(0, 2)
    if end - start > _TAIL_BYTES:
        # The extra byte lets us keep a record exactly on the boundary.
        stream.seek(end - _TAIL_BYTES - 1)
        return stream.read(_TAIL_BYTES + 1).partition(b"\n")[2]
    stream.seek(start)
    return stream.read(max(0, end - start))


def completion(transcript_path: str, tool_use_id: str, item_type: str, *, wait: float = 0.25) -> dict:
    """Match the hook's inner call. A rollout flush can lag behind PostToolUse."""
    if not all(isinstance(s, str) and s.strip() for s in (transcript_path, tool_use_id, item_type)):
        return {}
    try:
        path = Path(transcript_path)
        if not path.is_file():
            return {}
        with path.open("rb") as stream:
            tail = _tail(stream)
            item = _lookup(tail, tool_use_id, item_type)
            if item is not None or wait <= 0:
                return item or {}
            # Retry only the unfinished line and anything appended since the first read.
            end = stream.tell()
            time.sleep(min(wait, 0.25))
            if stream.seek(0, 2) <= end:
                return {}
            start = end - len(tail.rpartition(b"\n")[2])
            return _lookup(_tail(stream, start), tool_use_id, item_type) or {}
    except (OSError, ValueError):
        return {}


def shell_outcome(item: dict) -> str:
    """The hook's output text carries no reliable exit status."""
    if not isinstance(item, dict) or item.get("type") != "CommandExecution":
        return "unknown"
    code = item.get("exit_code")
    if type(code) is not int:  # A JSON boolean compares equal to 0 or 1.
        return "unknown"
    if item.get("status") == "completed" and code == 0:
        return "success"
    if item.get("status") == "failed" and code != 0:
        return "failure"
    return "unknown"
