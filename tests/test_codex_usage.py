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


def test_only_a_new_measurement_can_restore_pressure_after_a_rollback(tmp_path):
    prior = [event("task_started", turn_id="one"), *sample(165_000),
             event("task_started", turn_id="removed"), event("thread_rolled_back", num_turns=1)]
    assert reading(tmp_path, *prior) is None
    request, echo = sample(41_000)
    request["payload"]["turn_id"] = "new"
    start = event("task_started", turn_id="new", model_context_window=200_000)
    assert reading(tmp_path, *prior, start, request) is None
    fresh = reading(tmp_path, *prior, start, request, echo)
    assert fresh and (fresh.used, fresh.window) == (41_000, 200_000)


def test_weekly_budget_in_the_primary_slot_is_independent_of_context(tmp_path):
    from windvane.codex.usage import read_status

    reset = int(time.time()) + 3600
    rate = {"window_minutes": 10_080, "used_percent": 96.5, "resets_at": reset}
    limits = {"primary": rate, "secondary": None, "credits": "private", "plan_type": "private"}
    path = write_rollout(tmp_path, event("token_count", rate_limits=limits, info=None))
    usage, budget = read_status(path, session_key("main"), str(tmp_path), "")
    assert usage is None
    assert budget == {"rate_limits": {"seven_day": {"pct": 96.5, "resets_at": reset}}}


def test_budget_updates_do_not_erase_or_refresh_a_measured_response(tmp_path):
    from windvane.codex.usage import read_status

    reset = int(time.time()) + 1800
    limits = {"primary": {"window_minutes": 45, "used_percent": 90, "resets_at": reset},
              "secondary": {"window_minutes": 300, "used_percent": 99, "resets_at": reset + 20}}
    request, echo = sample(41_000)
    first = reading(tmp_path, request, echo)
    path = write_rollout(tmp_path, request, echo, event("token_count", rate_limits=limits, info=None))
    usage, budget = read_status(path, session_key("main"), str(tmp_path), "alpha")
    assert first and usage == first
    assert budget == {"rate_limits": {"five_hour": {"pct": 99, "resets_at": reset + 20},
                                      "45_minute": {"pct": 90, "resets_at": reset}}}


def test_unknown_or_ambiguous_budget_cannot_revive_an_older_reading(tmp_path):
    from windvane.codex.usage import read_status

    now = int(time.time())
    rate = {"window_minutes": 300, "used_percent": 94, "resets_at": now + 3600}
    recent = event("token_count", rate_limits={"primary": rate})
    stale = {**recent, "timestamp": "2024-01-01T00:00:00.000Z"}
    conflict = {"primary": rate, "secondary": {**rate, "used_percent": 3}}
    for last in (stale, event("token_count", thread_id="foreign", rate_limits={"primary": rate}),
                 event("token_count", rate_limits=None),
                 event("token_count", rate_limits={"primary": {**rate, "window_minutes": None}}),
                 event("token_count", rate_limits={"primary": {**rate, "resets_at": now}}),
                 event("token_count", rate_limits={"primary": {**rate, "used_percent": True}}),
                 event("token_count", rate_limits={"primary": {**rate, "used_percent": 101}}),
                 event("token_count", rate_limits=conflict)):
        path = write_rollout(tmp_path, recent, last)
        assert read_status(path, session_key("main"), str(tmp_path), "alpha")[1] is None


def test_skipping_a_long_prefix_preserves_a_complete_pair(tmp_path):
    large = row("response_item", content="x" * 300_000)
    assert reading(tmp_path, large, *sample(180_000)).used == 180_000
    assert reading(tmp_path, *sample(180_000), large) is None


@pytest.fixture
def store(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("CODEX_HOME", str(tmp_path / "home"))
        patch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        patch.setenv("WINDVANE_DIR", str(tmp_path / "store"))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_LIVE_MINE", "0")
        patch.setenv("WINDVANE_DEFAULT_RULES", "0")
        for key in ("OUTPUT_RESERVE", "HEADSUP_PERCENT", "LAST_CALL_PERCENT", "EARLY_COMPACTION", "RESULT_BUDGET"):
            patch.delenv("WINDVANE_" + key, raising=False)
        patch.chdir(tmp_path)
        yield tmp_path


def test_only_the_early_mark_uses_plugin_options_and_no_claude_mirror(store, monkeypatch):
    from windvane import config, pressure

    def unexpected(*args):
        pytest.fail("Codex tried to use Claude's mirror or marks")

    monkeypatch.setattr(config, "plugin_config", lambda: {"output_reserve": 100_000, "last_call_percent": 20})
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


def test_early_mark_heads_up_and_last_call_each_arrive_once(store, monkeypatch):
    monkeypatch.setenv("WINDVANE_EARLY_COMPACTION", "40.5%")
    write_rollout(store, *sample(76_736))
    hook(store, "SessionStart", source="startup")
    assert "windvane-context" not in tool(store, "below")
    for number, (used, label) in enumerate(((76_737, "Early mark"), (137_473, "Heads-up"),
                                            (147_473, "CHECKPOINT NOW"))):
        write_rollout(store, *sample(used))
        assert label in tool(store, f"at-{number}")
        assert "windvane-context" not in tool(store, f"after-{number}")
    hook(store, "PostCompact", trigger="manual")
    write_rollout(store, *sample(90_000))
    assert "Early mark" in hook(store, "UserPromptSubmit", prompt="Continue", turn_id="next")


def post_sample(project, used, **overrides):
    data = dict(kind="sampling", status="completed", thread_id="main", turn_id="one",
                request_id="generation", attempt_number=1, response_id="response",
                token_usage=sample(used)[0]["payload"]["usage"])
    return hook(project, "PostModelRequest", **{**data, **overrides})


def test_completed_sample_uses_its_own_window_before_the_rollout_count_lands(store):
    write_rollout(store, event("task_started", turn_id="one", model_context_window=200_000),
                  row("turn_context", turn_id="one", model="alpha"))
    hook(store, "SessionStart", source="startup")
    assert not post_sample(store, 180_000)
    assert "90%" in saved_context(store)
    assert "CHECKPOINT NOW" in tool(store, "first")
    assert "windvane-context" not in tool(store, "second")


@pytest.mark.parametrize("boundary", [
    [row("compacted")], [event("turn_aborted")], [event("stream_error")],
    [event("item_completed", item={"type": "ContextCompaction"})],
    [row("turn_context", turn_id="two", model="alpha")],
    [row("turn_context", turn_id="one", model="beta")],
    [event("token_count", info={"model_context_window": 200_000})],
    sample(85_000), sample(180_000, window=250_000),
])
def test_sample_cannot_override_a_reset_or_conflicting_count(store, boundary):
    start = [event("task_started", turn_id="one", model_context_window=200_000),
             row("turn_context", turn_id="one", model="alpha")]
    write_rollout(store, *start)
    hook(store, "SessionStart", source="startup")
    post_sample(store, 180_000)
    assert "90%" in saved_context(store)
    write_rollout(store, *start, *boundary)
    assert not saved_context(store)


def test_only_the_latest_completed_root_attempt_counts(store):
    write_rollout(store, event("task_started", turn_id="one", model_context_window=200_000),
                  row("turn_context", turn_id="one", model="alpha"))
    hook(store, "SessionStart", source="startup")
    for fields in ({"agent_id": "child"}, {"thread_id": "other"}, {"kind": "foreground_compaction"},
                   {"status": "failed"}, {"status": "cancelled"}, {"token_usage": None},
                   {"turn_id": "other"}, {"attempt_number": True}):
        post_sample(store, 180_000, **fields)
        assert not saved_context(store)
    post_sample(store, 180_000, attempt_number=2, response_id="final")
    assert "90%" in saved_context(store)
    post_sample(store, 40_000, attempt_number=1)
    assert "90%" in saved_context(store)
    post_sample(store, 0, status="failed", request_id="next")
    assert not saved_context(store)


def test_new_model_sample_survives_its_own_switch_and_only_its_matching_echo(store):
    start = [event("task_started", turn_id="one", model_context_window=200_000),
             row("turn_context", turn_id="one", model="beta")]
    write_rollout(store, *start)
    hook(store, "SessionStart", source="startup")
    post_sample(store, 180_000, model="beta")
    assert "90%" in saved_context(store)
    request, echo = sample(180_000, model="beta")
    request["payload"]["response_id"] = "other"
    write_rollout(store, *start, request, echo)
    assert not saved_context(store)
    request["payload"]["response_id"] = "response"
    write_rollout(store, *start, request)
    assert "90%" in saved_context(store)
    write_rollout(store, *start, request, echo)
    assert "90%" in saved_context(store)
    hook(store, "PostCompact", trigger="auto", model="beta")
    assert not saved_context(store)


@pytest.mark.parametrize("window, head, last", [(95_000, 43_250, 48_000), (258_400, 179_880, 192_800)])
def test_default_marks_allow_for_the_native_limit(store, window, head, last):
    from windvane.codex.usage import pressure_band

    assert [pressure_band(n, window, str(store)) for n in (head - 1, head, last - 1, last)] == [
        "clear", "headsup", "headsup", "checkpoint",
    ]


def test_configured_limit_sets_marks_but_fill_uses_the_whole_window(store, monkeypatch):
    from windvane import pressure

    home = store / "home"
    home.mkdir()
    config = home / "config.toml"
    original = b"model_context_window = 500_000\nmodel_auto_compact_token_limit = 450_000\n"
    config.write_bytes(original)
    monkeypatch.setenv("WINDVANE_EARLY_COMPACTION", "40%")
    path = write_rollout(store)
    state = {"run": {"codex_transcript_path": path}, "pressure": {"codex_model": "alpha"}}
    for count, mark in ((179_999, "clear"), (180_000, "early"), (374_249, "early"),
                        (374_250, "headsup"), (397_999, "headsup"), (398_000, "checkpoint")):
        write_rollout(store, *sample(count, window=475_000))
        a = pressure.current_assessment(state, session_key("main"), str(store))
        assert a["band"] == mark and a.get("limit") == 450_000
    assert a["fill_pct"] == "84%"
    assert config.read_bytes() == original


def test_only_trusted_project_layers_can_override_the_limit_for_a_thread(store):
    pytest.importorskip("tomllib")
    from windvane import pressure

    home, child = store / "home", store / "src"
    home.mkdir()
    (store / ".git").mkdir()
    (store / ".git/HEAD").write_bytes(b"ref: refs/heads/main\n")
    for directory, value in ((store, 120_000), (child, 110_000)):
        (directory / ".codex").mkdir(parents=True)
        (directory / ".codex/config.toml").write_bytes(f"model_auto_compact_token_limit={value}\n".encode())
    path = write_rollout(child, *sample(85_000))
    state = {"run": {"codex_transcript_path": path}, "pressure": {"codex_model": "alpha"}}

    def limit(*decisions):
        base = "model_auto_compact_token_limit=160000\n"
        for directory, trust in decisions:
            base += f'[projects.{json.dumps(str(directory))}]\ntrust_level="{trust}"\n'
        (home / "config.toml").write_bytes(base.encode())
        return pressure.current_assessment(state, session_key("main"), str(store))["limit"]

    assert limit() == 160_000
    assert limit((store, "trusted")) == 110_000
    assert limit((store, "trusted"), (child, "untrusted")) == 120_000
    assert limit((store, "untrusted")) == 160_000
    (child / ".codex/config.toml").write_bytes(b"model_auto_compact_token_limit = 500000\n")
    assert limit((child, "trusted")) == 189_473


@pytest.mark.parametrize("layer", ["plugin", "user"])
def test_early_mark_follows_shared_settings_and_native_limit(store, layer):
    home = store / "home"
    home.mkdir()
    (home / "config.toml").write_bytes(b"model_auto_compact_token_limit = 450000\n")
    options = {"early_compaction": "45%"}
    if layer == "plugin":
        settings = store / "claude/settings.json"
        data = {"pluginConfigs": {"windvane@local": {"options": options}}}
    else:
        settings = store / "store/config.json"
        data = options
    settings.parent.mkdir(exist_ok=True)
    settings.write_bytes(json.dumps(data).encode())
    write_rollout(store, *sample(202_499, window=475_000))
    hook(store, "SessionStart", source="startup")
    assert "Early mark" not in tool(store, "before")
    write_rollout(store, *sample(202_500, window=475_000))
    assert "Early mark" in tool(store, "at")
    assert "Early mark" not in tool(store, "after")


def test_prompt_and_tools_share_one_warning_per_band_and_skip_children(store):
    write_rollout(store, *sample(145_000))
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
