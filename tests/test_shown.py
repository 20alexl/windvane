"""The shown-memory log: one line per memory windvane put in front of the
model, with ids and times only, so whether a memory was used can be read
from the transcript later."""

import json
from pathlib import Path

import pytest

from windvane import shown
from windvane.store import MemoryStore


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("WINDVANE_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("WINDVANE_NO_DAEMON", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")


def _lines(tmp_path: Path) -> list:
    out = []
    for f in sorted((tmp_path / "store" / "shown").glob("*.jsonl")):
        out += [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
    return out


def test_a_showing_is_logged_with_ids_and_no_text(tmp_path):
    entries = [
        {"id": "r1", "category": "rule", "content": "never push unasked", "source": None},
        {"id": "m1", "category": "mistake", "content": "TypeError in x.py", "source": "session_mining"},
        {"id": "d1", "category": "decision", "content": "use one broker path", "source": "manual"},
    ]
    project = str(tmp_path / "Proj" / "app")
    shown.log("banner", entries, project=project)
    rows = _lines(tmp_path)
    assert [r["id"] for r in rows] == ["r1", "m1", "d1"]
    assert [r["origin"] for r in rows] == ["rule", "miner", "capture"]
    assert {r["channel"] for r in rows} == {"banner"} and {r["session"] for r in rows} == {"sess-1"}
    want = MemoryStore._normalize_path(project)
    assert all(isinstance(r["t"], float) and r["project"] == want for r in rows)
    text = json.dumps(rows)
    assert "never push" not in text and "TypeError" not in text and "broker" not in text


def test_a_subagent_brief_carries_the_agent_call(tmp_path):
    shown.log("brief", [{"id": "r1", "category": "rule"}], project="/p", call="toolu_01ABC")
    assert _lines(tmp_path)[0]["call"] == "toolu_01ABC"


def test_entries_without_an_id_are_skipped_and_nothing_raises(tmp_path, monkeypatch):
    shown.log("tool", [{"content": "no id"}, None, "plain"], project="/p")
    assert _lines(tmp_path) == []
    monkeypatch.setenv("WINDVANE_DIR", str(tmp_path / "file-not-dir"))
    (tmp_path / "file-not-dir").write_text("x")
    shown.log("tool", [{"id": "a"}], project="/p")  # an unwritable store costs the line only


def test_the_start_is_recorded_once(tmp_path):
    shown.log("tool", [{"id": "a"}], project="/p")
    first = (tmp_path / "store" / "shown" / "started").read_text()
    shown.log("tool", [{"id": "b"}], project="/p")
    assert (tmp_path / "store" / "shown" / "started").read_text() == first


def test_the_log_keeps_under_its_cap_by_dropping_the_oldest_month(tmp_path, monkeypatch):
    folder = tmp_path / "store" / "shown"
    folder.mkdir(parents=True)
    (folder / "2026-01.jsonl").write_bytes(b"x" * 600)
    (folder / "2026-02.jsonl").write_bytes(b"x" * 600)
    monkeypatch.setattr(shown, "CAP_BYTES", 1000)
    shown.log("tool", [{"id": "a"}], project="/p")
    left = sorted(p.name for p in folder.glob("*.jsonl"))
    assert "2026-01.jsonl" not in left and len(left) == 2


def test_the_memory_tools_log_what_they_return(tmp_path):
    from windvane import tools

    project = str(tmp_path / "p")
    store = MemoryStore()
    assert store.add_rule(project, "always run the gate", reason="r")[0]
    assert store.remember_discovery(project, "the map lives in config/map.json", auto_embed=False)[0]
    warm = tools.Warm()
    tools._memory(warm, "search", {"project_path": project, "query": "map"}, {})
    tools._memory(warm, "recall", {"project_path": project}, {})
    rows = _lines(tmp_path)
    assert {r["channel"] for r in rows} == {"tool"}
    assert len({r["id"] for r in rows}) == 2


def test_the_banner_rules_and_the_brief_are_logged(tmp_path):
    from windvane import brief

    project = tmp_path / "proj"
    project.mkdir()
    store = MemoryStore()
    assert store.add_rule(str(project), "never ship without the gate", reason="r")[0]
    brief.build(str(project), "sess-1", [], False, call="toolu_X")
    rows = _lines(tmp_path)
    assert rows and rows[0]["channel"] == "brief" and rows[0]["call"] == "toolu_X"


def test_a_reused_brief_is_logged_from_the_command_line(tmp_path):
    from windvane import brief

    project = tmp_path / "proj"
    project.mkdir()
    assert MemoryStore().add_rule(str(project), "never ship without the gate", reason="r")[0]
    got = brief.build(str(project), "sess-1", [], False, call="toolu_A")
    assert got["shown"]["rules"] and got["shown"]["rules"][0]["category"] == "rule"
    assert shown.main(["brief", "--project", got["project"], "--session", "sess-1", "--call", "toolu_B",
                       "--entries", json.dumps(got["shown"]["rules"])]) == 0
    assert [r["call"] for r in _lines(tmp_path)] == ["toolu_A", "toolu_B"]


def test_each_showing_carries_its_rank_and_a_score_when_given(tmp_path):
    shown.log("context", [{"id": "a", "score": 0.91}, {"id": "b"}], project="/p")
    rows = _lines(tmp_path)
    assert [r["rank"] for r in rows] == [1, 2]
    assert rows[0]["score"] == 0.91 and "score" not in rows[1]


def test_an_edit_to_a_file_a_shown_memory_names_is_an_outcome_once(tmp_path):
    shown.log("pre_edit", [{"id": "m1", "category": "mistake", "related_files": ["src/app.py"]},
                           {"id": "m2", "category": "mistake", "related_files": ["other.py"]}], project="/p")
    shown.touched("/p/src/app.py", "/p")
    shown.touched("/p/src/app.py", "/p")
    shown.touched("/p/src/app.py", "/p", session="another-session")
    out = [r for r in _lines(tmp_path) if "outcome" in r]
    assert [(r["outcome"], r["id"], r["session"]) for r in out] == [("file_touched", "m1", "sess-1")]


def test_a_mistake_written_again_recurs_and_is_not_counted_as_a_read(tmp_path):
    store = MemoryStore()
    project = str(tmp_path / "p")
    assert store.remember_discovery(project, "MISTAKE: KeyError in loader.py", category="mistake", auto_embed=False)[0]
    entry = store.get_project(project).entries[-1]
    assert entry.session_id == "sess-1" and entry.merge_count == 0
    reads = entry.access_count
    added, _ = store.remember_discovery(project, "MISTAKE: KeyError in loader.py", category="mistake", auto_embed=False)
    assert not added
    entry = MemoryStore().get_project(project).entries[-1]
    assert entry.merge_count == 1 and entry.access_count == reads
    assert [(r["outcome"], r["id"]) for r in _lines(tmp_path) if "outcome" in r] == [("recurred", entry.id)]


def test_the_miner_files_a_memory_under_the_session_it_came_from(tmp_path):
    store = MemoryStore()
    project = str(tmp_path / "p")
    store.remember_discovery(project, "DECISION: one broker path", category="decision",
                             source="session_mining", auto_embed=False, session_id="mined-7")
    assert store.get_project(project).entries[-1].session_id == "mined-7"


def test_a_rejected_memory_is_dismissed(tmp_path):
    from windvane import tools

    project = str(tmp_path / "p")
    store = MemoryStore()
    store.remember_discovery(project, "MISTAKE: wrong path in cfg.py", category="mistake", auto_embed=False)
    mid = store.get_project(project).entries[-1].id
    tools._memory(tools.Warm(), "acknowledge_mistake", {"project_path": project, "memory_id": mid}, {})
    assert [(r["outcome"], r["id"]) for r in _lines(tmp_path) if "outcome" in r] == [("dismissed", mid)]
