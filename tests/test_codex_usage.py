"""Pressure uses the last measured Codex response, never billable totals."""

from datetime import datetime, timezone
import json
import time

import pytest

from windvane.codex.session import session_key


def row(kind, **payload):
    return {"type": kind, "timestamp": datetime.now(timezone.utc).isoformat(), "payload": payload}


def event(name, **fields):
    return row("event_msg", type=name, **fields)


def sample(used, model="alpha", window=200_000):
    usage = dict(input_tokens=used - 100, cached_input_tokens=500, output_tokens=100,
                 reasoning_output_tokens=50, total_tokens=used)
    cumulative = {"total_tokens": 990_000}
    return [
        row("token_usage_record", thread_id="main", turn_id="one", model=model, usage=usage,
            thread_token_usage=cumulative, turn_token_usage=cumulative),
        event("token_count", info={"last_token_usage": usage.copy(), "total_token_usage": cumulative,
                                   "model_context_window": window}),
    ]


def write_rollout(project, *rows):
    path = project / "rollout.jsonl"
    header = row("session_meta", id="main", cwd=str(project))
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in (header, *rows)))
    return str(path)


def reading(project, *rows, **kwargs):
    from windvane.codex.usage import read_usage

    return read_usage(write_rollout(project, *rows), session_key("main"), str(project), "alpha", **kwargs)


def test_latest_response_and_echo_count_once_even_after_a_retry(tmp_path):
    result = reading(tmp_path, *sample(178_000), event("stream_error"), *sample(11_000))
    assert (result.used, result.window) == (11_000, 200_000)


@pytest.mark.parametrize("tail", [
    [event("token_count", info={"total_token_usage": {"total_tokens": 182_000}})],
    [sample(180_000)[0]],  # count has not landed yet
    [sample(180_000)[1]],  # an unpaired echo cannot supply the model
    [sample(180_000)[0], sample(175_000)[1]],
    sample(180_000, window=None),
    sample(180_000, window=True),
    sample(180_000, window=0),
    sample(180_000, window=150_000),
    sample(180_000, model="beta"),
    [event("thread_settings_applied", thread_settings={"model": "beta"}), row("turn_context", model="alpha")],
    [row("turn_context", model="beta")],
    [event("task_started", model_context_window=150_000)],
    [event("item_completed", item={"type": "ContextCompaction"})],
    [row("compacted"), sample(180_000)[1]],
    [sample(180_000)[0], row("compacted"), sample(180_000)[1]],
    [event("thread_rolled_back", num_turns=1)],
    [event("stream_error")],
    [sample(180_000)[0], event("stream_error"), sample(180_000)[1]],
    [row("turn_context", model="beta"), *sample(180_000)],
    [event("task_started", model_context_window=300_000), *sample(180_000)],
    [row("turn_context", model="alpha", turn_id="two"), *sample(180_000)],
])
def test_no_fallback_across_unknown_usage_or_a_boundary(tmp_path, tail):
    assert reading(tmp_path, *sample(175_000), *tail) is None


def test_rejects_ambiguous_or_old_response_and_recovers_after_compaction(tmp_path):
    request, echo = sample(180_000)
    for counts in (request["payload"]["usage"], echo["payload"]["info"]["last_token_usage"]):
        counts.update(input_tokens=0, output_tokens=0)
    assert reading(tmp_path, request, echo) is None
    old, echo = sample(175_000)
    old["timestamp"] = "2024-01-01T00:00:00.000Z"
    assert reading(tmp_path, old, echo) is None
    old["timestamp"] = "bad"
    assert reading(tmp_path, old, echo) is None
    assert reading(tmp_path, *sample(175_000), since=time.time()) is None
    assert reading(tmp_path, row("compacted"), echo, *sample(20_000)).used == 20_000


def test_foreign_malformed_or_unfinished_tail_suppresses_the_prior_reading(tmp_path):
    from windvane.codex.usage import read_usage

    path = write_rollout(tmp_path, *sample(175_000))
    assert read_usage(path, session_key("other"), str(tmp_path), "alpha") is None
    assert read_usage(path, session_key("main"), str(tmp_path), "") is None
    for suffix in (b"bad\n", b'{"type":"comp'):
        with (tmp_path / "rollout.jsonl").open("ab") as stream:
            stream.write(suffix)
        assert read_usage(path, session_key("main"), str(tmp_path), "alpha") is None
        write_rollout(tmp_path, *sample(175_000))


def test_skipping_a_long_prefix_preserves_a_complete_pair(tmp_path):
    large = row("response_item", content="x" * 300_000)
    assert reading(tmp_path, large, *sample(180_000)).used == 180_000
    assert reading(tmp_path, *sample(180_000), large) is None


@pytest.fixture
def store(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("WINDVANE_DIR", str(tmp_path / "store"))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_LIVE_MINE", "0")
        patch.setenv("WINDVANE_DEFAULT_RULES", "0")
        for key in ("OUTPUT_RESERVE", "HEADSUP_PERCENT", "LAST_CALL_PERCENT", "RESULT_BUDGET"):
            patch.delenv("WINDVANE_" + key, raising=False)
        patch.chdir(tmp_path)
        yield tmp_path


def test_codex_uses_shared_marks_but_no_claude_settings_or_mirror(store, monkeypatch):
    from windvane import config, pressure

    def unexpected(*args):
        pytest.fail("Codex tried to use Claude's settings, mirror or marks")

    monkeypatch.setattr(config, "plugin_config", unexpected)
    monkeypatch.setattr(pressure, "read_mirror", unexpected)
    monkeypatch.setattr(pressure, "write_marks", unexpected)
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "100000")
    monkeypatch.setenv("WINDVANE_HEADSUP_PERCENT", "50")
    monkeypatch.setenv("WINDVANE_LAST_CALL_PERCENT", "70")
    sid = session_key("main")
    path = write_rollout(store, *sample(100_000))
    state = {"run": {"codex_transcript_path": path}, "pressure": {"codex_model": "alpha"}}
    args = state, sid, str(store)
    first, changed = pressure.nudge(*args)
    assert changed and "50%" in first and "estimated" in first.lower() and "checkpoint" in first
    assert pressure.nudge(*args) == ("", False)
    write_rollout(store, *sample(145_000))
    urgent, changed = pressure.nudge(*args)
    assert changed and "CHECKPOINT NOW" in urgent
    assert pressure.nudge(*args) == ("", False)
    saved = pressure.context_after_save(*args)
    assert "estimated" in saved.lower() and "/compact" in saved
    assert not state["pressure"].get("compact_pending")
    for text in (first, urgent, saved):
        assert "auto-compaction" not in text and "compact_now" not in text and "statusline" not in text
    write_rollout(store, row("compacted"))
    assert pressure.context_after_save(*args) == ""
    assert pressure.nudge(*args) == ("", False)


def hook(project, event, model="alpha", **fields):
    from windvane.codex import hooks

    return hooks.handle(dict(hook_event_name=event, cwd=str(project), session_id="main",
                             transcript_path=str(project / "rollout.jsonl"), model=model, **fields))


def tool(project, call, *, event="PostToolUse", **fields):
    return hook(project, event, tool_use_id=call, turn_id="turn", tool_name="mcp__fixture__read",
                tool_input={}, tool_response={"isError": False}, **fields)


def saved_context(project):
    from windvane import checkpoints, tools

    with checkpoints.session_scope(session_key("main")):
        return tools._context_after_save(str(project))


def test_prompt_and_tools_share_one_warning_per_band_and_skip_children(store):
    write_rollout(store, *sample(155_000))
    hook(store, "SessionStart", source="startup")
    first = hook(store, "UserPromptSubmit", prompt="Continue", turn_id="turn")
    assert "Estimated Codex" in first and "CHECKPOINT NOW" not in first
    assert "Estimated Codex" not in tool(store, "one")
    write_rollout(store, *sample(185_000))
    assert "Estimated Codex" not in tool(store, "child", agent_id="other")
    assert "CHECKPOINT NOW" in tool(store, "two")
    assert "Estimated Codex" not in tool(store, "three")
    assert "/compact" in saved_context(store)


def test_hook_model_switch_out_and_back_cannot_resurrect_a_lagging_rollout(store):
    write_rollout(store, *sample(180_000))
    hook(store, "SessionStart", source="startup")
    assert "/compact" in saved_context(store)
    tool(store, "one", event="PreToolUse", model="beta")
    assert not saved_context(store)
    assert "Estimated Codex" not in tool(store, "two", model="alpha")
    assert not saved_context(store)
    write_rollout(store, *sample(170_000))
    assert "CHECKPOINT NOW" in tool(store, "three")
    assert "Estimated Codex" not in tool(store, "four", model=None)
    assert not saved_context(store)


def test_two_quick_compacts_each_need_a_fresh_measurement(store):
    write_rollout(store, *sample(180_000))
    hook(store, "SessionStart", source="startup")
    assert "CHECKPOINT NOW" in tool(store, "one")
    for number in ("two", "three"):
        hook(store, "PostCompact", trigger="auto")
        assert not saved_context(store)
        assert "Estimated Codex" not in tool(store, number + "-stale")
        write_rollout(store, *sample(180_000))
        assert "CHECKPOINT NOW" in tool(store, number)
    hook(store, "SessionStart", source="compact")
    assert not saved_context(store)


def test_save_answers_the_high_reading_before_its_tool_hook(store):
    from windvane.codex.session import request_for
    from windvane.codex.transport import dispatch

    write_rollout(store, *sample(180_000))
    hook(store, "SessionStart", source="startup")
    req = request_for("checkpoint", {"operation": "save", "task_description": "Check pressure"},
                      {"threadId": "main"})
    reply = dispatch(req)
    assert not reply["isError"] and "/compact" in reply["text"]
    after = hook(store, "PostToolUse", tool_use_id="save", turn_id="one", tool_name="mcp__windvane__checkpoint",
                 tool_input=req["arguments"], tool_response={"content": [{"text": reply["text"]}]})
    assert "CHECKPOINT NOW" not in after
    assert "CHECKPOINT NOW" not in tool(store, "next")
