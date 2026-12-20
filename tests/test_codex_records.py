"""Codex conversation records. The same turn is visible on several event streams."""

import json

import pytest

from windvane.codex import records


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("WINDVANE_DIR", str(tmp_path / "store"))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        yield


def _row(kind, **payload):
    return {"timestamp": "2026-01-01T00:00:01Z", "type": kind, "payload": payload}


def _message(role, text, phase=None):
    return _row("response_item", type="message", role=role, phase=phase,
                content=[{"type": "output_text" if role == "assistant" else "input_text", "text": text}])


def test_real_turns_are_not_replaced_by_instructions_replayed_context_or_commentary():
    prompt = {"type": "UserMessage", "content": [{"type": "text", "text": "Review the release"}]}
    reply = {"type": "AgentMessage", "phase": "final_answer", "content": [{"type": "Text", "text": "Ready."}]}
    rows = [
        _row("event_msg", type="task_started", turn_id="a"),
        _message("developer", "Private setup"), _message("user", "<environment_context>Setup only"),
        _message("user", "Other setup"), _message("user", "Review the release"),
        _row("event_msg", type="item_completed", item=prompt, turn_id="a"),
        _row("event_msg", type="item_completed", item={"type": "Reasoning", "raw_content": "private"}),
        _message("assistant", "Working", "commentary"),
        _row("event_msg", type="item_completed", item=reply, turn_id="a"),
        _message("assistant", "Ready.", "final_answer"),
        _row("event_msg", type="task_complete", last_agent_message="Ready.", turn_id="a"),
        _row("compacted", replacement_history=[_message("user", "Old setup")], message="Private summary"),
        _row("event_msg", type="item_completed", item={"type": "ContextCompaction"}),
        _row("event_msg", type="task_started", turn_id="b"),
        _message("user", "Review the release"),
        _message("assistant", "Next: verify the tag.", "final_answer"),
    ]
    result = records.conversation(rows)
    assert [(r["kind"], r.get("text")) for r in result] == [
        ("user", "Review the release"), ("assistant", "Ready."), ("compact", None),
        ("user", "Review the release"), ("assistant", "Next: verify the tag."),
    ]
    assert [r["turn"] for r in result if r["kind"] == "user"] == ["a", "b"]
    assert "private" not in json.dumps(result).lower()


def test_usage_keeps_only_measurements_and_collapses_the_count_echo():
    amounts = {"input_tokens": 43, "output_tokens": 4, "total_tokens": 47, "internal": "omit"}
    rows = [
        _row("token_usage_record", usage=amounts, turn_id="one"),
        _row("event_msg", type="token_count", info={"last_token_usage": amounts, "model_context_window": 100}),
        _row("event_msg", type="token_count", info=None),
        _row("token_usage_record", usage={"total_tokens": -1}),
        _row("unknown", message="omit"),
    ]
    result = records.conversation(rows)
    assert len(result) == 1 and result[0]["kind"] == "usage"
    assert result[0]["usage"] == {"input_tokens": 43, "output_tokens": 4, "total_tokens": 47}
    assert result[0]["window"] == 100
    assert "omit" not in str(result)
