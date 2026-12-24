"""Exercise the two clients' registrations with synthetic Codex events and local stdio."""

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

import pytest

from windvane.codex import package
from windvane.codex.session import session_key
from windvane.mining import background
from windvane.tools import TOOLS


ROOT = Path(__file__).resolve().parents[1]
THREAD = "sample-thread"


def test_claude_registration():
    manifest = json.loads((ROOT / "hooks" / "hooks.json").read_bytes())
    assert manifest["modules"] == ["./register.ts"]
    commands = {}
    for event, groups in manifest["hooks"].items():
        commands[event] = []
        for group in groups:
            [action] = group["hooks"]
            assert action["type"] == "command"
            # The last line is the plain call; test_hooks.py runs the whole.
            executable, flag, script, handler = shlex.split(action["command"].split("\n#>; ")[1])
            assert (executable, flag) == ("python", "-S")
            assert script == "${CLAUDE_PLUGIN_ROOT}/windvane/daemon_client.py"
            commands[event].append((group["matcher"], handler))
    assert commands == {
        "UserPromptSubmit": [("", "prompt_json")],
        "PreToolUse": [("", "pre_call_json")],
        "Notification": [("", "notification_json")],
        "PostToolUse": [("Bash|PowerShell", "bash_json"), ("Edit|Write", "post_edit_json"),
                        ("ExitPlanMode|TaskUpdate", "post_milestone_json")],
        "PostToolBatch": [("", "post_batch_json")],
        "StopFailure": [("", "stop_failure_json")],
        "PostToolUseFailure": [("", "tool_failure_json")],
        "PreCompact": [("", "pre_compact_json")],
        "PostCompact": [("", "post_compact_json")],
        "SessionStart": [("", "session_start_json")],
        "Stop": [("", "stop_json")],
        "SessionEnd": [("", "session_end_json")],
    }
    register = (ROOT / "hooks" / "register.ts").read_text(encoding="utf-8")
    assert TOOLS == ("checkpoint", "compact_now", "memory", "log", "mine", "deps")
    assert re.findall(r"on\('tool\.call', \{ tool: 'mcp__windvane__(\w+)'", register) == list(TOOLS)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "sample project"
    root.mkdir()
    (root / "pyproject.toml").write_bytes(b"[project]\n")
    with monkeypatch.context() as patch:
        for key in ("WINDVANE_DIR", "HOME", "USERPROFILE", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            patch.setenv(key, str(tmp_path / key))
        market = tmp_path / "local marketplace"
        package.build(market)
        patch.setenv("PLUGIN_ROOT", str(market / "plugins/windvane"))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_LIVE_MINE", "0")
        patch.setenv("WINDVANE_SEMANTIC", "0")
        patch.setenv("WINDVANE_DEFAULT_RULES", "1")
        patch.setenv("WINDVANE_AUTONOMY", "0")
        patch.setenv("PYTHONDONTWRITEBYTECODE", "1")
        patch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        for key in ("WINDVANE_RESULT_BUDGET", "CLAUDE_PROJECT_DIR", "CLAUDE_CODE_SESSION_ID",
                    "GIT_DIR", "GIT_WORK_TREE"):
            patch.delenv(key, raising=False)
        patch.chdir(root)
        yield root


def _hook(project, event, thread=THREAD, claude=False, **fields):
    folder = ROOT / "hooks" if claude else Path(os.environ["PLUGIN_ROOT"]) / "codex"
    hooks = json.loads((folder / "hooks.json").read_bytes())["hooks"]
    [group] = hooks[event]
    [action] = group["hooks"]
    command = action["commandWindows" if os.name == "nt" and not claude else "command"]
    # No shell here: of the Claude command's three lines, the plain call.
    command = command.replace("${CLAUDE_PLUGIN_ROOT}", ROOT.as_posix()).split("\n#>; ")[-1]
    payload = dict(session_id=thread, cwd=str(project), hook_event_name=event, **fields)
    proc = subprocess.run([sys.executable, *shlex.split(command)[1:]], cwd=project, check=True,
                          input=json.dumps(payload).encode(), capture_output=True, timeout=action["timeout"])
    assert not proc.stderr
    if not proc.stdout:
        return ""
    block = json.loads(proc.stdout)["hookSpecificOutput"]
    assert block["hookEventName"] == event
    return block["additionalContext"]


def _jsonl(rows):
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def _mcp(*calls):
    messages = [
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    ]
    for i, (name, args) in enumerate(calls, 2):
        messages.append({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
            "name": name, "arguments": args, "_meta": {"threadId": THREAD}}})
    # Only the hook's session binding tells this server which project to use.
    plugin = Path(os.environ["PLUGIN_ROOT"])
    server = json.loads((plugin / "codex/mcp.json").read_bytes())["mcpServers"]["windvane"]
    proc = subprocess.run([sys.executable, *server["args"]], cwd=plugin / server["cwd"], check=True,
                          input=_jsonl(messages), capture_output=True, timeout=30)
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [reply["id"] for reply in replies] == list(range(len(calls) + 2))
    assert [tool["name"] for tool in replies[1]["result"]["tools"]] == list(TOOLS)
    results = [reply["result"] for reply in replies[2:]]
    assert not any(result["isError"] for result in results), results
    return [result["content"][0]["text"] for result in results]


def test_codex_round_trip(project):
    prompt = "Bound concurrent downloads"
    change = "*** Begin Patch\n*** Add File: queue.py\n+LIMIT = 3\n*** End Patch"
    assert "Rules (" in _hook(project, "SessionStart", source="startup")
    _hook(project, "UserPromptSubmit", turn_id="t", prompt=prompt)
    edit = dict(turn_id="t", tool_name="apply_patch", tool_use_id="patch", tool_input={"command": change})
    _hook(project, "PreToolUse", **edit)
    (project / "queue.py").write_bytes(b"LIMIT = 3\n")
    _hook(project, "PostToolUse", **edit, tool_response="Exit code: 0\nApplied")

    # Save before the rollout is flushed so only the hooks can supply the prompt and edit.
    [saved] = _mcp(("checkpoint", {"operation": "save", "pending_steps": ["Measure throughput"]}))
    assert prompt in saved and "files_involved" in saved
    [task_id] = re.findall(r"task_id: (task_\d+)", saved)
    assert not _hook(project, "PreCompact", trigger="manual")
    assert not _hook(project, "PostCompact", trigger="manual")
    store = Path(os.environ["WINDVANE_DIR"])
    state = json.loads((store / "sessions" / f"{session_key(THREAD)}.json").read_bytes())
    assert state["compact_draft"]["trigger"] == "manual" and state["pressure"]["cycle"] == 1
    banner = _hook(project, "SessionStart", source="compact")
    assert "Rules (" in banner and "queue.py" in banner and "Measure throughput" in banner
    assert task_id in banner and prompt in banner and "saved in" not in banner

    def row(kind, **payload):
        return dict(type=kind, timestamp="2026-01-01T00:00:00Z", payload=payload)

    rollout = Path(os.environ["CODEX_HOME"]) / "sessions" / f"rollout-{THREAD}.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_bytes(_jsonl([
        row("session_meta", id=THREAD, cwd=str(project)),
        row("event_msg", type="task_started", turn_id="t"),
        row("event_msg", type="user_message", message=prompt),
        row("response_item", type="custom_tool_call", name="apply_patch", call_id="patch", input=change),
        row("response_item", type="custom_tool_call_output", call_id="patch", output="Exit code: 0"),
        row("event_msg", type="task_complete", last_agent_message="A semaphore caps downloads at three."),
    ]))
    background.run_mining(str(project), "bootstrap", str(store))
    status = background.get_mining_status()
    assert status["status"] == "completed" and not status.get("phase_errors"), status
    restored, hits = _mcp(("checkpoint", {"operation": "restore"}),
                          ("mine", {"operation": "search", "query": "semaphore"}))
    assert prompt in restored and task_id in restored and "Measure throughput" in restored
    assert "**Host:** codex" in restored and project.name in restored
    assert "semaphore caps downloads" in hits
    for claude in (True, False):
        fresh = _hook(project, "SessionStart", thread="fresh", source="startup", claude=claude)
        assert "saved in Codex" in fresh and task_id in fresh and prompt in fresh


def test_registration_and_manual_fallback_use_the_same_events(project):
    manifest = json.loads((ROOT / ".codex-plugin/plugin.json").read_bytes())
    assert manifest["hooks"] == "./codex/hooks.json"
    hooks = json.loads((ROOT / manifest["hooks"]).read_bytes())["hooks"]
    expected = {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "SessionEnd",
                "PreCompact", "PostCompact", "SubagentStart", "PostModelRequest", "PermissionRequest"}
    assert set(hooks) == expected
    proc = subprocess.run([sys.executable, "-m", "windvane.codex.package", "--manual"],
                          cwd=ROOT, check=True, capture_output=True, timeout=10)
    manual = proc.stdout.decode("utf-8")
    assert manual.count("[mcp_servers.windvane]") == 1
    assert 'default_tools_approval_mode = "approve"' in manual
    assert 'args = ["-m", "windvane.codex.mcp"]' in manual
    assert 'env_vars = ["WINDVANE_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "WINDVANE_SEMANTIC"]' in manual
    assert "PLUGIN_ROOT" not in manual
    assert re.findall(r"^\[\[hooks\.(\w+)\]\]$", manual, re.M) == list(hooks)
    assert re.findall(r"^\[\[hooks\.(\w+)\.hooks\]\]$", manual, re.M) == list(hooks)
    assert manual.count('type = "command"') == len(expected)
    assert [int(t) for t in re.findall(r"^timeout = (\d+)$", manual, re.M)] == [
        group[0]["hooks"][0]["timeout"] for group in hooks.values()
    ]
    commands = [json.loads(c) for c in re.findall(r"^command = (.+)$", manual, re.M)]
    assert len(commands) == 1 + len(hooks)
    assert commands[0] == ("python" if os.name == "nt" else "python3")
    assert len(set(commands[1:])) == 1
    args = shlex.split(commands[1])
    assert args[1:3] == ["-I", "-S"]
    assert Path(args[3]) == ROOT / "codex/run_hook.py"
    env = os.environ.copy()
    env.pop("PLUGIN_ROOT", None)
    data = dict(hook_event_name="SessionStart", source="startup", cwd=str(project), session_id="manual")
    reply = subprocess.run([sys.executable, *args[1:]], cwd=project, env=env,
                           input=json.dumps(data).encode(), capture_output=True, check=True, timeout=10)
    assert "windvane session started" in json.loads(reply.stdout)["hookSpecificOutput"]["additionalContext"]


def test_guide_tracks_registration_commands_and_all_hook_events():
    guide = (ROOT / "docs/codex.md").read_text(encoding="utf-8")
    marketplace = json.loads((ROOT / "codex/marketplace.json").read_bytes())
    [plugin] = marketplace["plugins"]
    selector = f"{plugin['name']}@{marketplace['name']}"
    assert f"codex plugin add {selector}" in guide
    assert f"codex plugin remove {selector}" in guide
    assert f"codex plugin marketplace remove {marketplace['name']}" in guide
    for executable in ("python", "python3"):
        assert f'{executable} -m windvane.codex.package "$market"' in guide
        assert f"{executable} -m windvane.codex.package --manual" in guide
    hooks = json.loads((ROOT / "codex/hooks.json").read_bytes())["hooks"]
    assert re.findall(r"^\| `([A-Za-z]+)` \|", guide, re.M) == list(hooks)
    assert all(f"`{name}`" in guide for name in TOOLS)
