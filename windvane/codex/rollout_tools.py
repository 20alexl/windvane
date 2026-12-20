"""Normalize tool calls in a selected portion of a Codex rollout."""

from dataclasses import dataclass, field
import json
import ntpath
import shlex

from windvane.codex.completions import shell_outcome
from windvane.codex.patches import patch_outcome, patch_targets
from windvane.codex.tool_events import _plan
from windvane.privacy import clean, redact

_ITEMS = ("CommandExecution", "FileChange", "McpToolCall", "CollabAgentToolCall")
_AGENT_TOOLS = {"spawn": "spawn_agent", "wait": "wait_agent", "close": "close_agent",
                "resume": "resume_agent", "send_input": "send_input"}


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def _object(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def _command(value) -> str:
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        if len(value) >= 3:
            shell = ntpath.basename(value[0]).lower().removesuffix(".exe")
            if (shell in ("powershell", "pwsh", "cmd", "bash", "sh", "zsh", "dash", "fish")
                    and value[-2].lower() in ("-command", "-c", "-lc", "/c")):
                return value[-1]
        return shlex.join(value)
    return _text(value)


@dataclass
class _Call:
    turn: str
    pos: int
    request: dict = field(default_factory=dict)
    item: dict = field(default_factory=dict)
    reply: dict = field(default_factory=dict)
    ambiguous: bool = False


def _calls(rows: list[dict]) -> dict[str, _Call]:
    calls = {}
    turn = ""
    for pos, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
            continue
        payload = row["payload"]
        kind, tag = row.get("type"), payload.get("type")
        if kind == "turn_context" or (kind == "event_msg" and tag == "task_started"):
            turn = _text(payload.get("turn_id"))
            continue
        if kind == "event_msg" and tag == "item_completed":
            item = payload.get("item")
            if not isinstance(item, dict) or item.get("type") not in _ITEMS:
                continue
            key = _text(item.get("id"))
            if not key.strip():
                continue
            call = calls.setdefault(key, _Call(turn, pos))
            if call.item:
                if item != call.item:
                    call.ambiguous = True
                continue
            call.item, call.pos = item, pos
            call.turn = _text(payload.get("turn_id")) or call.turn
        elif kind == "response_item":
            key = _text(payload.get("call_id"))
            if not key.strip():
                continue
            if tag in ("function_call", "custom_tool_call") and payload.get("name") != "exec":
                call = calls.setdefault(key, _Call(turn, pos))
                if call.request and call.request != payload:
                    call.ambiguous = True
                call.request = payload
            elif tag in ("function_call_output", "custom_tool_call_output") and key in calls:
                call = calls[key]
                if call.request.get("type") != tag.removesuffix("_output"):
                    continue
                if call.reply and call.reply != payload:
                    call.ambiguous = True
                if not call.reply and not call.item:
                    call.pos = pos
                call.reply = payload
    return calls


def _output(value) -> str:
    if isinstance(value, dict):
        value = value.get("content")
    if isinstance(value, list):
        return "\n".join(_text(block.get("text")) for block in value if isinstance(block, dict)
                         and block.get("type") in ("text", "input_text", "output_text"))
    return _text(value)


def _status(item: dict) -> str:
    if item.get("status") == "failed" or item.get("error"):
        return "failure"
    return "success" if item.get("status") == "completed" else "unknown"


def _agent_result(name: str, item: dict, output: str) -> str:
    result = _object(output)
    if result.get("error"):
        return "failure"
    if item:
        return _status(item)
    if name == "spawn_agent" and _text(result.get("task_name")):
        return "success"
    if name == "wait_agent" and isinstance(result.get("timed_out"), bool):
        return "success"
    return "unknown"


def _record(key: str, call: _Call, cwd: str) -> dict | None:
    item, request = call.item, call.request
    name = _text(request.get("name"))
    args = _object(request.get("arguments"))
    output = _output(call.reply.get("output"))
    kind = item.get("type")
    paths = []
    if kind == "FileChange" or (not item and name == "apply_patch"):
        name = "apply_patch"
        outcome = patch_outcome(item, output)
        if outcome == "success" and not call.ambiguous:
            patch = _text(request.get("input")) or _text(args.get("command"))
            paths = clean(list(patch_targets(patch, cwd, item)))
        args = {}
        # Patch errors can quote the contents of the hunk.
        output = ""
    elif kind == "CommandExecution" or (
            not item and name in ("Bash", "exec_command", "shell", "shell_command")):
        name = "Bash"
        command = _command(item.get("command")) or _command(args.get("cmd") or args.get("command"))
        args = {"command": command}
        output = _text(item.get("aggregated_output")) or output
        outcome = shell_outcome(item)
    elif kind == "McpToolCall" or (not item and name.startswith("mcp__")):
        server, tool = _text(item.get("server")), _text(item.get("tool"))
        if server and tool:
            name = f"mcp__{server}__{tool}"
        if not name.startswith("mcp__"):
            return None
        args = _object(item.get("arguments", args))
        result = _object(item.get("result", call.reply.get("output")))
        outcome = "failure" if result.get("isError") or result.get("is_error") else _status(item)
        output = _output(result) or output
    elif (kind == "CollabAgentToolCall" or request.get("namespace") == "collaboration"
          or name in _AGENT_TOOLS.values()):
        # SubAgentActivity also announces starts and stops outside the tool call.
        # Count the call alone and leave private instructions and replies behind.
        tool = _text(item.get("tool"))
        tool = _AGENT_TOOLS.get(tool, tool or name)
        if not tool:
            return None
        outcome = _agent_result(tool, item, output)
        name, args, output = "collaboration" + tool, {}, ""
    elif name == "update_plan":
        plan = _plan(clean(args))
        args = {"plan": plan} if plan is not None else {}
        outcome = "success" if plan is not None and output == "Plan updated" else "unknown"
    else:
        return None
    return dict(id=key, name=redact(name), turn=call.turn, pos=call.pos,
                outcome="unknown" if call.ambiguous else outcome,
                args=clean(args), paths=paths, output=redact(output)[-8192:])


def tool_records(rows: list[dict], cwd: str) -> list[dict]:
    """Order by completion, retaining unanswered calls at their original position."""
    records = []
    for key, call in _calls(rows).items():
        try:
            record = _record(key, call, cwd)
        except RecursionError:
            # A nested argument can fit the JSON decoder but exceed the redactor's limit.
            continue
        if record:
            records.append(record)
    return sorted(records, key=lambda record: record["pos"])
