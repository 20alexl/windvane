"""Tool facts from complete Codex rollout rows."""

import json

from windvane.codex.rollout_tools import tool_records


def response(kind, key, **fields):
    return {"type": "response_item", "payload": dict(type=kind, call_id=key, **fields)}


def completed(item_type, key, **fields):
    item = dict(type=item_type, id=key, **fields)
    return {"type": "event_msg", "payload": dict(type="item_completed", turn_id="t", item=item)}


def test_only_inner_command_completions_confirm_exits():
    command = r'py -m pytest "dir\a.py"'
    args = json.dumps({"cmd": command})
    done = completed("CommandExecution", "c", status="failed", exit_code=1,
                     command=[r"C:\System\powershell.exe", "-Command", command],
                     aggregated_output="Exit code: 0\npassword=" + "x" * 24)
    rows = [
        {"type": "turn_context", "payload": {"turn_id": "t"}},
        response("custom_tool_call", "wrapper", name="exec", input="private"),
        response("function_call", "c", name="exec_command", arguments=args),
        response("function_call", "d", name="exec_command", arguments=args),
        response("function_call_output", "d", output="Exit code: 0"),
        done, done,
        response("function_call_output", "c", output="passed"),
    ]
    assert tool_records(rows, "/p") == [
        dict(id="d", name="Bash", turn="t", pos=4, outcome="unknown",
             args={"command": command}, paths=[], output="Exit code: 0"),
        dict(id="c", name="Bash", turn="t", pos=5, outcome="failure",
             args={"command": command}, paths=[], output="Exit code: 0\npassword=[redacted]"),
    ]


def test_patch_targets_require_a_confirmed_result_and_never_expose_the_diff():
    patch = "*** Begin Patch\n*** Add File: new.py\n+private\n*** End Patch"
    rows = [
        response("custom_tool_call", "p", name="apply_patch", input=patch),
        response("custom_tool_call", "q", name="apply_patch", input=patch),
        response("custom_tool_call", "r", name="apply_patch", input=patch),
        response("custom_tool_call_output", "r", output="Exit code: 0\n"),
        response("custom_tool_call_output", "q", output="Exit code: 1\n"),
        completed("FileChange", "s", status="completed", changes={
            "old.py": {"type": "update", "move_path": "renamed.py", "diff": "private"}}),
    ]
    calls = tool_records(rows, "/p")
    assert [(c["id"], c["outcome"], c["paths"]) for c in calls] == [
        ("p", "unknown", []), ("r", "success", ["/p/new.py"]), ("q", "failure", []),
        ("s", "success", ["/p/old.py", "/p/renamed.py"]),
    ]
    assert "private" not in str(calls)


def test_only_well_formed_confirmed_plans_are_successful():
    plan = [{"step": '"A" and B', "status": "in_progress"}]
    rows = [
        response("function_call", "p", name="update_plan", arguments=json.dumps({"plan": plan})),
        response("function_call", "bad", name="update_plan", arguments="{"),
        response("function_call_output", "bad", output="Plan updated"),
        response("function_call_output", "wrong", output="Plan updated"),
        response("function_call_output", "p", output="Plan updated"),
        response("function_call", "clear", name="update_plan", arguments='{"plan": []}'),
        response("function_call_output", "clear", output="Plan updated"),
    ]
    calls = tool_records(rows, "/p")
    assert [(c["id"], c["outcome"], c["args"]) for c in calls] == [
        ("bad", "unknown", {}), ("p", "success", {"plan": plan}), ("clear", "success", {"plan": []}),
    ]


def test_mcp_result_can_override_completed_status_and_only_text_blocks_are_kept():
    blocks = [{"type": "image", "data": "private"}, {"type": "text", "text": "failed"}]
    rows = [
        completed("McpToolCall", "m", status="completed", server="test", tool="read",
                  arguments={"token": "private"}, result={"isError": True, "content": blocks}),
        response("function_call", "n", name="mcp__test__echo", arguments='{"message":"hello"}'),
        response("function_call_output", "n", output=[{"type": "input_text", "text": "a" * 9000}]),
    ]
    m, n = tool_records(rows, "/p")
    assert m["name"] == "mcp__test__read" and m["outcome"] == "failure"
    assert m["args"] == {"token": "[redacted]"} and m["output"] == "failed"
    assert n["args"] == {"message": "hello"} and n["output"] == "a" * 8192
    assert n["outcome"] == "unknown"


def test_agent_activity_counts_the_call_once_without_carrying_private_messages():
    rows = [
        response("function_call", "a", name="spawn_agent", namespace="collaboration",
                 arguments='{"message":"private"}'),
        completed("SubAgentActivity", "a", kind="started"),
        response("function_call_output", "a", output='{"task_name":"unit"}'),
        response("function_call", "b", name="wait_agent", namespace="collaboration"),
        completed("SubAgentActivity", "notice", kind="completed"),
        completed("CollabAgentToolCall", "b", tool="wait", status="completed"),
        response("function_call_output", "b", output='{"timed_out":false,"message":"private"}'),
    ]
    calls = tool_records(rows, "/p")
    assert [(c["name"], c["outcome"]) for c in calls] == [
        ("collaborationspawn_agent", "success"), ("collaborationwait_agent", "success"),
    ]
    assert "private" not in str(calls)


def test_conflicting_completions_and_unrelated_output_cannot_confirm_a_call():
    rows = [
        completed("CommandExecution", "c", command=["bash", "-lc", "py -m pytest"],
                  status="completed", exit_code=0),
        completed("CommandExecution", "c", command=["bash", "-lc", "py -m pytest"],
                  status="failed", exit_code=1),
        completed("CommandExecution", [], status="completed", exit_code=0),
        response("custom_tool_call", "p", name="apply_patch", input="*** Add File: a.py"),
        response("function_call_output", "p", output="Exit code: 0"),
        response("function_call", "f", name="mcp__test__echo",
                 arguments='{"bad":' + "[" * 600 + "]" * 600 + "}"),
        completed("CommandExecution", "d", command=["git", "status"], status="completed", exit_code=0),
    ]
    calls = tool_records(rows, "/p")
    assert [(c["id"], c["outcome"]) for c in calls if c["id"] != "f"] == [
        ("c", "unknown"), ("p", "unknown"), ("d", "success"),
    ]
    assert calls[0]["args"] == {"command": "py -m pytest"}
