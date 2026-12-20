"""Both clients use the same ring. Only a fresh start follows the project's latest save."""

import json
from pathlib import Path
import time

import pytest

from windvane import checkpoints as ck, events
from windvane.codex import hooks
from windvane.codex.session import session_key
from windvane.events import common


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "shared project"
    root.mkdir()
    (root / "pyproject.toml").write_bytes(b"[project]\n")
    with monkeypatch.context() as patch:
        patch.setenv("WINDVANE_DIR", str(tmp_path / "store"))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_LIVE_MINE", "0")
        patch.setenv("CLAUDE_PROJECT_DIR", str(root))
        patch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        patch.setattr(common, "_session_id", "")
        patch.chdir(root)
        yield str(root)


def _sid(host, name):
    return session_key(name) if host == "codex" else name


def _save(project, host, name, task):
    with ck.session_scope(_sid(host, name)):
        result = ck.ContextGuard().save_checkpoint(task_description=task, current_step="Check " + task,
                                                    completed_steps=[], files_involved=[], project_path=project,
                                                    pending_steps=["Verify " + task])
        assert result.status == "success"
        return result.data["task_id"]


def _event(project, host, name, event, **fields):
    payload = dict(session_id=name, cwd=project, hook_event_name=event, **fields)
    if host == "codex":
        out = hooks.handle(payload)
    else:
        kind = {"PreCompact": "pre_compact_json", "PostCompact": "post_compact_json",
                "SessionStart": "session_start_json"}[event]
        out = events.dispatch(kind, json.dumps(payload))
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""


@pytest.mark.parametrize("other", ["claude", "codex"])
def test_concurrent_sessions_restore_their_own_work(project, other):
    sessions = [("claude", "left"), (other, "right")]
    for host, name in sessions:
        _event(project, host, name, "SessionStart", source="startup")
        _save(project, host, name, name + " task")
        _event(project, host, name, "PreCompact", trigger="auto")
    for host, name in sessions:
        peer = "right" if name == "left" else "left"
        _event(project, host, name, "PostCompact", trigger="auto")
        banner = _event(project, host, name, "SessionStart", source="compact")
        assert f"Verify {name} task" in banner and peer + " task" not in banner
        assert "saved in " not in banner
        with ck.session_scope(_sid(host, name)):
            assert common.get_handoff_data(project)["session_id"] == _sid(host, name)
            restored = ck.ContextGuard().restore_checkpoint(project_path=project)
            assert name + " task" in restored.reasoning and peer + " task" not in restored.reasoning


@pytest.mark.parametrize("writer,reader,label", [("claude", "codex", "Claude Code"), ("codex", "claude", "Codex")])
def test_fresh_start_reads_latest_save_across_apps(project, writer, reader, label):
    _save(project, reader, "old", "Earlier task")
    tid = _save(project, writer, "new", "Handoff task")
    banner = _event(project, reader, "fresh", "SessionStart", source="startup")
    assert f"saved in {label}" in banner and tid in banner
    assert "Handoff task" in banner and "Earlier task" not in banner


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_draft_wins_even_when_other_session_holds_project_pointer(project, host):
    sid = _sid(host, "drafting")
    _event(project, host, "drafting", "SessionStart", source="startup")
    _save(project, "claude", "other", "Unrelated work")
    if host == "codex":
        _event(project, host, "drafting", "UserPromptSubmit", turn_id="a", prompt="Draft the release notes")
    else:
        transcript = Path(project) / "turns.jsonl"
        prompt = {"type": "user", "uuid": "u", "message": {"role": "user", "content": "Draft the release notes"}}
        transcript.write_bytes((json.dumps(prompt) + "\n").encode())
        with ck.session_scope(sid):
            state = common.load_state()
            state["run"]["transcript_path"] = str(transcript)
            common.save_state(state)
    _event(project, host, "drafting", "PreCompact", trigger="manual")
    _save(project, "claude", "other", "Newer work")
    # SessionStart can open the cycle before PostCompact.
    banner = _event(project, host, "drafting", "SessionStart", source="compact")
    assert "Draft the release notes" in banner and "Newer work" not in banner
    _event(project, host, "drafting", "PostCompact", trigger="manual")
    with ck.session_scope(sid):
        state = common.load_state()
        assert state["pressure"]["cycle"] == 1
        assert state["pressure"]["compactions"][-1]["restored"]["kind"] == "auto"
        assert state["compact_draft"]["host"] == host
        assert "Draft the release notes" in ck.ContextGuard().restore_checkpoint(project_path=project).reasoning


def test_mixed_history_labels_and_explicit_choices(project):
    first = _save(project, "claude", "one", "Original")
    last = _save(project, "codex", "two", "Latest")
    with ck.session_scope("one"):
        guard = ck.ContextGuard()
        listing = guard.list_checkpoints(project).data["checkpoints"]
        assert "codex" in listing[0] and "Latest" in listing[0]
        assert "claude" in listing[1] and "Original" in listing[1]
        assert "Original" in guard.restore_checkpoint(project_path=project).reasoning
        for idx, tid, host, name in ((0, last, "codex", "Latest"), (1, first, "claude", "Original")):
            task = ck.global_ring_dir() / f"{tid}.json"
            assert json.loads(task.read_bytes())["host"] == host
            for result in (guard.restore_checkpoint(tid, project),
                           guard.restore_checkpoint(project_path=project, index=idx)):
                assert host in result.reasoning and name in result.reasoning
            task.unlink()
            assert name in guard.restore_checkpoint(tid, project).reasoning


def test_simultaneous_identical_summaries_keep_both_sessions(project):
    ring = ck.register_project_ring(project)
    now = time.time()
    for sid in ("one", session_key("two")):
        ck.write_handoff({"kind": "manual", "summary": "Shared task", "created": now, "session_id": sid}, [ring])
    assert {h["host"] for h in ck.read_ordered([ring])} == {"claude", "codex"}


def test_claude_only_text_is_identical_to_unlabelled_history(project):
    _save(project, "claude", "one", "Only task")
    ring = ck.project_ring_dir(project)
    with ck.session_scope("one"):
        guard = ck.ContextGuard()

        def render():
            return (guard.list_checkpoints(project).to_formatted_string(),
                    guard.restore_checkpoint(project_path=project).to_formatted_string(),
                    common._format_restored_full(common.get_handoff_data(project)))

        with_label = render()
        assert "[0] (manual, 0h, shared project) Only task" in with_label[0]
        assert "Host:" not in with_label[1] and "saved in" not in with_label[2][0]
        for file in (ring / ck.HISTORY_FILENAME, ring / ck.LATEST_FILENAME):
            data = json.loads(file.read_bytes())
            entry = data["handoffs"][0] if "handoffs" in data else data
            assert entry.pop("host") == "claude"
            file.write_bytes(json.dumps(data).encode())
        assert render() == with_label
