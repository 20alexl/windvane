"""Confirm delayed hook receipts and nested calls in a bound rollout tail."""

from windvane.codex.rollout import read_rollout
from windvane.codex.rollout_tools import tool_records
from windvane.codex.tool_events import failure_detail


def completed(project: str, session: str, state: dict, data: dict, *, finish: bool):
    """Use named inner completions only. An outer code-mode response, a
    successful wrapper or a bare output line cannot establish an exit."""
    facts = state.get("codex", {})
    current = data.get("turn_id") if finish else None
    receipts = {r["id"]: r for r in facts.get("tools", [])}
    pending = {key for key, r in receipts.items() if r["outcome"] == "unknown"}
    if not current and not pending:
        return
    path = data.get("codex_transcript_path") or state.get("run", {}).get("codex_transcript_path", "")
    source = read_rollout(path, session, project, limit=1 << 20)
    if not source.valid or not source.tail_intact:
        return
    items = {}
    conflicts = set()
    for row in source.rows:
        p = row["payload"]
        if row["type"] != "event_msg" or p.get("type") != "item_completed":
            continue
        item = p.get("item")
        if not isinstance(item, dict) or item.get("type") not in (
                "CommandExecution", "McpToolCall", "FileChange", "CollabAgentToolCall"):
            continue
        key, turn = item.get("id"), p.get("turn_id")
        if not isinstance(key, str) or not key.strip() or key == data.get("tool_use_id"):
            continue
        prior = receipts.get(key)
        if (not turn or p.get("thread_id", source.meta["id"]) != source.meta["id"]
                or (key in items and items[key] != (turn, item))):
            conflicts.add(key)
        if prior and (key not in pending or prior["turn"] != turn):
            conflicts.add(key)
        if prior or turn == current:
            items[key] = turn, item
    if not items:
        return
    # Use the same result interpretation and redaction as checkpoint drafting.
    # The most recent receipts fit in the recorder's bounded history.
    for call in tool_records(source.rows, source.meta["cwd"])[-64:]:
        key = call["id"]
        if key not in items or key in conflicts or call["outcome"] == "unknown":
            continue
        turn, item = items[key]
        name = call["name"]
        if call["turn"] != turn or (key in receipts and receipts[key]["tool"] != name):
            continue
        args = call["args"]
        targets = dict.fromkeys(call["paths"], "Edit")
        if targets:
            args = {"file_path": next(iter(targets))}
        if name == "Bash" and not args.get("command"):
            continue
        info = dict(session_id=session, tool_name=name, tool_input=args, tool_use_id=key, turn_id=turn,
                    permission_mode="", outcome=call["outcome"], targets=targets)
        if name == "Bash":
            info["tool_response"] = call["output"]
            if call["outcome"] == "failure":
                info["error"] = call["output"] or f"Command exited with code {item['exit_code']}"
        elif call["outcome"] == "failure":
            info["error"] = failure_detail(name, item)
        yield info
