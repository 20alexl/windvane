"""Project a validated Codex rollout into the miner's in-memory message format."""

from collections.abc import Iterator
from heapq import merge
from operator import itemgetter
import re

from windvane.codex.records import conversation
from windvane.codex.rollout import Rollout
from windvane.codex.rollout_tools import tool_records
from windvane.privacy import redact


def _timestamp(value: object) -> str:
    # Search uses the year and month directly in a shard filename.
    stamp = redact(value) if isinstance(value, str) else ""
    return stamp if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9:.+-]+Z?)?", stamp) else ""


def _tool_name(name: str) -> str:
    # Joined names can hide a secret's word boundary from the redactor.
    if name.startswith("mcp__"):
        return "__".join(redact(part) for part in name.split("__", 2))
    if name.startswith("collaboration"):
        return "collaboration" + redact(name.removeprefix("collaboration"))
    return name


def _tool_messages(call: dict, payload: dict, header: dict) -> Iterator[dict]:
    # The shared miner pairs each edit with a result by id. Assign local ids
    # so neither a private call id nor an entire patch reaches the index.
    uses, results = [], []
    for index, path in enumerate(call["paths"] or [None]):
        key = f"call-{call['pos']}-{index}"
        name = "Edit" if path else _tool_name(call["name"])
        args = {}
        if path:
            args["file_path"] = path
        elif name == "Bash":
            # The chunk extractor needs a command label. Keep arguments and
            # any paths they name out of every downstream reader.
            args["command"] = "[command omitted]"
        uses.append(dict(type="tool_use", id=key, name=name, input=args))
        results.append(dict(type="tool_result", tool_use_id=key, content=call["output"],
                            is_error=call["outcome"] == "failure"))
    yield dict(header, type="assistant", message={"role": "assistant", "content": uses})
    if payload.get("type") not in ("function_call", "custom_tool_call"):
        yield dict(header, type="user", isMeta=True, message={"role": "user", "content": results})


def messages(rollout: Rollout, session_id: str) -> Iterator[dict]:
    """Merge already-redacted text, usage, boundaries and tools by source position."""
    if not rollout.valid:
        return
    rows = rollout.rows
    sid = redact(session_id)
    tools = tool_records(rows, rollout.meta.get("cwd", ""))
    for event in merge(conversation(rows), tools, key=itemgetter("pos")):
        row = rows[event["pos"]]
        header = {"sessionId": sid, "timestamp": _timestamp(row.get("timestamp"))}
        kind = event.get("kind")
        if kind == "compact":
            yield dict(header, type="system", subtype="compact_boundary")
        elif kind == "usage":
            from windvane.codex.accounting import sample

            measured = sample(row["payload"], rollout.meta.get("id")) if row["type"] == "token_usage_record" else None
            yield dict(header, type="usage", message={"usage": event["usage"]}, codex_sample=measured)
        elif kind == "user":
            yield dict(header, type=kind, message={"role": kind, "content": event["text"]})
        elif kind == "assistant":
            content = [{"type": "text", "text": event["text"]}]
            yield dict(header, type=kind, message={"role": kind, "content": content})
        else:
            yield from _tool_messages(event, row["payload"], header)
