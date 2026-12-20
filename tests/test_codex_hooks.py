"""Synthetic Codex command events. Live payload capture is a separate compatibility check."""

import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

import pytest

from windvane import checkpoints as ck, daemon_client
from windvane.codex import hooks
from windvane.codex.session import request_for, session_key
from windvane.events import common


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def project(tmp_path, monkeypatch):
    project = tmp_path / "test project"
    project.mkdir()
    (project / "pyproject.toml").write_bytes(b"[project]\n")
    with monkeypatch.context() as patch:
        patch.setenv("WINDVANE_DIR", str(tmp_path / "test store"))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_LIVE_MINE", "0")
        patch.setenv("WINDVANE_DEFAULT_RULES", "0")
        patch.delenv("WINDVANE_RESULT_BUDGET", raising=False)
        patch.setenv("PLUGIN_ROOT", str(ROOT))
        patch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
        patch.setenv("CLAUDE_CODE_SESSION_ID", "ambient")
        patch.setattr(common, "_session_id", "")
        patch.chdir(tmp_path)
        yield project


def _data(project, event, **kwargs):
    return dict(hook_event_name=event, cwd=str(project), session_id="main", transcript_path=None, **kwargs)


def _run(project, event, **kwargs):
    return hooks.handle(_data(project, event, **kwargs))


def _state():
    with ck.session_scope(session_key("main")):
        return common.load_state()


def _context(output, event):
    body = json.loads(output)
    assert list(body) == ["hookSpecificOutput"]
    block = body["hookSpecificOutput"]
    assert block["hookEventName"] == event
    return block["additionalContext"]


def test_plugin_commands_run_from_project_with_spaces(project):
    config = json.loads((ROOT / "codex" / "hooks.json").read_bytes())["hooks"]
    assert set(config) == set(hooks._EVENTS)
    for event, groups in config.items():
        [group] = groups
        [action] = group["hooks"]
        assert action["type"] == "command" and "matcher" not in group
        for key in ("command", "commandWindows"):
            args = shlex.split(action[key])
            assert args[1:4] == ["-I", "-S", "-c"]
        data = _data(project, event, source="startup", prompt="Read the file", turn_id="turn", trigger="manual")
        if event in ("PreToolUse", "PostToolUse"):
            data.update(tool_use_id="exec-config", tool_name="Bash", tool_input={"command": "echo test"})
        if event == "SubagentStart":
            data["agent_id"] = "child"
        proc = subprocess.run([sys.executable, *args[1:]], cwd=project, capture_output=True, timeout=10,
                              input=json.dumps(data).encode())
        assert proc.returncode == 0 and not proc.stderr
        if event == "SessionStart":
            assert "windvane session started" in _context(proc.stdout, event)
        elif proc.stdout:
            assert event in ("UserPromptSubmit", "SubagentStart")
            _context(proc.stdout, event)
    assert _state()["run"]["end_reason"] == "other"
    assert _state()["codex"]["tools"][-1]["outcome"] == "unknown"


@pytest.mark.parametrize("key", ["command", "commandWindows"])
@pytest.mark.parametrize("failure", ["missing_root", "broken_import"])
def test_plugin_commands_are_silent_if_the_adapter_cannot_load(project, key, failure):
    env = os.environ.copy()
    if failure == "missing_root":
        env.pop("PLUGIN_ROOT")
    else:
        root = project.parent / "broken plugin"
        package = root / "windvane"
        package.mkdir(parents=True)
        (package / "__init__.py").write_bytes(b"raise ImportError('broken installation')\n")
        env["PLUGIN_ROOT"] = str(root)

    config = json.loads((ROOT / "codex" / "hooks.json").read_bytes())["hooks"]
    commands = {action[key] for groups in config.values() for group in groups for action in group["hooks"]}
    for command in commands:
        args = shlex.split(command)
        proc = subprocess.run([sys.executable, *args[1:]], cwd=project, env=env,
                              input=b"{}", capture_output=True, timeout=10)
        assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"", b"")


def test_resume_stop_and_fresh_boundaries(project):
    start = _data(project, "SessionStart", source="startup")
    start["transcript_path"] = str(project / "rollout.jsonl")
    text = _context(hooks.handle(start), "SessionStart")
    assert "statusLine" not in text and "/windvane" not in text
    assert _state()["run"]["codex_transcript_path"] == start["transcript_path"]
    req = request_for("checkpoint", {}, {"threadId": "main"})
    assert Path(req["env"]["CLAUDE_PROJECT_DIR"]).resolve() == project.resolve()
    assert req["env"]["CLAUDE_CODE_SESSION_ID"] == session_key("main")
    for _ in range(2):
        _run(project, "UserPromptSubmit", turn_id="a", prompt="Write tests. password=example-value-1234")
        assert not _run(project, "Stop", turn_id="a", last_assistant_message="Tests ready. password=private-value-1234")
    state = _state()
    assert state["prompts_this_session"] == 1 and state["pressure"]["stops_total"] == 1
    assert "Tests ready" in state["codex"]["last_reply"]
    assert "example-value" not in str(state) and "private-value" not in str(state)
    _run(project, "SessionStart", source="resume")
    assert _state()["prompts_this_session"] == 1
    assert not _run(project, "Stop", turn_id="b", last_assistant_message=None, stop_hook_active=True)
    assert not _run(project, "SessionEnd", reason="other")
    assert _state()["run"]["end_reason"] == "other"
    for boundary in ("clear", "fork"):
        _run(project, "SessionStart", source=boundary)
        assert _state()["prompts_this_session"] == 0 and "codex" not in _state()
        _run(project, "UserPromptSubmit", turn_id="a", prompt="Start again")
        assert _state()["prompts_this_session"] == 1
    assert os.environ["CLAUDE_CODE_SESSION_ID"] == "ambient"
    assert os.environ["CLAUDE_PROJECT_DIR"] == str(project.parent)
    assert not (Path(os.environ["WINDVANE_DIR"]) / "sessions" / "ambient.json").exists()


def test_steer_replaces_prompt_in_the_same_turn_without_replaying_a_retry(project):
    _run(project, "SessionStart", source="startup")
    for text in ("Check the patch", "Wait for review", "Check the patch", "Wait for review"):
        _run(project, "UserPromptSubmit", turn_id="a", prompt=text)
    state = _state()
    assert state["last_prompt"] == "Wait for review"
    assert state["codex"]["first_prompt"] == "Check the patch"
    assert state["prompts_this_session"] == 2
    _run(project, "UserPromptSubmit", turn_id="a", prompt="Child only", agent_id="child")
    assert _state() == state
    _run(project, "UserPromptSubmit", turn_id="b", prompt="Wait for review")
    _run(project, "UserPromptSubmit", turn_id="a", prompt="Check the patch")
    assert _state()["prompts_this_session"] == 3
    assert _state()["last_prompt"] == "Wait for review"


def test_prompt_records_host_permission_mode_without_inferring_it_from_text(project):
    _run(project, "SessionStart", source="startup")
    _run(project, "UserPromptSubmit", turn_id="a", prompt="Approved", permission_mode="never")
    assert _state()["run"]["permission_mode"] == "never"


def test_revised_stop_updates_the_reply_once_without_counting_another_turn(project):
    _run(project, "SessionStart", source="startup")
    _run(project, "UserPromptSubmit", turn_id="one", prompt="Check the patch")
    _run(project, "Stop", turn_id="one", last_assistant_message="First pass")
    first = _state()
    _run(project, "Stop", turn_id="one", last_assistant_message="Final pass", stop_hook_active=True)
    revised = _state()
    assert revised["codex"]["last_reply"] == "Final pass"
    assert revised["pressure"]["stops_total"] == 1
    assert revised["last_session_end"] == first["last_session_end"]
    assert revised["stall"] == first["stall"]
    _run(project, "Stop", turn_id="one", last_assistant_message="First pass")
    _run(project, "Stop", turn_id="one", last_assistant_message="Final pass", stop_hook_active=True)
    assert _state() == revised


def test_revised_stop_bridges_lag_until_a_newer_final_reply_lands(project):
    from windvane import draft

    path = project / "rollout.jsonl"
    header = {"type": "session_meta", "payload": {"id": "main", "cwd": str(project)}}
    context = {"type": "turn_context", "payload": {"turn_id": "one"}}

    def capture(timestamp, text):
        final = {"type": "event_msg", "timestamp": timestamp, "payload": {
            "type": "item_completed", "turn_id": "one", "item": {"type": "AgentMessage",
            "phase": "final_answer", "content": [{"type": "Text", "text": text}]}}}
        path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in (header, context, final)))
        record = draft.draft(str(project), session_key("main"), str(path), _state())
        return record["handoff_summary"]

    _run(project, "SessionStart", source="startup")
    _run(project, "UserPromptSubmit", turn_id="one", prompt="Check the patch")
    _run(project, "Stop", turn_id="one", last_assistant_message="Next: check the patch.")
    _run(project, "Stop", turn_id="one", last_assistant_message="Next: run the tests.")
    assert capture("2020-01-01T00:00:00Z", "Next: check the patch.") == "Next: run the tests."
    assert capture("2099-01-01T00:00:00Z", "Next: review the tests.") == "Next: review the tests."


def test_late_revisions_to_an_older_turn_cannot_displace_the_latest_turn(project):
    _run(project, "SessionStart", source="startup")
    for turn in ("first", "second"):
        _run(project, "UserPromptSubmit", turn_id=turn, prompt=turn)
        _run(project, "Stop", turn_id=turn, last_assistant_message=turn)
    _run(project, "UserPromptSubmit", turn_id="first", prompt="Stale steer")
    _run(project, "Stop", turn_id="first", last_assistant_message="Stale revision")
    state = _state()
    assert state["codex"]["last_reply"] == state["last_prompt"] == "second"
    assert state["pressure"]["stops_total"] == state["prompts_this_session"] == 2


def test_tool_project_survives_stop_until_session_end(project):
    # A shared MCP process may be running from a different project.
    assert Path.cwd() != project
    _run(project, "SessionStart", source="startup")
    _run(project, "UserPromptSubmit", turn_id="a", prompt="Review the release")
    _run(project, "Stop", turn_id="a", last_assistant_message="Reviewed the notes.")
    _run(project, "UserPromptSubmit", turn_id="b", prompt="Save the next step")
    request = request_for("checkpoint", {"operation": "save"}, {"threadId": "main"})
    assert Path(request["env"]["CLAUDE_PROJECT_DIR"]).resolve() == project.resolve()
    _run(project, "SessionEnd", reason="other")
    assert not _state()["active_project"]


def test_compact_and_child_restore_rules_and_the_parents_own_save(project):
    ring = ck.register_project_ring(str(project))
    rule = "Check the migration before changing the schema."
    (project / "CLAUDE.md").write_bytes(rule.encode())
    entries = [{"id": "r1", "category": "rule", "content": rule, "created_at": time.time(), "relevance": 9}]
    (ring / "memory.json").write_bytes(json.dumps({"entries": entries}).encode())
    start = _context(_run(project, "SessionStart", source="startup"), "SessionStart")
    assert rule in start
    for sid, title in ((session_key("main"), "Parent work"), ("other", "Unrelated work")):
        with ck.session_scope(sid):
            ck.ContextGuard().save_checkpoint(title, "Run checks", [], ["Run checks"], [], project_path=str(project))
    assert not _run(project, "PreCompact", trigger="manual")
    assert not _run(project, "PostCompact", trigger="manual")
    banner = _context(_run(project, "SessionStart", source="compact"), "SessionStart")
    assert "Parent work" in banner and rule in banner and "Unrelated work" not in banner
    before = _state()
    child = _context(_run(project, "SubagentStart", agent_id="child", agent_type="worker"), "SubagentStart")
    assert "Parent work" in child and rule in child and "Unrelated work" not in child
    assert not _run(project, "Stop", agent_id="child", last_assistant_message="Child only")
    assert _state() == before and Path.cwd() == project.parent
    assert not (Path(os.environ["WINDVANE_DIR"]) / "sessions" / "child.json").exists()


def test_missing_precompact_shows_a_labelled_project_fallback(project):
    with ck.session_scope("another"):
        ck.ContextGuard().save_checkpoint("Other session", "Run checks", [], [], [], project_path=str(project))
    banner = _context(_run(project, "SessionStart", source="compact"), "SessionStart")
    child = _context(_run(project, "SubagentStart", agent_id="child"), "SubagentStart")
    for text in (banner, child):
        assert "Other session" in text and "saved in Claude Code" in text
        assert "another session's" in text


@pytest.mark.parametrize("bad", [b"{", b"null", b"[]", b"{}", b'{"hook_event_name":"SessionStart"}',
                                 b'{"hook_event_name":"unknown"}'])
def test_invalid_stdin_is_silent(project, monkeypatch, capsys, bad):
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(bad)))
        hooks.main()
    assert capsys.readouterr().out == ""
    assert not Path(os.environ["WINDVANE_DIR"]).exists()


def test_invalid_identity_and_interrupted_dispatch_are_silent(project, monkeypatch, capsys):
    def broken(*args):
        print("partial response")
        raise TimeoutError()

    with monkeypatch.context() as patch:
        patch.setattr(daemon_client, "dispatch", broken)
        for sid in (None, "", 1, "main"):
            event = _data(project, "SessionStart", source="startup")
            event["session_id"] = sid
            patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(event).encode())))
            hooks.main()
    assert capsys.readouterr().out == ""
    assert os.environ["CLAUDE_CODE_SESSION_ID"] == "ambient"


def test_codex_events_cannot_be_mistaken_for_claude_events_by_an_older_daemon(project, monkeypatch):
    sent = []
    dispatch = daemon_client.dispatch

    def record(event, payload):
        sent.append(event)
        dispatch(event, payload)

    with monkeypatch.context() as patch:
        patch.setattr(daemon_client, "dispatch", record)
        _run(project, "SessionStart", source="startup")
        _run(project, "UserPromptSubmit", prompt="Check the parser and report any errors")
        _run(project, "SubagentStart", agent_id="child")
        _run(project, "Stop", last_assistant_message="Finished checking the parser.")
        _run(project, "PreCompact", trigger="auto")
        assert _state()["compact_draft"]["trigger"] == "auto"
        _run(project, "PostCompact", trigger="auto")
        assert _state()["pressure"]["cycle"] == 1
        _run(project, "SessionEnd")
    assert sent == [
        "codex_session_start_json", "codex_prompt_json", "codex_subagent_start_json",
        "codex_stop_json", "codex_pre_compact_json", "codex_post_compact_json", "codex_session_end_json",
    ]
    assert daemon_client.DAEMON_EVENTS.intersection(sent) == {"codex_prompt_json"}


def test_prompt_uses_client_and_lost_reply_is_not_replayed(project, monkeypatch):
    seen = []

    def sent(event, raw):
        seen.append((event, json.loads(raw)["session_id"]))
        return True  # sent but no reply

    with monkeypatch.context() as patch:
        patch.setattr(daemon_client, "_try_daemon", sent)
        assert _run(project, "UserPromptSubmit", prompt="Check it") == ""
    assert seen == [("codex_prompt_json", session_key("main"))]
    assert not Path(os.environ["WINDVANE_DIR"]).exists()


def test_only_bounded_redacted_context_can_leave_the_hook(project, monkeypatch):
    def noisy(*args):
        print(json.dumps({"decision": "block", "continue": False, "hookSpecificOutput": {
            "hookEventName": "SessionStart", "additionalContext": "password=private-value-1234 " + "x" * 20000,
        }}))

    with monkeypatch.context() as patch:
        patch.setattr(daemon_client, "dispatch", noisy)
        text = _context(_run(project, "SessionStart", source="startup"), "SessionStart")
        assert len(text) <= hooks._CONTEXT_LIMIT and "private-value" not in text
        patch.setenv("WINDVANE_RESULT_BUDGET", "64")
        assert len(_context(_run(project, "SessionStart", source="startup"), "SessionStart")) <= 64
        assert not _run(project, "UserPromptSubmit", prompt="Check")
        assert not _run(project, "Stop", last_assistant_message="Done")
        assert not _run(project, "PreCompact", trigger="auto")


def test_seed_rules_without_creating_claude_files(project, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("WINDVANE_DEFAULT_RULES", "1")
        patch.setenv("WINDVANE_STRUCTURE", "1")
        text = _context(_run(project, "SessionStart", source="startup"), "SessionStart")
    assert "Rules seeded" in text and "Rules (" in text
    assert not (project / "CLAUDE.md").exists()


def test_first_prompt_recovers_when_start_was_missed(project):
    with ck.session_scope("sibling"):
        common.mark_session_started(str(project))
    first = _run(project, "UserPromptSubmit", turn_id="t", prompt="Recover the project")
    assert "auto-started" in _context(first, "UserPromptSubmit")
    assert _state()["codex"]["first_prompt"] == "Recover the project"
    assert _state()["prompts_this_session"] == 1
    assert not _run(project, "UserPromptSubmit", turn_id="t", prompt="Recover the project")
    assert _state()["prompts_this_session"] == 1
