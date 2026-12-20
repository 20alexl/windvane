"""Session selection, storage boundaries and safe retries for Codex tool calls."""

import json
import os
from unittest.mock import MagicMock, Mock

import pytest

from windvane import checkpoints
from windvane.codex import transport
from windvane.codex.session import request_for, session_key


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        root = tmp_path / "store"
        (root / "sessions").mkdir(parents=True)
        patch.setenv("WINDVANE_DIR", str(root))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("CLAUDE_CODE_SESSION_ID", "inherited")
        patch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "other"))
        patch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        patch.setenv("CODEX_HOME", str(tmp_path / "codex"))
        patch.chdir(tmp_path)
        yield root


@pytest.mark.parametrize("tool, arguments", [
    ("mine", {"operation": "status"}), ("compact_now", {}), ("checkpoint", {"operation": "save"}),
])
def test_calls_use_the_callers_codex_home_even_if_another_host_started_the_daemon(store, tmp_path, tool, arguments):
    from windvane import daemon

    request = request_for(tool, arguments, {"threadId": "main"})
    child = {"CODEX_HOME": str(tmp_path / "other-client")}
    daemon._set_session_env(child, request["env"])
    assert child["CODEX_HOME"] == str(tmp_path / "codex")


def test_identity_comes_only_from_the_call(store, tmp_path):
    project = tmp_path / "work"
    project.mkdir()
    thread = "opaque/id"
    sid = session_key(thread)
    assert sid.endswith("-codex") and "/" not in sid
    assert sid[:8] != session_key("child")[:8]
    state = store / "sessions" / f"{sid}.json"
    state.write_bytes(json.dumps({"active_project": str(project)}).encode())
    meta = {"threadId": thread, "sessionId": "parent", "callId": "one"}
    request = request_for("checkpoint", {}, meta)
    assert request["env"] == {"CLAUDE_CODE_SESSION_ID": sid, "CLAUDE_PROJECT_DIR": str(project),
                              "WINDVANE_DIR": str(store), "CODEX_HOME": str(tmp_path / "codex")}
    assert request["arguments"] == {}
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    (sibling / "pyproject.toml").write_bytes(b"[project]\n")
    (project / "pyproject.toml").write_bytes(b"[project]\n")
    with pytest.raises(ValueError, match="conflicts"):
        request_for("checkpoint", {"project_path": str(sibling)}, meta)
    assert request_for("checkpoint", {"project_path": "."}, meta)["arguments"]["project_path"] == str(project)
    other = request_for("log", {}, {**meta, "threadId": "child"})
    assert other["env"]["CLAUDE_PROJECT_DIR"] == str(tmp_path)
    assert other["env"]["CLAUDE_CODE_SESSION_ID"] == session_key("child")
    assert os.environ["CLAUDE_CODE_SESSION_ID"] == "inherited"
    with pytest.raises(ValueError):
        request_for("compact_now", {}, {"sessionId": "parent"})
    with pytest.raises(ValueError):
        request_for("memory", {"operation": "forget", "project_path": str(tmp_path)}, {})
    request = request_for("deps", {"operation": "map", "project_path": "work"}, {})
    assert request["arguments"]["project_path"] == str(project)
    assert request["env"]["CLAUDE_CODE_SESSION_ID"].endswith("-codex")


def test_shared_ring_survives_refresh_and_pruning(store):
    d = store / "checkpoints"
    d.mkdir()
    (d / "latest_checkpoint.json").write_bytes(b'{"task_description":"legacy"}')
    guard = checkpoints.ContextGuard()
    with checkpoints.session_scope(session_key("one")):
        assert "legacy" in guard.restore_checkpoint().to_formatted_string()
        entry = {"task_id": "task_1", "kind": "manual", "summary": "old", "session_id": session_key("one")}
        checkpoints.write_handoff(entry, [d])
        path = d / "task_1.json"
        path.write_bytes(b'{"task_id":"task_1"}')
        os.utime(path, (1, 1))
        checkpoints.replace_handoff({**entry, "summary": "new", "current_step": "check"}, [d])
        assert checkpoints.read_latest([d])["summary"] == "new"
        assert json.loads(path.read_bytes())["current_step"] == "check"
        os.utime(path, (1, 1))
    with checkpoints.session_scope("one"):
        assert checkpoints.read_latest([d])["host"] == "codex"
        assert "new" in guard.restore_checkpoint().to_formatted_string()
        assert not checkpoints.prune_task_files(store)
    assert path.exists()


@pytest.mark.parametrize("outcome,retry", [
    ("refused", True), ("reset", False), ("timeout", False), (403, True), (501, True),
    (500, False), ("malformed", False), ("legacy", True), ("unclear", False), ("failed", False),
])
def test_no_second_write_after_an_uncertain_response(store, monkeypatch, outcome, retry):
    (store / "daemon_port").write_bytes(b"1234")
    (store / "daemon_token").write_bytes(b"test-token")
    request = request_for("checkpoint", {}, {"threadId": "session"})
    connection = MagicMock()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = outcome if isinstance(outcome, int) else 200
    response.read.return_value = b'{"text":"refused","isError":true}'
    if outcome == "refused":
        connection.connect.side_effect = ConnectionRefusedError
    if outcome == "reset":
        connection.request.side_effect = ConnectionResetError
    if outcome == "timeout":
        connection.getresponse.side_effect = TimeoutError
    if outcome == "malformed":
        response.read.return_value = b'{"isError":false}'
    if outcome in ("legacy", "unclear"):
        response.status = 400
        response.read.return_value = b'{"error":"body needs tool"}' if retry else b'{"error":"OSError"}'
    fallback = Mock(return_value={"text": "saved once", "isError": False})
    monkeypatch.setattr(transport.http.client, "HTTPConnection", Mock(return_value=connection))
    monkeypatch.setattr(transport, "_process", fallback)
    reply = transport.dispatch(request)
    assert reply["isError"] != retry
    if retry:
        fallback.assert_called_once_with(request)
    else:
        fallback.assert_not_called()
        assert "test-token" not in reply["text"]
        if outcome == "failed":
            assert reply["text"] == "refused"
        else:
            assert "may have run" in reply["text"]
    connection.close.assert_called_once()
