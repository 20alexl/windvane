"""Codex evidence as seen by the shared mining readers."""

import json

import pytest

from windvane.codex.mining import messages
from windvane.codex.rollout import Rollout
from windvane.mining import jsonl_reader as reader


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    with monkeypatch.context() as env:
        env.setenv("WINDVANE_DIR", str(tmp_path / "store"))
        env.setenv("WINDVANE_NO_DAEMON", "1")
        yield


def row(second, kind, **payload):
    return {"timestamp": f"2026-01-01T00:00:{second:02d}Z", "type": kind, "payload": payload}


def completed(second, kind, key, **fields):
    return row(second, "event_msg", type="item_completed", item=dict(type=kind, id=key, **fields))


def project(*rows):
    return list(messages(Rollout(valid=True, rows=list(rows), meta={"cwd": "/project"}), "session"))


def test_only_the_typed_request_final_reply_and_boundary_survive_echoes():
    hidden = "omitted"
    usage = {"input_tokens": 42, "output_tokens": 7}
    result = project(
        row(0, "response_item", type="message", role="system", content=hidden),
        row(1, "response_item", type="message", role="developer", content=hidden),
        row(2, "response_item", type="message", role="user", content="# AGENTS.md instructions " + hidden),
        row(3, "response_item", type="message", role="user", content=hidden),
        completed(4, "UserMessage", "user", content=[{"type": "text", "text": "Pick the next test"}]),
        row(5, "response_item", type="message", role="assistant", phase="commentary", content=hidden),
        completed(6, "Reasoning", "thought", raw_content=hidden),
        row(7, "token_usage_record", usage=usage),
        row(8, "event_msg", type="token_count", info={"last_token_usage": usage}),
        row(9, "event_msg", type="task_complete", last_agent_message="Ready"),
        completed(10, "AgentMessage", "reply", phase="final_answer", content="Ready"),
        row(11, "compacted", message=hidden, replacement_history=[{"content": hidden}]),
        completed(12, "ContextCompaction", "boundary"),
    )
    assert [m["type"] for m in result] == ["user", "usage", "assistant", "system"]
    assert [reader.get_timestamp(m)[17:19] for m in result] == ["04", "07", "10", "11"]
    assert all(reader.get_session_id(m) == "session" for m in result)
    assert reader.is_persons_words(result[0]) and reader.extract_user_text(result[0]) == "Pick the next test"
    assert result[1]["message"]["usage"] == usage
    assert reader.extract_assistant_text(result[2]) == ["Ready"]
    assert reader.is_compaction_event(result[3])
    assert hidden not in json.dumps(result)


def test_calls_stay_paired_by_completion_without_commands_diffs_or_private_ids():
    patch = "*** Begin Patch\n*** Update File: module.py\n+private\n*** Add File: new.py\n*** End Patch"
    result = project(
        row(1, "response_item", type="custom_tool_call", name="apply_patch", call_id="private", input=patch),
        completed(2, "CommandExecution", "private-call", status="failed", exit_code=1,
                  command=["git", "commit", "-F", "private"], aggregated_output="ValueError: invalid option"),
        row(3, "response_item", type="custom_tool_call_output", call_id="private", output="Exit code: 0"),
        completed(4, "FileChange", "failed", changes={"untouched.py": {}}, status="failed"),
        row(5, "response_item", type="function_call", name="exec_command", call_id="pending"),
    )
    shell, failed, patch, edited, attempt, rejected, pending = result
    assert [reader.get_timestamp(m)[17:19] for m in result] == ["02", "02", "03", "03", "04", "04", "05"]
    assert reader.extract_tool_uses(shell)[0]["name"] == "Bash"
    assert reader.extract_tool_results(failed)[0]["is_error"]
    assert reader.extract_tool_results(failed)[0]["content"] == "ValueError: invalid option"
    assert reader.extract_file_edits(patch) == ["/project/module.py", "/project/new.py"]
    assert not reader.extract_file_edits(attempt)
    assert reader.extract_tool_results(rejected)[0]["is_error"]
    assert reader.extract_tool_uses(pending) and not reader.extract_tool_results(pending)
    for call, reply in [(shell, failed), (patch, edited), (attempt, rejected)]:
        ids = [t["id"] for t in reader.extract_tool_uses(call)]
        assert ids == [r["tool_use_id"] for r in reader.extract_tool_results(reply)]
        assert len(set(ids)) == len(ids)
        assert not reader.is_persons_words(reply)
    assert "private" not in json.dumps(result)


def test_redaction_precedes_clipping_and_covers_paths_ids_outputs_and_timestamps():
    secret = "sk-" + "q" * 32
    rows = [
        row(1, "event_msg", type="user_message", message="x" * 3990 + " " + secret),
        row(2, "event_msg", type="task_complete", last_agent_message=secret),
        completed(3, "CommandExecution", secret, status="failed", exit_code=1,
                  aggregated_output=secret + " " + "a" * 8180 + " " + secret),
        completed(4, "FileChange", "patch", status="completed", changes={secret + ".py": {}}),
        completed(5, "McpToolCall", "read", server=secret, tool="read", status="completed",
                  arguments={"message": "private-input"}, result={"content": [{"type": "text", "text": secret}]}),
    ]
    rows[0]["timestamp"] = secret
    result = list(messages(Rollout(valid=True, rows=rows, meta={"cwd": "/project"}), secret))
    serialized = json.dumps(result)
    assert "[redacted]" in serialized
    assert "qqq" not in serialized
    assert "private-input" not in serialized
    assert not list(messages(Rollout(rows=rows), "invalid"))


def test_non_timestamp_text_cannot_become_a_search_shard_name():
    prompt = row(1, "event_msg", type="user_message", message="Keep the prompt")
    prompt["timestamp"] = "../outside"
    assert reader.get_timestamp(project(prompt)[0]) == ""
