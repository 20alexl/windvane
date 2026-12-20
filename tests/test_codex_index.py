"""The session index can contain both sources without changing Claude counts."""

import json
import os

import pytest

from windvane.codex.session import session_key
from windvane.mining import jsonl_reader as reader
from windvane.mining.session_index import build_project_index, resolve_project_index


@pytest.fixture
def project(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        for key, name in (("WINDVANE_DIR", "store"), ("CODEX_HOME", "client"), ("CLAUDE_CONFIG_DIR", "claude")):
            patch.setenv(key, str(tmp_path / name))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_SEMANTIC", "0")
        patch.setattr(reader, "_get_claude_projects_dir", lambda: tmp_path / "claude" / "projects")
        root = tmp_path / "project"
        root.mkdir()
        yield root


def line(kind, **payload):
    return (json.dumps({"timestamp": "2026-12-01T00:00:00Z", "type": kind, "payload": payload}) + "\n").encode()


def turn(ident, text):
    return (line("event_msg", type="task_started", turn_id=ident)
            + line("turn_context", turn_id=ident)
            + line("event_msg", type="user_message", message=text, turn_id=ident))


def write(project, sid, content, *, cwd=None, name=None, group="sessions", **fields):
    path = project.parent / "client" / group / "2026/12/01" / f"rollout-{name or sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(line("session_meta", id=sid, cwd=str(cwd or project), **fields) + content)
    return path


def test_nested_and_sibling_projects_review_and_archive_on_a_new_store(project):
    write(project, "main", turn("a", "Inspect the parser"), cwd=project / "src", git={"branch": "topic"})
    write(project, "sibling", turn("b", "Unrelated"), cwd=project.with_name("project-other"))
    write(project, "old", turn("c", "Archived"), group="archived_sessions")
    write(project, "review", turn("d", "Review"), source={"subagent": {"review": {}}})
    index = build_project_index(str(project))
    assert index and list(index.sessions) == [session_key("main")]
    meta = index.get_session(session_key("main"))
    assert meta["source"] == "codex" and meta["git_branch"] == "topic"
    assert meta["prompt_count"] == 1 and meta["last_user_message"] == "Inspect the parser"
    assert resolve_project_index(str(project)).sessions == index.sessions
    assert reader.get_session_files(str(project)) == []


def test_duplicate_thread_reuses_one_key_and_changes_rebuild_without_double_counting(project, monkeypatch):
    from windvane.mining import sources

    old = write(project, "main", turn("old", "Do not mix copies"), name="a")
    file = write(project, "main", turn("one", "Start") + b'{"type":', name="b", forked_from_id="other")
    # Use deterministic times even where creating two files ties.
    os.utime(old, (1000, 1000))
    sid = session_key("main")

    def latest():
        index = build_project_index(str(project))
        assert index.get_session_count() == 1
        return index.get_session(sid)

    first = latest()
    assert first["incomplete"] and first["prompt_count"] == 1
    assert first["processed_offset"] == file.stat().st_size - len(b'{"type":')
    with monkeypatch.context() as patch:
        patch.setattr(sources, "snapshot", lambda *_: pytest.fail("unchanged rollout decoded twice"))
        assert latest() == first
    with file.open("ab") as stream:
        stream.write(b'"event_msg","payload":{"type":"task_complete"}}' + b"\n" + turn("two", "Next"))
    assert latest()["prompt_count"] == 2
    with file.open("ab") as stream:
        stream.write(line("event_msg", type="thread_rolled_back", num_turns=1))
    rolled = latest()
    assert rolled["rewound"] and rolled["prompt_count"] == 1 and rolled["last_user_message"] == "Start"
    write(project, "main", turn("new", "Reset"), name="b")
    assert latest()["last_user_message"] == "Reset"
    replace = write(project, "main", turn("new", "Fresh"), name="replace")
    replace.replace(file)
    assert latest()["last_user_message"] == "Fresh"
    with file.open("ab") as stream:
        stream.write(line("event_msg", type="thread_reverted"))
    assert latest()["prompt_count"] == 0


def test_inherited_index_never_returns_a_codex_sibling(project):
    for name in ("left", "right"):
        (project / name).mkdir()
        write(project, name, turn(name, name), cwd=project / name)
    assert build_project_index(str(project)).get_session_count() == 2
    inherited = resolve_project_index(str(project / "left"))
    assert set(inherited.sessions) == {session_key("left")}
    assert resolve_project_index(str(project)).get_session_count() == 2


def test_archive_and_command_like_paths_are_not_alternate_sources(project):
    from windvane.mining.sources import iter_session_messages

    file = write(project, "one", turn("a", "Original"))
    meta = build_project_index(str(project)).get_session(session_key("one"))
    assert list(iter_session_messages(meta, str(project), None))
    assert not list(iter_session_messages(dict(meta, jsonl_file="../rollout-escape.jsonl"), str(project), None))
    file.rename(file.with_suffix(".archived"))
    assert not list(iter_session_messages(meta, str(project), None))
    assert not resolve_project_index(str(project))
    assert not build_project_index(str(project))
    assert not resolve_project_index(str(project))


def test_replaced_history_with_conflicting_headers_cannot_keep_the_old_index(project):
    path = write(project, "one", turn("a", "Do not reuse this"))
    assert build_project_index(str(project)).get_session_count() == 1
    with path.open("ab") as stream:
        stream.write(line("session_meta", id="different", cwd=str(project)))
    index = build_project_index(str(project))
    assert not index or not index.sessions


def test_switching_home_does_not_expose_the_first_clients_sessions(project, monkeypatch):
    write(project, "one", turn("a", "Only in the first client"))
    assert build_project_index(str(project)).get_session_count() == 1
    with monkeypatch.context() as patch:
        patch.setenv("CODEX_HOME", str(project.parent / "another-client"))
        assert not resolve_project_index(str(project))


def test_history_releases_raw_turns_before_decoding_the_next_and_can_still_rewind(project, monkeypatch):
    from windvane.codex import mining

    sizes = []
    project_messages = mining.messages

    def capture(rollout, sid):
        sizes.append(len(rollout.rows))
        yield from project_messages(rollout, sid)

    monkeypatch.setattr(mining, "messages", capture)
    rows = b"".join(turn(str(n), f"Turn number {n}") +
                    line("response_item", type="reasoning", content="private" * 5000) for n in range(12))
    rows += line("event_msg", type="thread_rolled_back", num_turns=3)
    rows += turn("next", "New direction")
    write(project, "main", rows)
    index = build_project_index(str(project))
    assert index.get_total_messages() == 10
    assert index.get_session(session_key("main"))["last_user_message"] == "New direction"
    assert max(sizes) <= 4
