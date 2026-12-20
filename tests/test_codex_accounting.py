"""Count identified root responses once and distinguish context snapshots."""

import json
import time

import pytest

from windvane import checkpoints, report
from windvane.codex import hooks, mcp, statusline
from windvane.codex.session import session_key
from windvane.events import common
from windvane.mining import session_index


@pytest.fixture
def project(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        for key in ("WINDVANE_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "HOME", "USERPROFILE"):
            patch.setenv(key, str(tmp_path / key))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        for key in ("LIVE_MINE", "DEFAULT_RULES", "SEMANTIC"):
            patch.setenv("WINDVANE_" + key, "0")
        root = tmp_path / "project"
        root.mkdir()
        (root / "pyproject.toml").touch()
        (tmp_path / "CODEX_HOME/sessions").mkdir(parents=True)
        patch.chdir(root)
        yield root


def row(kind, **data):
    return dict(type=kind, payload=data, timestamp="2026-12-18T12:00:00Z")


def event(kind, **data):
    return row("event_msg", type=kind, **data)


def usage(response, turn="one", n=100, owner="root"):
    return row("token_usage_record", thread_id=owner, turn_id=turn, root_turn_id=turn,
               response_id=response, model="sample", usage=dict(input_tokens=n, cached_input_tokens=n // 2,
               output_tokens=10, reasoning_output_tokens=3, total_tokens=n+10))


def write(project, *rows, owner="root"):
    path = project.parent / "CODEX_HOME/sessions" / f"rollout-{owner}.jsonl"
    header = row("session_meta", id=owner, cwd=str(project))
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in (header, *rows)))
    return path


def collect(project, path):
    return report.collect(session_key("root"), str(project), {"run": {"codex_transcript_path": str(path)}})


def test_reports_count_responses_not_echoes_or_synthetic_context_sizes(project):
    first = usage("r1")
    echo = event("token_count", info={"last_token_usage": first["payload"]["usage"]})
    reset = event("token_count", info={"last_token_usage": dict(input_tokens=0, output_tokens=0, total_tokens=42)})
    path = write(project, event("task_started", turn_id="one"), first, echo, first, echo, usage("r2", n=120),
                 row("compacted"), reset, event("item_completed", item={"type": "ContextCompaction"}),
                 event("task_started", turn_id="two"), usage("r3", "two"), usage("r4", "two", owner="child"))
    data = collect(project, path)
    counts = data["codex"]["usage"]
    assert [t["total"] for t in counts["turns"]] == [240, 110]
    assert counts["input"] == 320 and counts["output"] == 30 and counts["total"] == 350
    assert len(data["compactions"]) == 1
    assert data["compactions"][0]["pre_tokens"] == 130 and data["compactions"][0]["post_tokens"] == 42
    assert data["tokens"]["cost_usd"] is None
    md = report.render_md(data)
    assert "350" in md and "130" in md and "42" in md and "$" not in md


def test_conflicts_rollbacks_and_missing_samples_do_not_inflate_counts(project):
    path = write(project, event("task_started", turn_id="one"), usage("keep"), usage("bad"), usage("bad", n=300),
                 event("task_started", turn_id="two"), usage("gone", "two"),
                 event("thread_rolled_back", num_turns=1), event("task_started", turn_id="three"),
                 event("token_count", info={"last_token_usage": {"total_tokens": 1000}}))
    counts = collect(project, path)["codex"]["usage"]
    assert counts["total"] == 110 and counts["coverage"] == "partial"
    assert collect(project, project / "missing")["codex"]["usage"]["coverage"] == "unknown"


def test_project_includes_current_once_and_valid_indexed_peers_only(project):
    path = write(project, usage("r1"), usage("r1"))
    second = usage("r2", n=200, owner="other")
    peer = write(project, second, second, owner="other")
    session_index.build_project_index(str(project))
    for _ in range(2):
        counts = collect(project, path)["codex"]["usage"]
        assert counts["project_total"] == 320 and counts["project_sessions"] == 2
    peer.write_bytes(peer.read_bytes() + b"\n")
    counts = collect(project, path)["codex"]["usage"]
    assert counts["project_total"] == 110 and counts["project_sessions"] == 1


def test_meter_and_text_status_are_bound_to_the_thread_and_project(project):
    path = write(project, usage("r1"))
    ring = checkpoints.register_project_ring(str(project))
    rule = dict(id="r1", category="rule", content="Private example rule")
    (ring / "memory.json").write_bytes(json.dumps({"entries": [rule]}).encode())
    hooks.handle(dict(session_id="root", hook_event_name="SessionStart", source="startup",
                      cwd=str(project), transcript_path=str(path)))
    with checkpoints.session_scope(session_key("root")):
        state = common.load_state()
        state["pressure"]["last_manual_checkpoint_at"] = time.time() - 130
        common.save_state(state)
    thread = {"id": "root", "workspace": {"cwd": str(project)},
              "usage": {"context": {"used_tokens": 12000, "context_window_size": 100000}}}
    meter = json.dumps(statusline._meter(thread))
    assert "checkpoint 2m" in meter and "rules" in meter and "Private example" not in meter
    assert "checkpoint" not in json.dumps(statusline._meter(dict(thread, id="other")))
    assert "checkpoint" not in json.dumps(statusline._meter(dict(thread, workspace={"cwd": str(project.parent)})))
    reply = mcp._call("mine", {"operation": "run_status"}, {"threadId": "root"})
    text = reply["content"][0]["text"]
    assert not reply["isError"] and "110" in text and "checkpoint 2m" in text and "rules" in text
    assert "Private example" not in text and "$" not in text
