"""Draft through real Codex hook, tool and rollout entry points in an isolated store."""

import json
from pathlib import Path

import pytest

from windvane import checkpoints, draft, tools
from windvane.codex import hooks
from windvane.codex.session import session_key
from windvane.events import common


THREAD = "release-thread"
SID = session_key(THREAD)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    (root / "pyproject.toml").write_bytes(b"[project]\n")
    with monkeypatch.context() as patch:
        patch.setenv("WINDVANE_DIR", str(tmp_path / "store"))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_DEFAULT_RULES", "0")
        patch.setenv("WINDVANE_LIVE_MINE", "0")
        patch.setenv("CLAUDE_CODE_SESSION_ID", SID)
        patch.setenv("CLAUDE_PROJECT_DIR", str(root))
        patch.setattr(common, "_session_id", "")
        patch.chdir(root)
        yield root


def _row(second, kind, **payload):
    return {"timestamp": f"2026-01-01T00:00:{second:02d}Z", "type": kind, "payload": payload}


def _item(second, kind, **fields):
    return _row(second, "event_msg", type="item_completed", turn_id="a",
                item={"type": kind, "id": f"call-{second}", **fields})


def _write(project, *rows, thread=THREAD):
    path = project.parent / "rollout.jsonl"
    header = _row(0, "session_meta", id=thread, cwd=str(project), source="cli", cli_version="0.179.0")
    path.write_bytes(b"".join((json.dumps(row) + "\n").encode() for row in (header, *rows)))
    return str(path)


def _event(project, event, **fields):
    return hooks.handle(dict(hook_event_name=event, session_id=THREAD, cwd=str(project), **fields))


def _draft(project):
    sid, state, path = draft.session_inputs(SID)
    return draft.draft(str(project), sid, path, state)


def test_rollout_populates_the_same_draft_banked_by_tools_and_compaction(project):
    path = _write(project,
        _item(1, "UserMessage", content=[{"type": "text", "text": "Prepare release notes"}]),
        _item(2, "FileChange", status="completed", changes={str(project / "notes.md"): {"type": "add"}}),
        _item(3, "CommandExecution", command=["sh", "-c", "git commit -m 'Publish notes'"],
              status="completed", exit_code=0),
        _item(4, "CommandExecution", command=["sh", "-c", "git commit -m 'Failed work'"],
              status="failed", exit_code=1),
        _item(5, "CommandExecution", command=["sh", "-c", "python -m pytest"], status="failed", exit_code=1),
        _item(6, "AgentMessage", phase="final_answer", content=[{"type": "Text", "text": "Next: check the tag."}]))
    _event(project, "SessionStart", source="startup", transcript_path=path)
    record = _draft(project)
    assert record["task_description"] == "Prepare release notes"
    assert record["completed_steps"] == ["commit: Publish notes", "tests: 1 run, last failed"]
    assert record["current_step"] == record["handoff_summary"] == "Next: check the tag."
    assert [Path(p).name for p in record["files_involved"]] == ["notes.md"]
    _event(project, "PreCompact", trigger="manual", transcript_path=path)
    banner = _event(project, "SessionStart", source="compact", transcript_path=path)
    assert "Prepare release notes" in banner and "commit: Publish notes" in banner
    result = tools.run({"tool": "checkpoint", "arguments": {"operation": "save"}})
    assert not result["isError"] and "Prepare release notes" in result["text"]
    restored = tools.run({"tool": "checkpoint", "arguments": {"operation": "restore"}})
    assert "Publish notes" in restored["text"] and "Failed work" not in restored["text"]


def _plan(second, *steps):
    rows = [{"step": label, "status": status} for label, status in steps]
    return [
        _row(second, "response_item", type="function_call", call_id=f"p{second}",
             name="update_plan", arguments=json.dumps({"plan": rows})),
        _row(second, "response_item", type="function_call_output", call_id=f"p{second}", output="Plan updated"),
    ]


def test_last_plan_replaces_drafted_pending_and_only_newly_closed_steps_are_news(project):
    ring = checkpoints.register_project_ring(str(project))
    checkpoints.write_handoff({
        "kind": "manual", "session_id": SID, "task_id": "task_1", "created": 1767225605.0,
        "task_description": "Release", "summary": "Release", "completed_steps": ["Kept step"],
        "next_steps": ["Obsolete"], "metadata": {"drafted_fields": ["pending_steps"]},
    }, [ring])
    path = _write(project,
        *_plan(1, ("Already closed", "completed"), ("Check", "pending"), ("Obsolete", "pending")),
        _item(2, "CommandExecution", command="git commit -m earlier", status="completed", exit_code=0),
        _row(6, "compacted", replacement_history=[{"type": "message", "role": "user", "content": "Injected"}]),
        *_plan(7, ("Already closed", "completed"), ("Check", "completed"),
               ("Verify", "in_progress"), ("Publish", "pending")),
        _item(8, "CommandExecution", command="git commit -m later", status="completed", exit_code=0))
    record = draft.draft(str(project), SID, path, {})
    assert record["task_description"] == "Release"
    assert record["completed_steps"] == ["Kept step", "Check", "commit: later"]
    assert record["pending_steps"] == ["Verify", "Publish"]
    assert record["current_step"] == "Verify"


def test_rollout_never_opens_a_commit_message_path(project):
    message = project / "message.txt"
    message.write_bytes(b"Not present in the recorded command")
    path = _write(project, _item(1, "CommandExecution", command=f'git commit -F "{message.as_posix()}"',
                                 status="completed", exit_code=0))
    assert draft.draft(str(project), SID, path, {})["completed_steps"] == []


def _tool(project, path, name, call, args, response):
    return _event(project, "PostToolUse", transcript_path=path, tool_name=name, tool_use_id=call,
                  turn_id="a", tool_input=args, tool_response=response)


def test_hook_facts_fill_gaps_once_before_and_after_the_rollout_catches_up(project):
    path = _write(project,
        _item(1, "CommandExecution", command="python -m pytest", exit_code=0, status="completed"),
        _item(2, "CommandExecution", command='git commit -m "Check release"', exit_code=0, status="completed"),
        _item(3, "AgentMessage", phase="final_answer", content=[{"type": "Text", "text": "Earlier answer."}]))
    _event(project, "SessionStart", source="startup", transcript_path=path)
    _event(project, "UserPromptSubmit", turn_id="a", prompt="Draft a release")
    _tool(project, path, "Bash", "call-1", {"command": "python -m pytest"}, "1 passed")
    _tool(project, path, "Bash", "call-2", {"command": 'git commit -m "Check release"'}, "")
    plan = [{"step": "Review", "status": "completed"}, {"step": "Send", "status": "in_progress"}]
    _tool(project, path, "update_plan", "p4", {"plan": plan}, "Plan updated")
    patch = "*** Begin Patch\n*** Add File: release.md\n+notes\n*** End Patch"
    _tool(project, path, "apply_patch", "call-6", {"command": patch}, "Exit code: 0")
    _event(project, "Stop", turn_id="b", last_assistant_message="The new reply is ready.")
    sid, state, _ = draft.session_inputs(SID)

    def check(record):
        assert record["task_description"] == "Draft a release"
        assert record["current_step"] == "Send" and record["pending_steps"] == ["Send"]
        assert record["completed_steps"] == ["commit: Check release", "Review", "tests: 1 run, last passed"]
        assert record["handoff_summary"] == "The new reply is ready."
        assert [Path(p).name for p in record["files_involved"]] == ["release.md"]

    check(draft.draft(str(project), sid, str(project / "missing.jsonl"), state))
    check(_draft(project))

    with Path(path).open("ab") as stream:
        for row in [*_plan(4, ("Review", "completed"), ("Send", "in_progress")),
                    _item(6, "FileChange", status="completed", changes={"release.md": {"type": "add"}}),
                    _row(7, "event_msg", type="task_complete", turn_id="b", last_agent_message="The new reply is ready.")]:
            stream.write((json.dumps(row) + "\n").encode())
    check(_draft(project))


@pytest.mark.parametrize("event", ["UserPromptSubmit", "Stop", "PreCompact"])
def test_a_later_hook_can_supply_the_rollout_when_start_did_not(project, event):
    _event(project, "SessionStart", source="startup", transcript_path=None)
    path = _write(project, _item(2, "FileChange", changes={"queue.py": {"type": "add"}}, status="completed"))
    _event(project, event, turn_id="a", prompt="Review the queue", last_assistant_message="Reviewed.",
           transcript_path=path, trigger="auto")
    sid, state, found = draft.session_inputs(SID)
    assert found == path and not state["run"].get("transcript_path")
    assert [Path(p).name for p in draft.draft(str(project), sid, found, state)["files_involved"]] == ["queue.py"]
    if event == "PreCompact":
        assert Path(state["compact_draft"]["files_in_progress"][0]).name == "queue.py"


def test_rewind_discards_hook_facts_for_the_removed_turn(project):
    path = _write(project, _row(0, "event_msg", type="task_started", turn_id="old"),
                  _item(1, "UserMessage", content=[{"type": "text", "text": "Abandoned task"}]),
                  _row(2, "event_msg", type="thread_rolled_back", num_turns=1),
                  _row(3, "event_msg", type="task_started", turn_id="new"),
                  _row(4, "event_msg", type="user_message", message="Keep this task"))
    state = {"codex": {"first_prompt": "Abandoned task", "last_reply": "Abandoned answer",
                       "plan": [{"step": "Abandoned plan", "status": "pending"}]},
             "files_edited_this_session": ["abandoned.py"], "test_runs_this_session": 2, "last_test_passed": True}
    record = draft.draft(str(project), SID, path, state)
    assert record["task_description"] == "Keep this task"
    assert "abandoned" not in str(record).lower()
    assert not record["completed_steps"]


@pytest.mark.parametrize("explicit", [False, True])
def test_refresh_retires_closed_plan_steps_only_when_the_recorder_supplied_them(project, explicit):
    _event(project, "SessionStart", source="startup")
    _event(project, "UserPromptSubmit", turn_id="a", prompt="Draft the change")
    _tool(project, None, "update_plan", "start", {"plan": [{"step": "Edit", "status": "in_progress"}]},
          "Plan updated")
    args = {"operation": "save", "task_description": "Deliberate title"}
    if explicit:
        args.update(current_step="User step", pending_steps=["User follow-up"])
    response = tools.run({"tool": "checkpoint", "arguments": args})
    assert not response["isError"]
    _tool(project, None, "update_plan", "done", {"plan": [{"step": "Edit", "status": "completed"}]},
          "Plan updated")
    _event(project, "PreCompact", trigger="manual")
    banner = json.loads(_event(project, "SessionStart", source="compact"))["hookSpecificOutput"]["additionalContext"]
    assert "Deliberate title" in banner and "Completed (1)" in banner
    if explicit:
        assert "User step" in banner and "User follow-up" in banner
    else:
        assert "Pending (" not in banner and "Current step: Edit" not in banner


def test_plan_only_turn_refreshes_the_saved_draft_without_reopening_older_work(project):
    _event(project, "SessionStart", source="startup")
    _event(project, "UserPromptSubmit", turn_id="a", prompt="Prepare a release")
    old = {"step": "Earlier work", "status": "completed"}
    _tool(project, None, "update_plan", "first", {"plan": [old, {"step": "Edit", "status": "pending"}]},
          "Plan updated")
    response = tools.run({"tool": "checkpoint", "arguments": {"operation": "save", "completed_steps": ["Recorded"]}})
    assert not response["isError"]
    _event(project, "Stop", turn_id="a", last_assistant_message="The draft is ready.")
    _event(project, "UserPromptSubmit", turn_id="b", prompt="Close the edit")
    _event(project, "PostToolUse", tool_name="update_plan", turn_id="b", tool_use_id="second",
           tool_input={"plan": [old, {"step": "Edit", "status": "completed"}]}, tool_response="Plan updated")
    _event(project, "PreCompact", trigger="auto")
    banner = json.loads(_event(project, "SessionStart", source="compact"))["hookSpecificOutput"]["additionalContext"]
    assert "Pending (" not in banner
    assert "Recorded" in banner and "    - Edit" in banner
    assert "Earlier work" not in banner
