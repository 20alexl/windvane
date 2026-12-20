"""Hook timing: the daemon records how long each hook waited and ran, by path."""

import json
from pathlib import Path

import pytest

from windvane import perf


@pytest.fixture
def store(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("WINDVANE_DIR", str(tmp_path / "store"))
    perf.reset()
    yield tmp_path / "store"
    perf.reset()


def test_percentiles_come_from_the_recorded_samples(store):
    for ms in range(1, 101):
        perf.record("stop_json", "bridge", wait_ms=0.0, run_ms=float(ms))
    row = perf.summary()["stop_json"]["bridge"]
    assert row["n"] == 100
    assert row["run_p50"] == pytest.approx(50.5, abs=1)
    assert row["run_p95"] == pytest.approx(95, abs=1.5)
    assert row["run_max"] == 100


def test_paths_are_kept_apart(store):
    perf.record("prompt_json", "bridge", wait_ms=1.0, run_ms=2.0)
    perf.record("prompt_json", "client", wait_ms=1.0, run_ms=2.0, client_ms=40.0)
    rows = perf.summary()["prompt_json"]
    assert set(rows) == {"bridge", "client"}
    assert rows["client"]["client_p50"] == 40.0
    assert rows["bridge"]["client_p50"] is None


def test_a_flush_writes_the_samples_for_another_process_to_read(store):
    perf.record("pre_tool_json", "client", wait_ms=3.0, run_ms=4.0, client_ms=30.0)
    perf.flush()
    data = json.loads((store / "perf.json").read_text(encoding="utf-8"))
    assert data["hooks"]["pre_tool_json"]["client"]["run"] == [4.0]
    perf.reset()  # a fresh process: memory empty, the file still there
    assert perf.summary()["pre_tool_json"]["client"]["n"] == 1


def test_samples_per_path_are_capped(store):
    for i in range(perf.KEEP + 50):
        perf.record("stop_json", "bridge", wait_ms=0.0, run_ms=float(i))
    assert perf.summary()["stop_json"]["bridge"]["n"] == perf.KEEP


def test_the_table_names_each_hook_and_path(store):
    perf.record("stop_json", "bridge", wait_ms=0.5, run_ms=12.0)
    text = perf.render()
    assert "stop_json" in text and "bridge" in text and "12" in text


def test_nothing_recorded_says_so(store):
    assert "No hook timings recorded yet" in perf.render()


# Generous on purpose: a busy test machine must not fail it, a handler that
# grew a slow path (a whole-file parse, a subprocess) must.
BUDGET_MS = {"pre_tool_json": 250.0, "bash_json": 250.0}


def test_warm_handlers_stay_inside_their_budget(tmp_path: Path, monkeypatch):
    """Unmocked: the daemon's own handler path, warm, on a fresh project."""
    import statistics
    import time

    from windvane import daemon

    monkeypatch.setenv("WINDVANE_DIR", str(tmp_path / "store"))
    proj = tmp_path / "proj"
    proj.mkdir()
    env = {"CLAUDE_PROJECT_DIR": str(proj)}
    pre = {"session_id": "perf-s1", "hook_event_name": "PreToolUse", "tool_name": "Bash",
           "tool_input": {"command": "ls"}, "tool_use_id": "t1", "cwd": str(proj)}
    post = dict(pre, hook_event_name="PostToolUse", tool_response={"stdout": "a\nb\n", "stderr": "", "exit_code": 0})
    for hook, payload in (("pre_tool_json", pre), ("bash_json", post)):
        stdin = json.dumps(payload)
        daemon._serve_hook_event_locked(hook, stdin, env)  # warm the imports
        times = []
        for i in range(15):
            stdin = json.dumps(dict(payload, tool_use_id=f"t{i}"))
            t = time.perf_counter()
            daemon._serve_hook_event_locked(hook, stdin, env)
            times.append((time.perf_counter() - t) * 1000)
        assert statistics.median(times) < BUDGET_MS[hook], (hook, sorted(times))
