"""Codex delivers staged reminders through the next root prompt or tool."""

from datetime import datetime, timezone
import json
import time

import pytest

from windvane import pressure
from windvane.codex import hooks


@pytest.fixture
def project(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        for key in ("HOME", "USERPROFILE", "WINDVANE_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            patch.setenv(key, str(tmp_path / key))
        for key in ("LIVE_MINE", "DEFAULT_RULES", "SEMANTIC", "AUTONOMY"):
            patch.setenv("WINDVANE_" + key, "0")
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        for key in ("ALERT_COMMAND", "CHECKPOINT_CADENCE", "BUDGET_FIVE_HOUR_PCT", "BUDGET_SEVEN_DAY_PCT",
                    "BUDGET_PCT", "STALL_TURNS", "STALL_DECAY", "STRIKE_CAP"):
            patch.delenv("WINDVANE_" + key, raising=False)
        root = tmp_path / "project"
        root.mkdir()
        (root / "pyproject.toml").write_bytes(b"[project]\n")
        patch.chdir(root)
        yield root


def hook(project, event, turn="one", **fields):
    data = dict(hook_event_name=event, cwd=str(project), session_id="root", model="fixture",
                turn_id=turn, transcript_path=str(project / "rollout.jsonl"))
    out = hooks.handle({**data, **fields})
    if not out:
        return ""
    block = json.loads(out)["hookSpecificOutput"]
    assert block["hookEventName"] == event
    return block.get("additionalContext") or block["permissionDecisionReason"]


def tool(project, call, turn="one", **fields):
    data = dict(tool_use_id=call, tool_name="mcp__fixture__fetch",
                tool_input={}, tool_response={"content": []})
    return hook(project, "PostToolUse", turn, **{**data, **fields})


def plugin_options(project, **options):
    settings = project.parent / "CLAUDE_CONFIG_DIR" / "settings.json"
    settings.parent.mkdir(exist_ok=True)
    settings.write_bytes(json.dumps({"pluginConfigs": {"windvane@local": {"options": options}}}).encode())


def test_plugin_cadence_fires_on_the_same_turn_in_both_hosts(project):
    plugin_options(project, checkpoint_cadence=2)
    hook(project, "SessionStart", source="startup")
    claude = {}
    for count, turn in enumerate(("one", "two"), 1):
        pressure.pressure_state(claude)["stops_since_checkpoint"] = count
        text, _ = pressure.nudge(claude, "claude", str(project))
        assert text == (pressure.cadence_text(2) if count == 2 else "")
        hook(project, "Stop", turn)
        assert ("Checkpoint fallback" in tool(project, turn, turn)) == (count == 2)


def test_cadence_works_without_fill_and_rearms_once_per_interval(project, monkeypatch):
    monkeypatch.setenv("WINDVANE_CHECKPOINT_CADENCE", "2")
    hook(project, "SessionStart", source="startup")
    for first, second in (("one", "two"), ("three", "four")):
        hook(project, "Stop", first)
        assert "Checkpoint fallback" not in tool(project, first, first)
        hook(project, "Stop", second)
        assert "Checkpoint fallback" not in tool(project, second, second, agent_id="child")
        text = hook(project, "UserPromptSubmit", "after-" + second, prompt="Continue")
        assert "Checkpoint fallback" in text and "2 turns" in text
        assert "Checkpoint fallback" not in tool(project, second, second)
        assert "Claude" not in text and "compact_now" not in text and "TaskUpdate" not in text


def test_confirmed_completion_reaches_the_next_root_tool_once(project):
    hook(project, "SessionStart", source="startup")
    message = "Phase 1 is built and verified."
    hook(project, "Stop", last_assistant_message=message)
    assert "closed a step" not in tool(project, "plain", "two")
    tool(project, "delegate", "two", tool_name="collaborationspawn_agent",
         tool_response={"task_name": "verify"})
    hook(project, "Stop", "two", last_assistant_message=message)
    assert "closed a step" not in tool(project, "other", "three", agent_id="child")
    text = tool(project, "next", "three")
    assert "Last turn you closed a step" in text and "Phase 1" in text
    assert "closed a step" not in tool(project, "later", "three")


def plan(project, call, turn, status, *, response="Plan updated"):
    steps = [{"step": "Verify fixtures", "status": status}]
    return tool(project, call, turn, tool_name="update_plan",
                tool_input={"plan": steps}, tool_response=response)


def test_only_confirmed_plan_transitions_stage_a_reminder_after_stop(project):
    hook(project, "SessionStart", source="startup")
    plan(project, "initial", "one", "completed")
    hook(project, "Stop", "one")
    assert "marked a task" not in plan(project, "open", "two", "in_progress")
    plan(project, "unverified", "two", "completed", response="Unknown")
    hook(project, "Stop", "two")
    assert "marked a task" not in tool(project, "read", "three")
    assert "marked a task" not in plan(project, "confirmed", "three", "completed")
    assert "marked a task" not in tool(project, "check", "three")
    hook(project, "Stop", "three")
    text = hook(project, "UserPromptSubmit", "four", prompt="Continue")
    assert "You marked a task done" in text and "Verify fixtures" in text
    plan(project, "unchanged", "four", "completed")
    hook(project, "Stop", "four")
    assert "marked a task" not in tool(project, "read-again", "five")


def record_budget(project, first, second=None):
    rows = [{"type": "session_meta", "payload": {"id": "root", "cwd": str(project)}},
            {"type": "event_msg", "timestamp": datetime.now(timezone.utc).isoformat(),
             "payload": {"type": "token_count", "info": None, "rate_limits": {
                 "primary": first, "secondary": second, "plan_type": "private"}}}]
    (project / "rollout.jsonl").write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))


@pytest.mark.parametrize("key,minutes,kind", [
    ("budget_five_hour_pct", 300, "five_hour"),
    ("budget_seven_day_pct", 10_080, "seven_day"),
    ("budget_pct", 45, "45_minute"),
])
def test_plugin_budget_matches_claude_at_the_threshold(project, key, minutes, kind):
    plugin_options(project, **{key: 77})
    hook(project, "SessionStart", source="startup")
    reset = int(time.time()) + 3600
    claude = {}
    for pct in (76, 77):
        mirror = {"rate_limits": {kind: {"pct": pct, "resets_at": reset}}}
        expected = [pressure.budget_text(kind, pct, reset)] if pct == 77 else []
        assert pressure.budget_nudges(claude, mirror, str(project)) == expected
        record_budget(project, {"window_minutes": minutes, "used_percent": pct, "resets_at": reset})
        assert ("Usage budget" in tool(project, f"read-{pct}")) == (pct == 77)


def test_duration_not_slot_and_reset_control_budget_delivery(project, monkeypatch):
    monkeypatch.setenv("WINDVANE_BUDGET_FIVE_HOUR_PCT", "75")
    monkeypatch.setenv("WINDVANE_BUDGET_SEVEN_DAY_PCT", "85")
    monkeypatch.setenv("WINDVANE_BUDGET_PCT", "65")
    reset = int(time.time()) + 3600
    hook(project, "SessionStart", source="startup")

    weekly = {"window_minutes": 10_080, "used_percent": 85, "resets_at": reset}
    short = {"window_minutes": 300, "used_percent": 75, "resets_at": reset + 42}
    record_budget(project, weekly, short)
    assert "Usage budget" not in tool(project, "child", agent_id="child")
    first = tool(project, "real")
    assert "7-day window" in first and "5-hour window" in first and first.count("Usage budget") == 2
    assert not any(name in first for name in ("Claude", "Monitor", "ScheduleWakeup", "private"))
    record_budget(project, short, weekly)
    assert "Usage budget" not in hook(project, "UserPromptSubmit", prompt="Continue")
    record_budget(project, dict(weekly, resets_at=reset + 60), dict(short, window_minutes=45, used_percent=65))
    second = tool(project, "later")
    assert "7-day window" in second and "45-minute window" in second
    assert "Usage budget" not in tool(project, "duplicate")


def test_plugin_stall_turns_sets_the_first_strike(project, monkeypatch):
    monkeypatch.setenv("WINDVANE_AUTONOMY", "1")
    plugin_options(project, stall_turns=2)
    hook(project, "SessionStart", source="startup")
    tool(project, "read", "one")
    hook(project, "Stop", "one")
    assert "Strike" not in tool(project, "read-again", "two")
    hook(project, "Stop", "two")
    assert "Strike 1 of 3" in tool(project, "check", "three")


def test_plugin_stall_decay_removes_a_strike_after_progress(project, monkeypatch):
    monkeypatch.setenv("WINDVANE_AUTONOMY", "1")
    plugin_options(project, stall_turns=1, stall_decay=1)
    hook(project, "SessionStart", source="startup")
    tool(project, "read", "one")
    hook(project, "Stop", "one")
    patch = {"command": "*** Begin Patch\n*** Add File: result.txt\n+done\n*** End Patch"}
    text = tool(project, "write", "two", tool_name="apply_patch", tool_input=patch, tool_response="Exit code: 0")
    assert "Strike 1 of 3" in text
    hook(project, "Stop", "two")
    tool(project, "read-again", "three")
    hook(project, "Stop", "three")
    assert "Strike 1 of 3" in tool(project, "check", "four")


def test_plugin_strike_cap_halts_an_unattended_run(project, monkeypatch):
    monkeypatch.setenv("WINDVANE_AUTONOMY", "1")
    plugin_options(project, stall_turns=1, strike_cap=1)
    hook(project, "SessionStart", source="startup")
    tool(project, "read")
    hook(project, "Stop")
    assert "HALTED" in hook(project, "UserPromptSubmit", "two", prompt="Continue")


def test_unattended_strikes_reach_the_root_once_and_halt_can_be_released(project, monkeypatch):
    from windvane import checkpoints
    from windvane.codex.session import session_key

    monkeypatch.setenv("WINDVANE_AUTONOMY", "1")
    monkeypatch.setenv("WINDVANE_STALL_TURNS", "1")
    monkeypatch.setenv("WINDVANE_STRIKE_CAP", "3")
    assert "AUTONOMY MODE" in hook(project, "SessionStart", source="startup")
    with checkpoints.session_scope(session_key("root")):
        checkpoints.ContextGuard().save_checkpoint(task_description="Check the data model", current_step="Review",
                                                  files_involved=[], completed_steps=[], pending_steps=[],
                                                  project_path=str(project))
    tool(project, "read", "one")
    hook(project, "Stop", "one")
    assert "Strike" not in tool(project, "helper", "two", agent_id="child")
    first = hook(project, "UserPromptSubmit", "two", prompt="Continue")
    assert "Strike 1 of 3" in first
    assert "Strike" not in tool(project, "read-again", "two")
    hook(project, "Stop", "two")
    second = tool(project, "lookup", "three")
    assert "Strike 2 of 3" in second and "Check the data model" in second
    hook(project, "Stop", "three")
    stopped = hook(project, "UserPromptSubmit", "four", prompt="Continue")
    assert "HALTED" in stopped and "checkpoint" in stopped and "release" in stopped
    assert "HALTED" not in hook(project, "UserPromptSubmit", "four", prompt="Status")
    denied = hook(project, "PreToolUse", "four", tool_name="Bash",
                  tool_use_id="test", tool_input={"command": "echo sample"})
    assert "halt" in denied.lower() and "release" in denied
    for name in ("ScheduleWakeup", "PushNotification", "SendMessage", "Monitor", "/goal", "Claude Code"):
        assert name not in first + second + stopped + denied
    assert not hook(project, "PreToolUse", "four", tool_name="mcp__windvane__checkpoint",
                    tool_use_id="save", tool_input={"operation": "save"})
    from windvane import stall

    with checkpoints.session_scope(session_key("root")):
        assert stall.main(["release", session_key("root")]) == 0
    assert not hook(project, "PreToolUse", "five", tool_name="Bash",
                    tool_use_id="resumed", tool_input={"command": "echo sample"})


def test_attended_runs_never_emit_staged_strikes(project, monkeypatch):
    monkeypatch.setenv("WINDVANE_STALL_TURNS", "1")
    assert "AUTONOMY MODE" not in hook(project, "SessionStart", source="startup")
    tool(project, "read")
    hook(project, "Stop")
    assert "Strike" not in tool(project, "lookup", "two")
    monkeypatch.setenv("WINDVANE_AUTONOMY", "1")
    assert "Strike" not in tool(project, "second", "two")


@pytest.mark.parametrize("name", ["checkpoint", "compact_now"])
def test_deliberate_save_answers_a_milestone_and_resets_cadence(project, monkeypatch, name):
    from windvane.codex.session import request_for
    from windvane.codex.transport import dispatch

    monkeypatch.setenv("WINDVANE_CHECKPOINT_CADENCE", "1")
    hook(project, "SessionStart", source="startup")
    hook(project, "UserPromptSubmit", prompt="Verify fixture results")
    plan(project, "open", "one", "in_progress")
    plan(project, "closed", "one", "completed")
    saved = dispatch(request_for(name, {}, {"threadId": "root"}))
    assert not saved["isError"]
    hook(project, "Stop", "one")
    after_save = tool(project, "read", "two")
    assert "Checkpoint fallback" not in after_save and "marked a task" not in after_save
    hook(project, "Stop", "two")
    assert "Checkpoint fallback" in tool(project, "read-again", "three")


def test_releasing_before_the_next_prompt_drops_stale_halt_and_strike(project, monkeypatch):
    from windvane import checkpoints, stall
    from windvane.codex.session import session_key

    monkeypatch.setenv("WINDVANE_AUTONOMY", "1")
    monkeypatch.setenv("WINDVANE_STALL_TURNS", "1")
    monkeypatch.setenv("WINDVANE_STRIKE_CAP", "1")
    hook(project, "SessionStart", source="startup")
    tool(project, "inspect")
    hook(project, "Stop")
    with checkpoints.session_scope(session_key("root")):
        assert stall.main(["release", session_key("root")]) == 0
    text = hook(project, "UserPromptSubmit", "two", prompt="Continue")
    assert "HALTED" not in text and "Strike" not in text
