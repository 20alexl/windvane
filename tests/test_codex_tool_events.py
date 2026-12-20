"""Tool shapes reduced from a Codex CLI capture, with synthetic paths and IDs."""

import json
from pathlib import Path

import pytest

from windvane import checkpoints
from windvane.codex import hooks
from windvane.codex.session import session_key
from windvane.events import common


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_bytes(b"[project]\n")
    with monkeypatch.context() as patch:
        patch.chdir(root)
        patch.setenv("WINDVANE_DIR", str(tmp_path / "store"))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_DEFAULT_RULES", "0")
        patch.setenv("WINDVANE_AUTONOMY", "0")
        patch.setenv("WINDVANE_COMPLIANCE", "1")
        patch.delenv("WINDVANE_RESULT_BUDGET", raising=False)
        patch.setattr(common, "_session_id", "")
        hooks.handle({"hook_event_name": "SessionStart", "session_id": "root", "source": "startup", "cwd": str(root)})
        yield root


def _state(thread="root"):
    with checkpoints.session_scope(session_key(thread)):
        return common.load_state()


def _tool(project, name, args, *, call="exec-1", pre=False, response="", **fields):
    event = "PreToolUse" if pre else "PostToolUse"
    data = {"session_id": "root", "turn_id": "turn", "cwd": str(project),
            "transcript_path": str(project / "rollout.jsonl"), "hook_event_name": event,
            "permission_mode": "default", "tool_use_id": call, "tool_name": name, "tool_input": args, **fields}
    if not pre:
        data["tool_response"] = response
    output = hooks.handle(data)
    if not output:
        return {}
    block = json.loads(output)["hookSpecificOutput"]
    assert block["hookEventName"] == event
    return block


def _completed(project, item_type, call="exec-1", **fields):
    item = {"type": item_type, "id": call, **fields}
    row = {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": "turn", "item": item}}
    with (project / "rollout.jsonl").open("ab") as stream:
        stream.write((json.dumps(row) + "\n").encode())


@pytest.mark.parametrize("code,status,outcome,passed", [
    (0, "completed", "success", True), (1, "failed", "failure", False),
    (None, None, "unknown", None),
])
def test_only_the_matching_shell_completion_can_decide_a_test(project, code, status, outcome, passed):
    _completed(project, "CommandExecution", "other", exit_code=0, status="completed")
    if status:
        _completed(project, "CommandExecution", exit_code=code, status=status)
    command = {"command": "python -m pytest tests/test_parser.py"}
    response = "" if code == 1 else "12 passed"
    reply = _tool(project, "Bash", command, response=response)
    assert not _tool(project, "Bash", command, response=response)
    state = _state()
    assert state["last_test_passed"] is passed
    assert state["test_runs_this_session"] == int(passed is not None)
    assert [r["outcome"] for r in state["codex"]["tools"]] == [outcome]
    if passed is None:
        assert not reply
        assert not state.get("stall", {}).get("turn", {}).get("test_runs")
    else:
        assert ("PASS" if passed else "FAIL") in reply["additionalContext"]


PATCH = {"command": "*** Begin Patch\n*** Update File: src/one.py\n@@\n-old\n+new\n"
                    "*** Add File: src/two.py\n+data\n*** End Patch"}


def test_patch_accounts_all_confirmed_edits_once_per_call(project):
    _completed(project, "FileChange", status="completed", changes={
        str(project / "src" / "one.py"): {"type": "update"},
        str(project / "src" / "three.py"): {"type": "add"}})
    for _ in range(2):
        _tool(project, "apply_patch", PATCH, response="Exit code: 0\nApplied")
    state = _state()
    assert {Path(p).name for p in state["files_edited_this_session"]} == {"one.py", "two.py", "three.py"}
    assert state["edits_total"] == 3
    assert state["stall"]["turn"]["tools"] == 1


@pytest.mark.parametrize("response,outcome", [("Exit code: 1\nCould not apply", "failure"), ("", "unknown")])
def test_unconfirmed_patch_never_counts_an_edit(project, response, outcome):
    _tool(project, "apply_patch", PATCH, response=response)
    state = _state()
    assert not state["files_edited_this_session"]
    assert state["codex"]["tools"][-1]["outcome"] == outcome


def _seed(project):
    entries = [
        {"id": "m1", "category": "mistake", "content": "one.py dropped a column", "relevance": 9},
        {"id": "m2", "category": "mistake", "content": "two.py missed a row", "relevance": 9},
        {"id": "r1", "category": "rule", "content": "Review the schema first",
         "detector": {"paths": ["one.py"]}},
        {"id": "r2", "category": "rule", "content": "Verify row counts before editing",
         "detector": {"paths": ["two.py"], "unattended": "deny"}},
        {"id": "r3", "category": "rule", "content": "Review before publishing",
         "detector": {"command": "publish", "unattended": "deny"}},
        {"id": "r4", "category": "rule", "content": "Check the selected document",
         "detector": {"tools": ["mcp__notes__edit"], "unattended": "deny"}},
    ]
    ring = checkpoints.register_project_ring(str(project))
    (ring / "memory.json").write_bytes(json.dumps({"entries": entries}).encode())


def test_patch_checks_each_path_before_the_call(project):
    _seed(project)
    reply = _tool(project, "apply_patch", PATCH, pre=True)
    text = reply["additionalContext"]
    assert "permissionDecision" not in reply
    for part in ("dropped a column", "missed a row", "Review the schema", "Verify row counts"):
        assert part in text
    assert not _state()["files_edited_this_session"]
    _tool(project, "apply_patch", PATCH, response="Exit code: 0")
    assert sorted(r["rule_id"] for r in _state()["compliance"]["matches"]) == ["r1", "r2"]


def test_prompt_text_is_not_an_authorization_signal_for_a_codex_detector(project):
    _seed(project)
    hooks.handle({"session_id": "root", "turn_id": "turn", "cwd": str(project),
                  "hook_event_name": "UserPromptSubmit", "prompt": "Approved, go ahead."})
    reply = _tool(project, "Bash", {"command": "publish docs"}, pre=True)
    assert "Review before publishing" in reply["additionalContext"]
    assert "reads as approval" not in reply["additionalContext"]


@pytest.mark.parametrize("name,args,reason", [
    ("apply_patch", PATCH, "Verify row counts"),
    ("Bash", {"command": "publish docs"}, "Review before publishing"),
    ("mcp__notes__edit", {"note": "Release"}, "Check the selected document"),
])
def test_autonomous_rule_denial_survives_duplicate_delivery(project, monkeypatch, name, args, reason):
    _seed(project)
    with monkeypatch.context() as patch:
        patch.setenv("WINDVANE_AUTONOMY", "1")
        for _ in range(2):
            block = _tool(project, name, args, pre=True)
            assert block["permissionDecision"] == "deny"
            assert reason in block["permissionDecisionReason"]
            assert "additionalContext" not in block
    denied = [r for r in _state()["compliance"]["matches"] if r["verdict"] == "denied"]
    assert len(denied) == 1


def test_mcp_and_agent_results_account_once_without_storing_messages(project):
    _seed(project)
    _completed(project, "McpToolCall", status="completed", result={"content": []})
    for _ in range(2):
        _tool(project, "mcp__notes__edit", {"note": "Release"}, response={"content": []})
    _tool(project, "mcp__notes__edit", {"note": "Release"}, call="exec-2",
          response={"content": [], "isError": True})
    _tool(project, "collaborationspawn_agent", {"task_name": "check", "message": "private briefing"},
          call="call_a", response='{"task_name":"check"}')
    _tool(project, "collaborationwait_agent", {"timeout_ms": 5000},
          call="call_b", response='{"message":"private reply","timed_out":false}')
    state = _state()
    assert [r["outcome"] for r in state["codex"]["tools"]] == ["success", "failure", "success", "success"]
    assert len(state["compliance"]["matches"]) == 2
    assert state["stall"]["turn"]["effects"] == ["file", "delegate"]
    assert state["stall"]["turn"]["parked"]
    assert "private briefing" not in str(state) and "private reply" not in str(state)


def test_child_calls_use_the_child_state_and_keep_rule_checks(project):
    _seed(project)
    block = _tool(project, "Bash", {"command": "publish docs"}, pre=True, agent_id="child")
    assert "Review before publishing" in block["additionalContext"]
    _tool(project, "Bash", {"command": "publish docs"}, agent_id="child")
    _tool(project, "apply_patch", PATCH, call="exec-2", agent_id="child", response="Exit code: 0")
    assert not _state()["files_edited_this_session"]
    assert not _state().get("compliance", {}).get("matches")
    child = _state("child")
    assert child["edits_total"] == 2
    assert child["codex"]["tools"][0]["outcome"] == "unknown"
    assert child["compliance"]["matches"][0]["subagent"]


def test_plan_success_replaces_the_snapshot_including_removed_steps(project):
    # Source-derived. The live hook capture did not contain update_plan.
    first = [{"step": "Account for retries", "status": "in_progress"},
             {"step": "Optional follow-up", "status": "pending"}]
    _tool(project, "update_plan", {"plan": first}, response="Plan updated")
    assert _state()["codex"]["plan"] == first
    revised = [{"step": "Account for retries", "status": "completed"}]
    _tool(project, "update_plan", {"plan": revised}, call="exec-2", response="Plan updated")
    _tool(project, "update_plan", {"plan": first}, call="exec-3", response="Plan rejected")
    assert _state()["codex"]["plan"] == revised
    _tool(project, "update_plan", {"plan": []}, call="exec-4", response="Plan updated")
    assert _state()["codex"]["plan"] == []


def test_late_shell_completion_upgrades_an_unknown_result_only_once(project):
    args = {"command": "python -m pytest"}
    assert not _tool(project, "Bash", args, response="All passed")
    _completed(project, "CommandExecution", status="failed", exit_code=1)
    for _ in range(2):
        _tool(project, "Bash", args, response="1 passed")
    state = _state()
    assert state["test_runs_this_session"] == 1 and state["last_test_passed"] is False
    assert [r["outcome"] for r in state["codex"]["tools"]] == ["failure"]


def test_add_file_checks_write_detectors_and_keeps_patch_body_private(project):
    ring = checkpoints.register_project_ring(str(project))
    rule = {"id": "r1", "category": "rule", "content": "Check new file names",
            "detector": {"tools": ["Write"], "paths": ["two.py"]}}
    (ring / "memory.json").write_bytes(json.dumps({"entries": [rule]}).encode())
    reply = _tool(project, "apply_patch", PATCH, pre=True)
    assert "Check new file names" in reply["additionalContext"]
    assert "*** Begin Patch" not in str(_state())


def test_patch_guidance_checks_only_proven_added_imports_per_file(project, monkeypatch):
    from windvane import precheck

    (project / "one.py").write_bytes(b"from lib import Keep\nfrom lib import Old\n")
    seen = []
    monkeypatch.setattr(precheck, "blast_radius", lambda file, owner: "impact " + Path(file).name)
    monkeypatch.setattr(precheck, "precheck_edit", lambda file, text, owner:
                        seen.append((Path(file).name, text)) or "imports " + Path(file).name)
    patch = """*** Begin Patch
*** Update File: one.py
@@
 from lib import Keep
-from lib import Old
+from lib import New
*** Add File: two.py
+from lib import Other
+note = 'private body'
*** Update File: missing.py
@@
-unknown
+import missing
*** End Patch"""
    reply = _tool(project, "apply_patch", {"command": patch}, pre=True)["additionalContext"]
    assert seen == [("one.py", "from lib import New"), ("two.py", "from lib import Other")]
    for file in ("one.py", "two.py"):
        assert f"impact {file}" in reply and f"imports {file}" in reply
    assert "private body" not in reply + str(_state())


@pytest.mark.parametrize("name,args", [
    ("Bash", {"command": "cat -- src/one.py"}),
    ("Bash", {"command": "Get-Content -LiteralPath 'src/one.py'"}),
    ("Read", {"file_path": "src/one.py"}),
    ("read_file", {"path": "src/one.py"}),
])
def test_read_orients_once_with_file_memories_and_no_child_or_shell_guess(project, monkeypatch, name, args):
    _seed(project)
    (project / "src").mkdir()
    (project / "src/one.py").touch()
    monkeypatch.setattr("windvane.precheck.read_context", lambda file, owner: "symbols " + Path(file).name)
    for command in ("cat src/*.py", "cat src/one.py | sort", "cat ../one.py", "echo cat src/one.py",
                    "git commit -F src/one.py", "cat src/one.py; cat src/two.py", "cat $file"):
        assert not _tool(project, "Bash", {"command": command}, pre=True)
    child = _tool(project, name, args, pre=True, agent_id="child")
    assert "windvane-read-context" not in str(child) and "dropped a column" not in str(child)
    text = _tool(project, name, args, pre=True)["additionalContext"]
    assert "symbols one.py" in text and "dropped a column" in text and "missed a row" not in text
    assert not _tool(project, "Bash", {"command": "cat src/one.py"}, pre=True, call="another")


def test_first_unambiguous_edit_scopes_deferred_workspace_guidance(project):
    sub = project / "sub"
    sub.mkdir()
    (sub / "pyproject.toml").touch()
    checkpoints.register_project_ring(str(sub))
    common._record_test_command(str(sub), "python -m pytest tests/test_sub_only.py", True)
    banner = hooks.handle(dict(hook_event_name="SessionStart", cwd=str(project), session_id="root", source="startup"))
    assert "test_sub_only" not in banner and _state()["patterns_deferred"]
    edit = {"command": "*** Begin Patch\n*** Add File: sub/m.py\n+pass\n*** End Patch"}
    assert "test_sub_only" in _tool(project, "apply_patch", edit, pre=True)["additionalContext"]
    assert "test_sub_only" not in str(_tool(project, "apply_patch", edit, pre=True, call="second"))


def test_ambiguous_patches_supply_no_import_or_body_to_the_daemon(project):
    from windvane.codex.tool_events import tool_payload

    (project / "one.py").write_bytes(b"import old\nimport old\n")
    body = """*** Begin Patch
*** Update File: one.py
@@
-import old
+import accidental
*** Add File: bad.py
+import incomplete(
*** Add File: repeated.py
+import first
*** Add File: ./repeated.py
+import second
*** Add File: strings.py
+payload = '''
+import string_only
+'''
*** End Patch"""
    data = dict(session_id="root", cwd=str(project), tool_use_id="c", turn_id="t", tool_name="apply_patch",
                tool_input={"command": body})
    sent = tool_payload("PreToolUse", data)
    assert len(sent["targets"]) == 4 and not sent.get("imports")
    assert "import " not in json.dumps(sent)


def _rollout(project, *rows, owner="root"):
    header = {"type": "session_meta", "payload": {"id": owner, "cwd": str(project)}}
    (project / "rollout.jsonl").write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in (header, *rows)))


def _event(project, name, turn="turn", **fields):
    return hooks.handle(dict(hook_event_name=name, session_id="root", turn_id=turn, cwd=str(project),
                             transcript_path=str(project / "rollout.jsonl"), **fields))


def test_child_files_follow_only_a_unique_parent_spawn_and_log_the_brief_channel(project, monkeypatch):
    _seed(project)
    (project / "one.py").touch()
    (project / "two.py").touch()
    rows = []
    for call, file in (("first", "one.py"), ("second", "two.py")):
        rows.append(dict(type="response_item", payload=dict(type="function_call", namespace="collaboration",
                         name="spawn_agent", call_id=call, arguments=json.dumps({"message": f"Review {file}."}))))
    _rollout(project, *rows)
    _completed(project, "SubAgentActivity", "first", kind="started", agent_thread_id="child")
    _completed(project, "SubAgentActivity", "second", kind="started", agent_thread_id="other")
    _event(project, "UserPromptSubmit", prompt="Check both files")
    shown = []
    monkeypatch.setattr("windvane.shown.log", lambda channel, entries, **kw: shown.append((channel, kw["call"])))
    child = _event(project, "SubagentStart", "new", agent_id="child")
    assert "dropped a column" in child and "missed a row" not in child
    assert shown[-1] == ("brief", "first")
    _completed(project, "SubAgentActivity", "second", kind="started", agent_thread_id="child")
    generic = _event(project, "SubagentStart", "new", agent_id="child")
    assert "Review the schema" in generic and "dropped a column" not in generic and "missed a row" not in generic
    assert shown[-1] == ("brief", "child")
    _rollout(project, *rows, owner="another")
    _completed(project, "SubAgentActivity", "first", kind="started", agent_thread_id="child")
    assert "dropped a column" not in _event(project, "SubagentStart", "new", agent_id="child")


def _known_error(project):
    ring = checkpoints.register_project_ring(str(project))
    entry = dict(id="m", category="mistake", relevance=9,
                 content="MISTAKE: TypeError: expected integer for widget count - Fix: convert the count")
    (ring / "memory.json").write_bytes(json.dumps({"entries": [entry]}).encode())


@pytest.mark.parametrize("name,args,response", [
    ("mcp__fixture__count", {}, {"isError": True, "content": [{"type": "text", "text":
        "TypeError: expected integer for widget count\nprivate body"}]}),
    ("apply_patch", PATCH, "Exit code: 1\nOutput:\nTypeError: expected integer for widget count\n+private body"),
    ("collaborationspawn_agent", {"message": "private body"},
     '{"error":{"message":"TypeError: expected integer for widget count"}}'),
])
def test_non_shell_failures_can_match_a_known_fix_without_replaying_private_text(project, name, args, response):
    _known_error(project)
    text = _tool(project, name, args, response=response)
    assert "convert the count" in str(text)
    assert "private body" not in str(text) + str(_state())
    assert not _tool(project, name, args, response=response)


def test_late_and_nested_results_reach_the_recorder_once_even_without_a_hook_retry(project):
    _rollout(project)
    args = {"command": "python -m pytest tests/test_widget.py"}
    _tool(project, "Bash", args, call="inner")
    assert _state()["codex"]["tools"][-1]["outcome"] == "unknown"
    _completed(project, "CommandExecution", "inner", command=["sh", "-c", args["command"]],
               status="failed", exit_code=1, aggregated_output="test failed")
    _completed(project, "CommandExecution", "nested", command=["sh", "-c", "echo result"],
               status="completed", exit_code=0)
    _completed(project, "CommandExecution", "unknown", command=["sh", "-c", args["command"]],
               status="completed", exit_code=None)
    for _ in range(2):
        _event(project, "Stop")
    state = _state()
    receipts = {r["id"]: r["outcome"] for r in state["codex"]["tools"]}
    assert receipts["inner"] == "failure" and receipts["nested"] == "success"
    assert receipts.get("unknown", "unknown") == "unknown"
    assert state["test_runs_this_session"] == 1 and state["last_test_passed"] is False
    assert "FAIL Test tracked" in _event(project, "UserPromptSubmit", "next", prompt="Continue")
    assert "FAIL Test tracked" not in _event(project, "UserPromptSubmit", "again", prompt="Next")
    _tool(project, "Bash", args, call="inner")
    assert _state()["test_runs_this_session"] == 1


def test_late_mcp_failure_after_stop_supplies_one_fix_on_the_next_prompt(project):
    _known_error(project)
    _rollout(project)
    _tool(project, "mcp__fixture__count", {}, call="inner")
    _event(project, "Stop")
    _completed(project, "McpToolCall", "inner", server="fixture", tool="count", status="failed",
               error={"message": "TypeError: expected integer for widget count"})
    assert "convert the count" in _event(project, "UserPromptSubmit", "next", prompt="Continue")
    assert _state()["codex"]["tools"][-1]["outcome"] == "failure"
    assert "convert the count" not in _event(project, "UserPromptSubmit", "again", prompt="Next")


@pytest.mark.parametrize("bad", ["thread", "turn", "duplicate", "reverted", "type"])
def test_late_ambiguous_or_unbound_record_cannot_turn_unknown_into_pass(project, bad):
    _rollout(project, dict(type="event_msg", payload=dict(type="task_started", turn_id="turn")),
             owner="other" if bad == "thread" else "root")
    _tool(project, "Bash", {"command": "python -m pytest tests/test_widget.py"})
    item = dict(type="CommandExecution", id="exec-1", status="completed", exit_code=0,
                command=["python", "-m", "pytest", "tests/test_widget.py"])
    if bad == "type":
        item["type"] = "FileChange"
    record = dict(type="event_msg", payload=dict(type="item_completed", item=item,
                  turn_id="other" if bad == "turn" else "turn"))
    with (project / "rollout.jsonl").open("ab") as stream:
        stream.write(json.dumps(record).encode() + b"\n")
        if bad == "reverted":
            stream.write(b'{"type":"event_msg","payload":{"type":"thread_rolled_back","num_turns":1}}\n')
    if bad == "duplicate":
        _completed(project, "CommandExecution", status="failed", exit_code=1)
    _event(project, "Stop")
    assert _state()["codex"]["tools"][0]["outcome"] == "unknown"
    assert not _state().get("test_runs_this_session")


def test_late_success_after_stop_does_not_count_in_the_next_stall_turn(project):
    _rollout(project)
    _tool(project, "Bash", {"command": "python -m pytest tests/test_widget.py"})
    _event(project, "Stop")
    _completed(project, "CommandExecution", command=["sh", "-c", "python -m pytest tests/test_widget.py"],
               status="completed", exit_code=0, aggregated_output="1 passed")
    _event(project, "UserPromptSubmit", "next", prompt="Continue")
    state = _state()
    assert state["last_test_passed"] is True
    assert state["stall"]["turn"]["tools"] == 0


@pytest.mark.parametrize("bad", ["turn", "thread", "rollback"])
def test_hook_retry_respects_the_same_turn_and_thread_boundaries(project, bad):
    _rollout(project)
    args = {"command": "python -m pytest tests/test_widget.py"}
    _tool(project, "Bash", args)
    item = dict(type="CommandExecution", id="exec-1", status="completed", exit_code=0)
    record = dict(type="event_msg", payload=dict(type="item_completed", item=item,
                  thread_id="other" if bad == "thread" else "root", turn_id="other" if bad == "turn" else "turn"))
    with (project / "rollout.jsonl").open("ab") as stream:
        stream.write(json.dumps(record).encode() + b"\n")
        if bad == "rollback":
            stream.write(b'{"type":"event_msg","payload":{"type":"thread_rolled_back","num_turns":1}}\n')
    _tool(project, "Bash", args)
    assert _state()["codex"]["tools"][0]["outcome"] == "unknown"
    assert not _state().get("test_runs_this_session")


def test_disabled_background_work_is_explicit_even_for_an_already_warm_daemon(project, monkeypatch):
    import os

    seen = []
    monkeypatch.setenv("WINDVANE_LIVE_MINE", "100")
    monkeypatch.setattr(hooks.daemon_client, "dispatch", lambda *_: seen.append(os.environ["WINDVANE_LIVE_MINE"]))
    _event(project, "Stop")
    assert seen == ["0"] and os.environ["WINDVANE_LIVE_MINE"] == "100"
