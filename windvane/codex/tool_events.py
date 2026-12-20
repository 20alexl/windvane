"""Normalize the tool hook envelope before handing work to the shared daemon."""

import json
import re

from windvane.codex.completions import completion, shell_outcome
from windvane.codex.patches import patch_outcome, patch_targets
from windvane.codex.session import session_key
from windvane.privacy import clean, redact


def _mcp_outcome(data: dict, item: dict) -> str:
    response = data.get("tool_response")
    result = item.get("result")
    for value in (response, result):
        if isinstance(value, dict) and (value.get("isError") or value.get("is_error")):
            return "failure"
    if item.get("status") == "failed" or item.get("error"):
        return "failure"
    if item.get("status") == "completed" or (isinstance(response, dict) and isinstance(response.get("content"), list)):
        return "success"
    return "unknown"


def _agent_outcome(data: dict, item: dict) -> str:
    response = data.get("tool_response")
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except ValueError:
            response = None
    if isinstance(response, dict):
        if response.get("error"):
            return "failure"
        if data["tool_name"] == "collaborationspawn_agent" and response.get("task_name"):
            return "success"
        if data["tool_name"] == "collaborationwait_agent" and isinstance(response.get("timed_out"), bool):
            return "success"
    return {"completed": "success", "failed": "failure"}.get(item.get("status"), "unknown")


def failure_detail(name: str, item: dict, response=None) -> str:
    """One diagnostic from a confirmed error. Omit diffs and agent messages."""
    candidates = [item.get("error")]
    if name == "apply_patch":
        candidates.extend([item.get("stderr"), response])
    else:
        if isinstance(response, str):
            try:
                response = json.loads(response)
            except ValueError:
                response = None
        for result in (response, item.get("result")):
            if not isinstance(result, dict):
                continue
            candidates.append(result.get("error"))
            blocks = result.get("content")
            if name.startswith("mcp__") and isinstance(blocks, list):
                candidates.extend(b.get("text") for b in blocks[:3]
                                  if isinstance(b, dict) and b.get("type") == "text")
    for message in candidates:
        if isinstance(message, dict):
            message = message.get("message")
        if not isinstance(message, str):
            continue
        for line in redact(message).splitlines()[:6]:
            line = line.strip()
            if not line or line.startswith(("Exit code:", "Wall time:", "Output:")):
                continue
            if name == "apply_patch" and not re.match(r"(?:\w*(?:Error|Exception):|Failed to |Invalid )", line, re.I):
                break
            return line[:400]
    return "Patch failed" if name == "apply_patch" else ""


def _plan(args: dict) -> list | None:
    steps = args.get("plan")
    if not isinstance(steps, list):
        return None
    result = []
    for row in steps:
        if (not isinstance(row, dict) or not isinstance(row.get("step"), str)
                or row.get("status") not in ("pending", "in_progress", "completed")):
            return None
        result.append({"step": row["step"][:600], "status": row["status"]})
    return result


def tool_payload(event: str, data: dict) -> dict:
    name, args = data["tool_name"], data["tool_input"]
    call, turn = data["tool_use_id"], data["turn_id"]
    if not isinstance(args, dict) or not all(isinstance(v, str) and v.strip() for v in (name, call, turn)):
        raise ValueError("Invalid tool event")
    sid = session_key(data["session_id"])
    agent = data.get("agent_id")
    identity = dict(turn_id=turn, thread_id=agent or data["session_id"])
    if agent:
        # Child tool hooks name the parent thread in session_id.
        sid = session_key(agent)
    payload = {"session_id": sid, "turn_id": turn, "tool_use_id": call, "tool_name": name,
               "tool_input": {} if name == "apply_patch" else clean(args),
               "permission_mode": data.get("permission_mode") or ""}
    if agent:
        payload["agent_id"] = agent
    elif event == "PostToolUse" and isinstance(data.get("transcript_path"), str):
        payload["codex_transcript_path"] = data["transcript_path"]
    if event == "PreToolUse" and not agent:
        from windvane.codex.guidance import read_path

        read = read_path(name, args, data["cwd"])
        if read:
            payload["read_path"] = read
    if name == "Bash":
        if not isinstance(args.get("command"), str):
            raise ValueError("Missing shell command")
        if event == "PostToolUse":
            # Wait outside the daemon lock. An unflushed result must not
            # stall every other thread using the same store.
            item = completion(data.get("transcript_path"), call, "CommandExecution", **identity)
            payload["outcome"] = shell_outcome(item)
            response = data.get("tool_response")
            response = response or item.get("aggregated_output")
            text = redact(response) if isinstance(response, str) else ""
            payload["tool_response"] = text[-8192:]
            if payload["outcome"] == "failure":
                payload["error"] = text[-8192:] or f"Command exited with code {item['exit_code']}"
    elif name == "apply_patch":
        command = args.get("command")
        if not isinstance(command, str):
            raise ValueError("Missing patch")
        item = {}
        if event == "PostToolUse":
            item = completion(data.get("transcript_path"), call, "FileChange", wait=0, **identity)
            response = data.get("tool_response")
            payload["outcome"] = patch_outcome(item, response)
            if payload["outcome"] == "failure":
                payload["error"] = failure_detail(name, item, response)
        # Never send a diff as the proposed contents of any single file.
        targets = patch_targets(command, data["cwd"], item)
        payload["targets"] = targets
        if event == "PreToolUse":
            from windvane.codex.guidance import proposed_imports

            try:
                payload["imports"] = clean(proposed_imports(command, data["cwd"]))
            except Exception:
                pass  # Optional hints must never cost the path its rule check.
        if targets:
            payload["tool_input"] = {"file_path": next(iter(targets))}
    elif event == "PostToolUse":
        if name.startswith("mcp__"):
            item = completion(data.get("transcript_path"), call, "McpToolCall", wait=0, **identity)
            payload["outcome"] = _mcp_outcome(data, item)
        elif name.startswith("collaboration"):
            item = completion(data.get("transcript_path"), call, "CollabAgentToolCall", wait=0, **identity)
            payload["outcome"] = _agent_outcome(data, item)
        elif name == "update_plan":
            plan = _plan(payload["tool_input"])
            if plan is not None and data.get("tool_response") == "Plan updated":
                payload.update(plan=plan, outcome="success")
            else:
                payload["outcome"] = "unknown"
        if payload.get("outcome") == "failure":
            payload["error"] = failure_detail(name, item, data.get("tool_response"))
    return payload
