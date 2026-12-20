"""Translate Codex command hooks to windvane events, one invocation per process."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys

from windvane import daemon_client
from windvane.codex.session import session_key
from windvane.privacy import redact
from windvane.tools import _repo_root


# Distinct names let older daemons decline Codex events for local handling.
_EVENTS = {
    "SessionStart": "codex_session_start_json",
    "UserPromptSubmit": "codex_prompt_json",
    "Stop": "codex_stop_json",
    "SessionEnd": "codex_session_end_json",
    "PreCompact": "codex_pre_compact_json",
    "PostCompact": "codex_post_compact_json",
    "SubagentStart": "codex_subagent_start_json",
    "PostToolUse": "codex_post_tool_json",
    "PostModelRequest": "codex_post_model_json",
    "PreToolUse": "codex_pre_tool_json",
    "PermissionRequest": "codex_permission_json",
}
_TOOL_EVENTS = {"PreToolUse", "PostToolUse"}
_CONTEXT = {"SessionStart", "UserPromptSubmit", "SubagentStart"} | _TOOL_EVENTS
_CONTEXT_LIMIT = 12000


def _field(data: dict, key: str, default: str = "") -> str:
    value = data.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(key)
    return value


def _payload(event: str, data: dict) -> dict:
    """Forward only fields the handler uses. Never parse a rollout as a Claude transcript."""
    if event in _TOOL_EVENTS:
        from windvane.codex.tool_events import tool_payload

        return tool_payload(event, data)
    payload = {"session_id": session_key(data["session_id"])}
    if event in ("UserPromptSubmit", "Stop", "PreCompact", "PostModelRequest", "SessionEnd") and data.get("transcript_path"):
        # Rollouts can appear after startup or change on a resumed branch.
        payload["codex_transcript_path"] = _field(data, "transcript_path")
    if event == "PermissionRequest":
        payload.update(turn_id=_field(data, "turn_id")[:256], tool_use_id=_field(data, "tool_use_id")[:256])
    elif event == "PostModelRequest":
        from windvane.codex.usage import sample_payload

        payload["sample"] = sample_payload(data)
    elif event == "SessionStart":
        source = data["source"]
        if source not in ("startup", "resume", "compact", "clear", "fork"):
            raise ValueError("source")
        payload.update(source=source, transcript_path=_field(data, "transcript_path"))
    elif event in ("UserPromptSubmit", "Stop"):
        payload["turn_id"] = _field(data, "turn_id")[:256]
        if event == "UserPromptSubmit":
            prompt = _field(data, "prompt")
            if not prompt:
                raise ValueError("prompt")
            payload["prompt"] = redact(prompt)
            payload["permission_mode"] = _field(data, "permission_mode")[:128]
        else:
            payload["last_assistant_message"] = redact(_field(data, "last_assistant_message"))[-8192:]
    elif event in ("PreCompact", "PostCompact"):
        if event == "PreCompact":
            payload["turn_id"] = _field(data, "turn_id")[:256]
        trigger = data["trigger"]
        if trigger not in ("auto", "manual"):
            raise ValueError("trigger")
        payload["trigger"] = trigger
    elif event == "SubagentStart":
        agent = _field(data, "agent_id")
        if not agent:
            raise ValueError("agent_id")
        payload["agent_id"] = agent[:256]
    elif event == "SessionEnd":
        payload["reason"] = redact(_field(data, "reason", "other"))[:100]
    return payload


def _context(event: str, output: str) -> str:
    """Only matching context and explicit pre-call denials may cross back."""
    if event not in _CONTEXT or not output.strip():
        return ""
    block = json.loads(output)["hookSpecificOutput"]
    if block.get("hookEventName") != event:
        return ""
    deny = event == "PreToolUse" and block.get("permissionDecision") == "deny"
    field = "permissionDecisionReason" if deny else "additionalContext"
    text = redact(_field(block, field))
    if not text:
        return ""
    try:
        budget = int(os.environ.get("WINDVANE_RESULT_BUDGET", ""))
    except ValueError:
        budget = 0
    limit = min(_CONTEXT_LIMIT, budget) if budget > 0 else _CONTEXT_LIMIT
    if len(text) > limit:
        marker = "\n[windvane shortened this context]\n"
        if limit < 2 * len(marker):
            text = text[:limit]
        else:
            tail = min(960, limit // 4)
            text = text[:limit - len(marker) - tail] + marker + text[-tail:]
    answer = {"hookEventName": event, field: text}
    if deny:
        answer["permissionDecision"] = "deny"
    return json.dumps({"hookSpecificOutput": answer})


def handle(data: dict) -> str:
    event = data["hook_event_name"]
    if event not in _EVENTS or (data.get("agent_id") and event not in _TOOL_EVENTS and event != "SubagentStart"):
        return ""
    if event == "PostModelRequest" and (data.get("kind") != "sampling"
                                       or data.get("thread_id") != data.get("session_id")):
        return ""
    cwd = Path(_field(data, "cwd"))
    if not cwd.is_absolute() or not cwd.is_dir():
        return ""
    payload = _payload(event, data)
    if not data.get("agent_id") and event != "SessionEnd":
        model = data.get("model")
        payload["codex_model"] = model if isinstance(model, str) and 0 < len(model) <= 256 else ""
    env = {"CLAUDE_PROJECT_DIR": _repo_root(str(cwd)), "CLAUDE_CODE_SESSION_ID": payload["session_id"]}
    # A worker already serving this store can still handle the event. Pass
    # the caller's no-spawn constraint through its existing per-call setting.
    if os.environ.get("WINDVANE_NO_DAEMON", "").strip():
        env["WINDVANE_LIVE_MINE"] = "0"
    previous = {k: os.environ.get(k) for k in env}
    start = Path.cwd()
    buf = io.StringIO()
    try:
        os.environ.update(env)
        with contextlib.redirect_stdout(buf):
            daemon_client.dispatch(_EVENTS[event], json.dumps(payload))
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if Path.cwd() != start:
            os.chdir(start)
    output = _context(event, buf.getvalue())
    if output and not data.get("agent_id"):
        from windvane.codex.status import delivered

        delivered(payload["session_id"], env["CLAUDE_PROJECT_DIR"], output)
    return output


def main() -> None:
    try:
        answer = handle(json.load(sys.stdin.buffer))
        if answer:
            print(answer)
    except (Exception, SystemExit):
        pass


if __name__ == "__main__":
    main()
