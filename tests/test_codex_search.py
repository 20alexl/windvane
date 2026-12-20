"""Search the active project's rollouts from a fresh, isolated store."""

import json

import pytest

from windvane.mining import jsonl_reader, search, session_index


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    store = tmp_path / "selected"
    sessions = tmp_path / "codex" / "sessions" / "2026" / "01" / "01"
    sessions.mkdir(parents=True)
    with monkeypatch.context() as patch:
        patch.setenv("WINDVANE_DIR", str(tmp_path / "other"))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        patch.setenv("CODEX_HOME", str(tmp_path / "codex"))
        patch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        yield root, sessions, {"windvane_storage_dir": str(store)}


def _row(kind, **payload):
    return {"type": kind, "timestamp": "2026-01-01T00:00:00Z", "payload": payload}


def _rollout(sessions, directory, thread, *rows):
    header = _row("session_meta", id=thread, cwd=str(directory), source="cli")
    path = sessions / f"rollout-{thread}.jsonl"
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in (header, *rows)))


def test_keyword_and_hybrid_use_the_selected_store_without_vectors(project):
    root, sessions, opts = project
    text = "We decided to keep the checksum table."
    _rollout(sessions, root, "one", _row("event_msg", type="user_message", message=text))
    session_index.build_project_index(str(root), **opts)

    for method in ("keyword", "hybrid"):
        hits = search.search_sessions(str(root), "checksum", method=method, **opts)
        assert [(hit.msg_type, hit.chunk_text) for hit in hits] == [("user", text)]
    assert not search.search_sessions(str(root), "checksum", since="2026-01-02", **opts)
    assert not search.search_sessions(str(root), "checksum", method="semantic", **opts)


def test_decision_expands_only_the_requested_project_in_an_inherited_index(project):
    root, sessions, opts = project
    child = root / "child"
    child.mkdir()
    (root / "sibling").mkdir()
    decision = "We chose a semaphore."
    secret = "s" * 28
    _rollout(sessions, child, "one",
             _row("event_msg", type="user_message", message=f"Limit workers. password={secret}"),
             _row("event_msg", type="task_complete", last_agent_message=decision))
    _rollout(sessions, root / "sibling", "two",
             _row("event_msg", type="user_message", message="A semaphore for the other project"))
    index = session_index.build_project_index(str(root), **opts)
    assert index.get_session_count() == 2
    assert len(search.search_sessions(str(root), "semaphore", **opts)) == 2
    hits = search.find_decision(str(child), "semaphore", **opts)
    assert [hit.chunk_text for hit in hits] == [decision]
    assert hits[0].surrounding == ["[user] Limit workers. password=[redacted]", f"[assistant] {decision}"]
    assert secret not in str(hits)


def test_replay_finds_a_confirmed_edit_without_the_patch_text(project):
    root, sessions, opts = project
    patch = "*** Begin Patch\n*** Add File: widget.py\n+hidden\n*** End Patch"
    _rollout(sessions, root, "change",
             _row("response_item", type="custom_tool_call", name="apply_patch", call_id="a", input=patch),
             _row("response_item", type="custom_tool_call_output", call_id="a", output="Exit code: 0\n"))
    session_index.build_project_index(str(root), **opts)
    hits = search.find_file_discussions(str(root), "widget.py", **opts)
    assert [(hit.chunk_text, hit.related_files) for hit in hits] == [("[edit] widget.py", ["widget.py"])]
    assert not search.search_sessions(str(root), "hidden", **opts)


def test_replaced_rollout_invalidates_cached_hits_before_and_after_reindex(project):
    root, sessions, opts = project
    _rollout(sessions, root, "one", _row("event_msg", type="user_message", message="Keep old.py"))
    session_index.build_project_index(str(root), **opts)
    assert search.search_sessions(str(root), "old", **opts)

    _rollout(sessions, root, "one", _row("event_msg", type="user_message", message="Use replacement.py instead"))
    assert not search.search_sessions(str(root), "old", **opts)
    session_index.build_project_index(str(root), **opts)
    assert not search.find_file_discussions(str(root), "old.py", **opts)
    assert len(search.search_sessions(str(root), "replacement", **opts)) == 1


def test_metadata_saves_reuse_postings_but_real_search_changes_refresh_them(project):
    root, sessions, opts = project
    _rollout(sessions, root, "one", _row("event_msg", type="user_message", message="Original checksum"))
    index = session_index.build_project_index(str(root), **opts)
    vectors = index._path.with_name("session_embeddings_index.json")
    chunk = {"session_id": "existing", "preview": "Claude parser", "msg_type": "user"}
    vectors.write_bytes(json.dumps({"chunks": [chunk]}).encode())

    def load():
        return search._load_index(vectors, index._path, str(root))

    first = load()
    assert {"original", "parser"} <= first.postings.keys()
    index.update_session(session_index.SessionMeta(session_id="existing", summary="Only metadata changed"))
    index.save()
    assert load().postings is first.postings

    _rollout(sessions, root, "one", _row("event_msg", type="user_message", message="Replacement checksum"))
    session_index.build_project_index(str(root), **opts)
    second = load()
    assert "replacement" in second.postings and "original" not in second.postings
    vectors.write_bytes(json.dumps({"chunks": [dict(chunk, preview="Updated reader")]}).encode())
    assert "reader" in load().postings and "parser" not in load().postings

    (sessions / "rollout-one.jsonl").rename(sessions / "archived")
    session_index.build_project_index(str(root), **opts)
    assert "replacement" not in load().postings
    empty = load()
    current = session_index.SessionIndex(index._path)
    current.update_session(session_index.SessionMeta(session_id="existing", prompt_count=9))
    current.save()
    assert load().postings is empty.postings


def test_mixed_index_uses_claude_previews_and_only_current_codex_rows(project, tmp_path):
    root, sessions, opts = project
    _rollout(sessions, root, "one", _row("event_msg", type="user_message", message="New checksum"))
    folder = tmp_path / "claude" / "projects" / jsonl_reader.path_to_dir_name(str(root))
    folder.mkdir(parents=True)
    text = "Keep the checksum file."
    prompt = {"type": "user", "sessionId": "existing", "message": {"content": text}}
    (folder / "existing.jsonl").write_bytes(json.dumps(prompt).encode() + b"\n")
    index = session_index.build_project_index(str(root), **opts)
    assert index.get_session_count() == 2
    sid = next(s for s in index.sessions if s != "existing")
    # Claude keywords still come from its vector index, once available.
    assert [r.chunk_text for r in search.search_sessions(str(root), "checksum", **opts)] == ["New checksum"]
    chunk = {"session_id": "existing", "jsonl_file": "existing.jsonl", "msg_offset": 1,
             "preview": text, "msg_type": "user"}
    stale = dict(chunk, session_id=sid, preview="Old checksum")
    directory = next((tmp_path / "selected" / "projects").iterdir())
    (directory / "session_embeddings_index.json").write_bytes(json.dumps({"chunks": [stale, chunk]}).encode())
    hits = search.find_decision(str(root), "checksum", **opts)
    assert [hit.chunk_text for hit in hits] == [text, "New checksum"]
    assert hits[0].surrounding == [f"[user] {text}"]


def test_a_cold_search_reads_redacted_previews_without_replaying_history(project, tmp_path, monkeypatch):
    from windvane.mining import sources

    root, sessions, opts = project
    secret = "x" * 27
    text = f"Keep checksum. password={secret} " + "word " * 80 + "tail-only"
    _rollout(sessions, root, "fresh", _row("event_msg", type="user_message", message=text))
    session_index.build_project_index(str(root), **opts)
    cache, = (tmp_path / "selected" / "projects").glob("*/codex_previews/*.json")
    stored = cache.read_text(encoding="utf-8")
    assert "checksum" in stored and "[redacted]" in stored
    assert secret not in stored and "tail-only" not in stored

    def unexpected_scan(*_):
        pytest.fail("search reread the entire rollout")

    with monkeypatch.context() as patch:
        patch.setattr(sources, "snapshot", unexpected_scan)
        hits = search.search_sessions(str(root), "checksum", **opts)
        assert len(hits) == 1 and "[redacted]" in hits[0].chunk_text


@pytest.mark.parametrize("damage", ["stale", "malformed"])
def test_damaged_preview_cache_falls_back_to_the_current_source(project, tmp_path, damage):
    root, sessions, opts = project
    _rollout(sessions, root, "fresh", _row("event_msg", type="user_message", message="New checksum"))
    session_index.build_project_index(str(root), **opts)
    cache, = (tmp_path / "selected" / "projects").glob("*/codex_previews/*.json")
    payload = json.loads(cache.read_bytes())
    if damage == "stale":
        payload["revision"] = "old"
        payload["chunks"] = []
    else:
        payload["chunks"] = [{"preview": 7}]
    cache.write_bytes(json.dumps(payload).encode())
    hits = search.search_sessions(str(root), "checksum", **opts)
    assert [hit.chunk_text for hit in hits] == ["New checksum"]
