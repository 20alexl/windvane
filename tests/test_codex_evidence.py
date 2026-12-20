"""Bounded observations from private 0.179.0 probes. No live account or notifier."""

import json

import pytest

from windvane import checkpoints, config, report
from windvane.codex import hooks
from windvane.codex.session import session_key
from windvane.events import common


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "pyproject.toml").touch()
    with monkeypatch.context() as patch:
        for key in ("HOME", "USERPROFILE", "CODEX_HOME", "WINDVANE_DIR", "CLAUDE_CONFIG_DIR"):
            patch.setenv(key, str(tmp_path / key))
        for key in ("AUTONOMY", "LIVE_MINE", "SEMANTIC", "DEFAULT_RULES", "RUN_REPORTS_IN_PROJECT"):
            patch.setenv("WINDVANE_" + key, "0")
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_GOAL_TURN_CAP", "1")
        patch.delenv("WINDVANE_ALERT_COMMAND", raising=False)
        patch.chdir(root)
        event(root, "SessionStart", source="startup")
        yield root


SID = session_key("root")


def event(project, name, **extra):
    data = dict(hook_event_name=name, session_id="root", cwd=str(project),
                transcript_path=str(project / "sample.jsonl"), turn_id="t")
    return hooks.handle({**data, **extra})


def state():
    with checkpoints.session_scope(SID):
        return common.load_state()


def write(project, *events, owner="root", name="sample.jsonl"):
    rows = [dict(type="session_meta", payload=dict(id=owner, cwd=str(project)))]
    rows += [dict(type="event_msg", payload=e) for e in events]
    path = project / name
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))
    return str(path)


def goal(label, status="active"):
    return dict(type="thread_goal_updated", threadId="root",
                goal=dict(threadId="root", objective=label, status=status, updatedAt=100))


@pytest.mark.parametrize("status", ["active", "paused", "complete"])
def test_goal_is_only_a_redacted_observation_even_after_an_unrecorded_clear(project, status):
    write(project, goal("old"), goal("Review row counts password=" + "x" * 24, status))
    event(project, "UserPromptSubmit", prompt="Continue")
    event(project, "Stop", last_assistant_message="Looking")
    current = state()
    assert not config.autonomy_on(current, str(project))
    assert not current.get("stall", {}).get("halted")
    data = report.collect(SID, str(project), current)
    assert data["codex"]["last_goal"]["status"] == status
    assert not data["autorun"] and not data["goal_outcome"]
    text = report.render_md(data)
    assert "Last recorded goal" in text and "Review row counts" in text and "x" * 24 not in text
    event(project, "SessionEnd")
    folder = report.runs_dir(str(project))
    assert "Last recorded goal" in next(folder.glob("*.md")).read_text(encoding="utf-8")


def test_reverted_or_unbound_evidence_and_failed_attempts_cannot_supply_a_verdict(project):
    write(project, dict(type="task_started", turn_id="t"), goal("discarded"),
          dict(type="thread_rolled_back", num_turns=1), dict(type="task_complete", turn_id="t"))
    event(project, "PostModelRequest", kind="sampling", thread_id="root", status="failed",
          error="a retryable error", request_id="r", attempt_number=1)
    event(project, "Stop")
    def check():
        data = report.collect(SID, str(project), state())
        assert not data["codex"]["last_goal"] and not data["failures"] and not data["alerts"]
    check()
    write(project, goal("wrong"), owner="other")
    check()
    write(project, dict(goal("wrong"), threadId="other"))
    check()
    write(project, dict(goal("wrong"), goal=dict(threadId="other", status="active", objective="wrong")))
    check()
    write(project, goal("old"), dict(type="thread_goal_cleared", threadId="root"))
    check()
    write(project, goal("old"))
    replacement = write(project, name="replacement.jsonl")
    event(project, "SessionEnd", transcript_path=replacement)
    check()


def test_failed_tool_and_unconfirmed_tool_are_distinct_from_turn_failure(project):
    write(project, dict(type="task_complete", turn_id="t"))
    for call, response in (("a", {"isError": True}), ("a", {"isError": True}), ("b", {})):
        event(project, "PostToolUse", tool_use_id=call, tool_name="mcp__fixture__read",
              tool_input={}, tool_response=response)
    data = report.collect(SID, str(project), state())
    assert data["codex"]["recent_tool_failures"] == 1 and not data["failures"]
    assert "Confirmed tool failures" in report.render_md(data)


def test_permission_notice_is_passive_private_and_once_per_request(project, monkeypatch):
    found = []
    monkeypatch.setattr("windvane.alerts.enqueue", lambda message, *args, **kw: found.append((message, kw["kind"])))
    request = dict(tool_name="Bash", tool_input={"command": "private text"}, description="private text")
    assert not event(project, "PermissionRequest", **request)
    assert not found
    monkeypatch.setenv("WINDVANE_AUTONOMY", "1")
    for _ in range(2):
        assert not event(project, "PermissionRequest", **request)
    assert not event(project, "PermissionRequest", agent_id="child", **request)
    assert len(found) == 1 and found[0][1] == "needs_input"
    for call in ("first", "second", "second"):
        assert not event(project, "PermissionRequest", tool_use_id=call, **request)
    assert len(found) == 3
    assert "private text" not in str(found) + str(state())
