"""Codex restore follows a verified rollback without destroying the shared history."""

import json
import re

import pytest

from windvane import checkpoints
from windvane.codex import hooks
from windvane.codex.session import request_for, session_key
from windvane.codex.transport import dispatch


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    (root / "pyproject.toml").write_bytes(b"[project]\n")
    with monkeypatch.context() as patch:
        for key in ("WINDVANE_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            patch.setenv(key, str(tmp_path / key))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_LIVE_MINE", "0")
        patch.setenv("WINDVANE_DEFAULT_RULES", "0")
        patch.chdir(root)
        append(root, "session_meta", id="main", cwd=str(root))
        hook(root, "SessionStart", source="startup")
        yield root


def append(root, kind, **payload):
    with (root / "rollout.jsonl").open("ab") as stream:
        stream.write(json.dumps({"type": kind, "payload": payload}).encode() + b"\n")


def hook(root, event, **fields):
    out = hooks.handle(dict(session_id="main", hook_event_name=event, cwd=str(root),
                            transcript_path=str(root / "rollout.jsonl"), **fields))
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""


def start(root, turn, text="Check the build"):
    append(root, "event_msg", type="task_started", turn_id=turn)
    append(root, "turn_context", turn_id=turn)
    append(root, "event_msg", type="item_completed", thread_id="main", turn_id=turn,
           item={"type": "UserMessage", "content": [{"type": "Text", "text": text}]})


def save(root, turn, label):
    start(root, turn)
    meta = {"threadId": "main", "x-codex-turn-metadata": {"thread_id": "main", "turn_id": turn}}
    req = request_for("checkpoint", {"operation": "save", "task_description": label}, meta)
    reply = dispatch(req)
    assert not reply["isError"]
    return re.search(r"task_id: (task_\d+)", reply["text"])[1]


def restore(root, **kwargs):
    with checkpoints.session_scope(session_key("main")):
        return checkpoints.ContextGuard().restore_checkpoint(project_path=str(root), **kwargs)


def test_rollback_keeps_previous_live_save_and_explicit_history_choices(project):
    kept = save(project, "first", "Keep these changes")
    dropped = save(project, "second", "Abandoned direction")
    assert restore(project).data["task_id"] == dropped
    append(project, "event_msg", type="thread_rolled_back", num_turns=1)
    for source in ("resume", "compact"):
        banner = hook(project, "SessionStart", source=source)
        assert kept in banner.split("CHECKPOINT [", 1)[1].splitlines()[0]
    for choice in ({}, {"index": 0}):
        assert "Keep these changes" in restore(project, **choice).reasoning
    assert "Abandoned direction" in restore(project, task_id=dropped).reasoning
    assert "Keep these changes" in restore(project, index=1).reasoning


def test_removed_save_never_returns_through_latest_or_draft_fallback(project):
    dropped = save(project, "a", "Abandoned direction")
    append(project, "event_msg", type="thread_rolled_back", num_turns=1)
    assert restore(project).status == "not_found"
    assert "Abandoned direction" not in hook(project, "SessionStart", source="resume")
    assert restore(project, task_id=dropped).status == "success"
    start(project, "b", "Review the output queue")
    hook(project, "UserPromptSubmit", turn_id="b", prompt="Review the output queue")
    hook(project, "PreCompact", trigger="auto", turn_id="b")
    banner = hook(project, "SessionStart", source="compact")
    assert "Review the output queue" in banner and "Abandoned direction" not in banner
    assert "Abandoned direction" in restore(project, task_id=dropped).reasoning


def test_only_foreign_work_is_offered_when_a_threads_only_save_was_dropped(project):
    with checkpoints.session_scope("other"):
        saved = checkpoints.ContextGuard().save_checkpoint(
            task_description="Other project work", current_step="Check the test", completed_steps=[],
            files_involved=[], pending_steps=[], project_path=str(project))
        assert saved.status == "success"
    dropped = save(project, "last", "Discarded save")
    append(project, "event_msg", type="thread_rolled_back", num_turns=1)
    banner = hook(project, "SessionStart", source="compact")
    assert "Other project work" in banner and "saved in Claude Code" in banner
    assert "Discarded save" not in banner
    assert "Other project work" in restore(project).reasoning
    assert "Discarded save" in restore(project, task_id=dropped).reasoning


@pytest.mark.parametrize("source", ["PreCompact", "compact_now"])
def test_removed_drafts_and_compact_now_banks_are_not_implicit_handoffs(project, source):
    start(project, "one", "Review the old build report")
    hook(project, "UserPromptSubmit", turn_id="one", prompt="Review the old build report")
    if source == "PreCompact":
        hook(project, source, turn_id="one", trigger="auto")
    else:
        req = request_for("compact_now", {}, {"threadId": "main", "x-codex-turn-metadata": {
            "turn_id": "one", "thread_id": "main"}})
        assert not dispatch(req)["isError"]
    assert restore(project).status == "success"
    append(project, "event_msg", type="thread_rolled_back", num_turns=1)
    assert restore(project).status == "not_found"
    assert "Review the old build report" not in hook(project, "SessionStart", source="resume")


def test_ambiguous_revert_or_foreign_metadata_is_not_proof_against_a_checkpoint(project):
    kept = save(project, "old", "Earlier direction")
    append(project, "event_msg", type="thread_reverted")
    assert restore(project).data["task_id"] == kept
    start(project, "active")
    meta = {"threadId": "main", "x-codex-turn-metadata": {"thread_id": "other", "turn_id": "active"}}
    args = {"task_description": "Other evidence", "_codex_turn_id": "active"}
    reply = dispatch(request_for("checkpoint", args, meta))
    assert not reply["isError"]
    append(project, "event_msg", type="thread_rolled_back", num_turns=1)
    assert "Other evidence" in restore(project).reasoning


@pytest.mark.parametrize("operation, server, dropped", [
    ("save", "windvane", True), ("list", "windvane", False), ("save", "other", False),
])
def test_existing_saves_only_follow_matching_checkpoint_receipts(project, operation, server, dropped):
    start(project, "old")
    reply = dispatch(request_for("checkpoint", {"task_description": "Before the upgrade"}, {"threadId": "main"}))
    assert not reply["isError"]
    append(project, "event_msg", type="item_completed", turn_id="old", thread_id="main",
           item={"type": "McpToolCall", "id": "saved", "status": "completed",
                 "server": server, "tool": "checkpoint", "arguments": {"operation": operation},
                 "result": {"content": [{"type": "text", "text": reply["text"]}]}})
    append(project, "event_msg", type="thread_rolled_back", num_turns=1)
    assert restore(project).status == ("not_found" if dropped else "success")


def test_positive_index_can_deliberately_restore_an_older_removed_record(project):
    kept = save(project, "first", "Keep this")
    removed = save(project, "second", "Discard this")
    append(project, "event_msg", type="thread_rolled_back", num_turns=1)
    newest = save(project, "third", "New work")
    assert restore(project).data["task_id"] == newest
    assert restore(project, index=1).data["task_id"] == removed
    assert restore(project, index=2).data["task_id"] == kept
