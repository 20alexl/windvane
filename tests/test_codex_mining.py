"""Exercise the public mine operations with ordinary local transcripts and no vectors."""

import builtins
import io
import json
from pathlib import Path

import pytest

from windvane import tools
from windvane.codex.session import session_key
from windvane.mining import background, session_index


@pytest.fixture
def mine(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "widget.py").write_bytes(b"")
    store = tmp_path / "store"
    sessions = tmp_path / "client" / "sessions"
    sessions.mkdir(parents=True)
    with monkeypatch.context() as patch:
        for key, path in (("WINDVANE_DIR", store), ("CODEX_HOME", sessions.parent),
                          ("CLAUDE_CONFIG_DIR", tmp_path / "claude"), ("CLAUDE_PROJECT_DIR", project)):
            patch.setenv(key, str(path))
        patch.setenv("CLAUDE_CODE_SESSION_ID", session_key("caller"))
        patch.setenv("WINDVANE_SEMANTIC", "0")
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_LIVE_MINE", "0")
        patch.setattr("windvane.daemon_client._nudge_daemon", lambda: None)
        patch.setattr("windvane.daemon.start_server_background", lambda: False)
        patch.setattr("windvane.daemon_client._try_daemon", lambda *args: False)
        patch.setattr(tools, "REINDEX_POLL_SECS", 0)

        def foreground(project_path, mode, windvane_storage_dir):
            assert Path(windvane_storage_dir) == store
            background.run_mining(project_path, mode, windvane_storage_dir)
            return True

        patch.setattr(background, "start_mining_background", foreground)
        yield project, store, sessions


def row(kind, **payload):
    return dict(type=kind, timestamp="2026-12-01T18:00:00Z", payload=payload)


def history(project, sessions, name, secret, command_file):
    patch = "*** Begin Patch\n*** Add File: widget.py\n+private patch\n*** End Patch"
    rows = [
        row("session_meta", id=name, cwd=str(project), git={"branch": f"password={secret}"}),
        row("event_msg", type="task_started", turn_id="t"),
        row("event_msg", type="user_message", message=f"Let's use a semaphore for the widget workers. password={secret}"),
        row("event_msg", type="item_completed", item={
            "type": "CommandExecution", "id": "fail", "status": "failed", "exit_code": 1,
            "command": ["git", "commit", "-F", str(command_file)],
            "aggregated_output": f'File "widget.py", line 5\nValueError: worker count must be positive password={secret}',
        }),
        row("response_item", type="custom_tool_call", name="apply_patch", call_id="patch", input=patch),
        row("response_item", type="custom_tool_call_output", call_id="patch", output="Exit code: 0"),
        row("event_msg", type="task_complete", last_agent_message="We chose a semaphore to bound concurrency."),
    ]
    file = sessions / f"rollout-{name}.jsonl"
    file.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))
    return file


def run(project, op, **kwargs):
    result = tools.run({"tool": "mine", "arguments": dict(project_path=str(project), operation=op, **kwargs)})
    assert not result["isError"], result["text"]
    return result["text"]


def test_reindex_and_all_readers_share_one_clean_store(mine, monkeypatch):
    project, store, sessions = mine
    secret = "x" * 28
    forbidden = project.parent / "private-message"
    forbidden.write_bytes(b"this text must never be read")
    for name in ("first", "second", "third"):
        history(project, sessions, name, secret, forbidden)

    def guard(original):
        def checked(path, *args, **kwargs):
            if isinstance(path, (str, Path)) and Path(path) == forbidden:
                pytest.fail("opened a path from a recorded command")
            return original(path, *args, **kwargs)
        return checked

    with monkeypatch.context() as patch:
        for module in (io, builtins):
            patch.setattr(module, "open", guard(module.open))
        reply = run(project, "reindex", mode="bootstrap")
        status = background.get_mining_status()
        assert status["status"] == "completed" and not status.get("phase_errors"), status
        assert "Sessions indexed: 3" in reply and "3 sessions" in run(project, "status")
        assert "semaphore" in run(project, "search", query="semaphore")
        assert "semaphore" in run(project, "decisions", query="semaphore")
        assert "widget.py" in run(project, "replay", file_path="widget.py")
        assert "ValueError" in run(project, "errors")
        assert "widget.py" in run(project, "struggles")
        timeline = run(project, "timeline")
        assert "widget.py" in timeline and "semaphore" in timeline
        before = session_index.resolve_project_index(str(project)).sessions
        run(project, "reindex")
        assert background.get_mining_status()["result"]["extractions"] == 0
        assert session_index.resolve_project_index(str(project)).sessions == before
        assert run(project, "timeline") == timeline
    for saved in store.rglob("*.json"):
        raw = saved.read_bytes()
        assert secret.encode() not in raw and b"private patch" not in raw and b"private-message" not in raw


def test_archive_and_rewind_retire_old_errors_and_decisions(mine):
    project, store, sessions = mine
    first, second, third = [history(project, sessions, str(n), "s" * 33, project / "unused") for n in range(3)]
    run(project, "reindex")
    assert "ValueError" in run(project, "errors")
    first.rename(first.with_suffix(".archived"))
    run(project, "reindex")
    assert "(2 sessions)" in run(project, "errors")
    with second.open("ab") as stream:
        stream.write(json.dumps(row("event_msg", type="thread_reverted")).encode() + b"\n")
    third.write_bytes(third.read_bytes().replace(b"semaphore", b"taskqueue"))
    run(project, "reindex")
    assert "ValueError" not in run(project, "errors")
    assert "semaphore" not in run(project, "timeline")
    assert "taskqueue" in run(project, "timeline")
    assert "No results" in run(project, "search", query="semaphore")


def test_index_only_refresh_does_not_display_superseded_extractions(mine):
    project, store, sessions = mine
    path = history(project, sessions, "first", "x" * 22, project / "unused")
    run(project, "reindex")
    assert "semaphore" in run(project, "timeline")
    with path.open("ab") as stream:
        stream.write(json.dumps(row("event_msg", type="thread_reverted")).encode() + b"\n")
    background.run_mining(str(project), "index_only", str(store))
    assert "semaphore" not in run(project, "timeline")


def test_worker_uses_explicit_store_for_status_and_index(mine, monkeypatch):
    project, store, sessions = mine
    history(project, sessions, "first", "x" * 22, project / "unused")
    other = store.with_name("other")
    monkeypatch.setenv("WINDVANE_DIR", str(other))
    background.run_mining(str(project), "index_only", str(store))
    assert (store / "mining_status.json").exists()
    assert not (other / "mining_status.json").exists()
    assert background.get_mining_status()["status"] == "idle"
    assert session_index.resolve_project_index(str(project), str(store)).get_session_count() == 1


@pytest.fixture
def overrides(mine, monkeypatch):
    # Undo test overrides before the enclosing foreground worker is restored.
    with monkeypatch.context() as patch:
        yield patch


def lifecycle(project, event="SessionStart", sid="caller", **fields):
    from windvane.codex.hooks import handle

    data = dict(hook_event_name=event, session_id=sid, cwd=str(project), source="startup", turn_id="turn")
    answer = handle({**data, **fields})
    return json.loads(answer)["hookSpecificOutput"]["additionalContext"] if answer else ""


def test_background_refresh_and_banner_use_only_current_cached_history(mine, overrides):
    project, store, sessions = mine
    (project / "pyproject.toml").touch()
    path = history(project, sessions, "first", "x" * 24, project / "unused")
    overrides.setenv("WINDVANE_LIVE_MINE", "300")
    lifecycle(project)
    assert not (store / "mining_status.json").exists()  # no-daemon covers workers too
    overrides.delenv("WINDVANE_NO_DAEMON")
    assert "Worked on:" not in lifecycle(project)
    assert background.get_mining_status()["mode"] == "codex"
    overrides.setenv("WINDVANE_LIVE_MINE", "off")
    overrides.setattr(session_index, "build_project_index", lambda *a: pytest.fail("foreground scan"))
    text = lifecycle(project)
    assert "Worked on: widget.py" in text and "Activity:" in text and "1 tool error" in text
    assert "x" * 24 not in text
    assert "Worked on:" not in lifecycle(project, sid="first")
    assert "Worked on:" not in lifecycle(project.parent, sid="sibling")
    path.write_bytes(path.read_bytes() + b"\n")
    assert "Worked on:" not in lifecycle(project)


def test_refresh_respects_plugin_switch_and_coalesces_ticks_per_home_and_project(mine, overrides):
    project, store, sessions = mine
    (project / "pyproject.toml").touch()
    path = history(project, sessions, "caller", "x" * 24, project / "unused")
    calls = []
    overrides.setattr(background, "start_mining_background", lambda *args, **kw: calls.append((args, kw)) or True)
    overrides.delenv("WINDVANE_NO_DAEMON")
    overrides.delenv("WINDVANE_LIVE_MINE")
    settings = store.parent / "claude/settings.json"
    settings.parent.mkdir(exist_ok=True)
    settings.write_bytes(b'{"pluginConfigs":{"windvane@local":{"options":{"live_mine":0}}}}')
    lifecycle(project, transcript_path=str(path))
    lifecycle(project, "Stop")
    lifecycle(project, "PreCompact", trigger="manual")
    lifecycle(project, "SessionEnd")
    assert calls == []
    overrides.setenv("WINDVANE_LIVE_MINE", "60")
    lifecycle(project, transcript_path=str(path))
    lifecycle(project, "Stop")
    lifecycle(project, "Stop")
    assert len(calls) == 1
    path.write_bytes(path.read_bytes() + b"\n")
    lifecycle(project, "PreCompact", trigger="auto")
    lifecycle(project, "PreCompact", trigger="auto")
    assert len(calls) == 2
    path.write_bytes(path.read_bytes() + b"\n")
    lifecycle(project, "SessionEnd")
    assert len(calls) == 3
    other = store.parent / "other"
    (other / "sessions").mkdir(parents=True)
    overrides.setenv("CODEX_HOME", str(other))
    lifecycle(project)
    assert len(calls) == 4
    assert all(Path(args[0]) == project and kw["mode"] == "codex" and Path(kw["windvane_storage_dir"]) == store
               for args, kw in calls)


def test_archive_invalidates_cached_recurring_guidance_but_keeps_last_test(mine):
    from windvane.events import common as c

    project, store, sessions = mine
    (project / "pyproject.toml").touch()
    first = history(project, sessions, "one", "x" * 24, project / "unused")
    history(project, sessions, "two", "x" * 24, project / "unused")
    background.run_mining(str(project), "codex", str(store))
    index = session_index.resolve_project_index(str(project))
    directory = index._path.parent
    # A long history of unrelated files must not hide this file's struggles.
    for n in range(30):
        index.update_session(session_index.SessionMeta(session_id=f"unrelated-{n}", files_edited=["other.py"]))
    index.save()
    ids = [session_key("one"), session_key("two")]
    report = dict(recurring_errors=[dict(example="invalid widget", session_count=2, sessions=ids)],
                  struggles=[dict(file_path=str(project / "widget.py"), sessions_affected=2, errors_nearby=4)])
    (directory / "patterns.json").write_bytes(json.dumps(report).encode())
    c._record_test_command(str(project), "python -m pytest tests/test_widget.py", True)
    banner = lifecycle(project)
    assert "invalid widget" in banner and "Recurring struggles" in banner and "test_widget.py" in banner
    first.rename(sessions.parent / "archived.jsonl")
    after = lifecycle(project)
    assert "invalid widget" not in after and "Recurring struggles" not in after
    assert "test_widget.py" in after and "widget.py" in after


def test_bounded_refresh_advances_under_the_existing_worker_lock(mine, monkeypatch):
    from windvane.codex import history as cache

    project, store, sessions = mine
    store.mkdir(exist_ok=True)
    for i in range(3):
        history(project, sessions, str(i), "x" * 24, project / "unused")
    monkeypatch.setattr(cache, "_BATCH", 1)
    assert background._acquire_lock()
    try:
        background.run_mining(str(project), "codex", str(store))
        assert not (store / "mining_status.json").exists()
    finally:
        background._release_lock()
    for count in (1, 2, 3):
        background.run_mining(str(project), "codex", str(store))
        assert background.get_mining_status()["result"]["sessions"] == count
        assert session_index.resolve_project_index(str(project)).get_session_count() == count
