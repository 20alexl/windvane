"""Small Codex tool events based on a redacted CLI rollout."""

import json
import time

import pytest

from windvane.codex.completions import completion, shell_outcome


@pytest.fixture
def rollout(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("WINDVANE_DIR", str(tmp_path / "store"))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_LIVE_MINE", "0")
        yield tmp_path / "rollout.jsonl"


def _line(item, *, turn="turn", event="item_completed", kind="event_msg"):
    payload = {"type": event, "turn_id": turn, "item": item}
    return json.dumps({"type": kind, "payload": payload}).encode() + b"\n"


def test_only_the_inner_id_and_type_on_a_completed_event_match(rollout):
    command = {"type": "CommandExecution", "id": "exec-a", "status": "failed", "exit_code": 1}
    change = {"type": "FileChange", "id": "exec-b", "status": "completed",
              "changes": {"one.py": {"type": "add", "content": ""}}}
    success = dict(command, status="completed", exit_code=0)
    rollout.write_bytes(_line(command) + _line(change)
                        + _line(success, event="item_started") + _line(success, kind="response_item")
                        + _line(dict(success, id="exec-ab"), turn="next"))
    assert completion(str(rollout), "exec-a", "CommandExecution", wait=0) == command
    assert completion(str(rollout), "exec-b", "FileChange", wait=0) == change
    assert completion(str(rollout), "exec-b", "CommandExecution", wait=0) == {}
    assert completion(str(rollout), "outer", "CommandExecution", wait=0) == {}


def test_only_intact_records_in_the_recent_tail_are_visible(rollout):
    item = {"type": "McpToolCall", "id": "exec-now", "status": "completed", "result": {"content": []}}
    junk = b'{"type":"event_msg","payload":null}\n' + _line(None) + b"\xffitem_completed\n"
    rollout.write_bytes(_line(dict(item, id="exec-old")) + b"x" * 2_000_000 + b"\n"
                        + junk + _line(item) + _line(dict(item, id="exec-late"))[:-4])
    assert completion(str(rollout), "exec-old", "McpToolCall", wait=0) == {}
    assert completion(str(rollout), "exec-now", "McpToolCall", wait=0) == item
    assert completion(str(rollout), "exec-late", "McpToolCall", wait=0) == {}


def test_missing_or_ambiguous_identity_cannot_confirm_a_result(rollout):
    assert completion(str(rollout), "exec-a", "CommandExecution") == {}
    assert completion("", "exec-a", "CommandExecution") == {}
    assert completion("bad\0path", "exec-a", "CommandExecution") == {}
    command = {"type": "CommandExecution", "id": "exec-a", "status": "completed", "exit_code": 0}
    rollout.write_bytes(_line(command) * 2 + _line(dict(command, id="")))
    assert completion(str(rollout), "", "CommandExecution", wait=0) == {}
    assert completion(str(rollout), "exec-a", "CommandExecution", wait=0) == command
    with rollout.open("ab") as stream:
        stream.write(_line(dict(command, status="failed", exit_code=1)))
    assert completion(str(rollout), "exec-a", "CommandExecution", wait=0) == {}


@pytest.mark.parametrize("status, code, expected", [
    ("completed", 0, "success"),
    ("failed", 1, "failure"),
    ("failed", -9, "failure"),
    ("completed", 1, "unknown"),
    ("failed", 0, "unknown"),
    ("failed", None, "unknown"),
    ("completed", False, "unknown"),
    ("completed", "0", "unknown"),
    ("inProgress", 0, "unknown"),
    (None, 0, "unknown"),
])
def test_shell_requires_consistent_terminal_status_and_integer_exit_code(status, code, expected):
    item = {"type": "CommandExecution", "status": status, "exit_code": code, "aggregated_output": "passed"}
    assert shell_outcome(item) == expected
    assert shell_outcome(dict(item, type="FileChange")) == "unknown"
    assert shell_outcome({}) == "unknown"


def test_late_flush_can_finish_a_partial_line_during_a_short_wait(rollout, monkeypatch):
    command = {"type": "CommandExecution", "id": "exec-a", "status": "completed", "exit_code": 0}
    line = _line(command)
    sleeps = []

    def flush_during_sleep(seconds):
        sleeps.append(seconds)
        with rollout.open("ab") as stream:
            stream.write(line[-5:])

    with monkeypatch.context() as patch:
        patch.setattr(time, "sleep", flush_during_sleep)
        assert completion(str(rollout), "exec-a", "CommandExecution") == {}
        rollout.write_bytes(_line(None) + line[:-5])
        assert completion(str(rollout), "exec-a", "CommandExecution", wait=0) == {}
        assert not sleeps
        assert completion(str(rollout), "exec-a", "CommandExecution", wait=10) == command
        assert 0 < sum(sleeps) <= 0.25
