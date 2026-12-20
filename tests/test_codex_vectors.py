"""Optional local vectors use the same redacted previews as keyword search."""

import json

import pytest

from windvane import daemon, semantic
from windvane.mining import search, session_index


@pytest.fixture
def project(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        for key in ("HOME", "USERPROFILE", "WINDVANE_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            patch.setenv(key, str(tmp_path / key))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_SEMANTIC", "0")
        patch.setenv("WINDVANE_LIVE_MINE", "0")
        patch.setattr(semantic, "enabled", lambda: semantic.requested())
        observed = []

        def fake(texts):
            observed.extend(texts)
            return [[1.0, 0.0] if "checksum" in t else [0.0, 1.0] for t in texts]

        patch.setattr(daemon, "embed_batch_via_server", fake)
        patch.setattr(daemon, "embed_via_server", lambda query: [1.0, 0.0])
        path = tmp_path / "CODEX_HOME/sessions/rollout-sample.jsonl"
        path.parent.mkdir(parents=True)
        root = tmp_path / "project"
        root.mkdir()
        yield str(root), path, observed


def write(project, path, *messages, rollback=False):
    rows = [dict(type="session_meta", payload=dict(id="sample", cwd=project))]
    for n, text in enumerate(messages):
        rows.append(dict(type="event_msg", payload=dict(type="task_started", turn_id=str(n))))
        rows.append(dict(type="event_msg", payload=dict(type="user_message", message=text)))
    if rollback:
        rows.append(dict(type="event_msg", payload=dict(type="thread_rolled_back", num_turns=1)))
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))


def hits(root, method="semantic", **kw):
    return search.search_sessions(root, "integrity", method=method, **kw)


def test_opt_in_redacted_and_revision_bound_without_a_claude_index(project, monkeypatch):
    root, path, seen = project
    text = "Check the checksum tomorrow password=" + "x" * 26
    write(root, path, "Keep the old schema", text)
    index = session_index.build_project_index(root)
    assert search.build_session_embeddings(root, index) == 0 and not seen
    assert not hits(root)
    monkeypatch.setenv("WINDVANE_SEMANTIC", "1")
    assert search.build_session_embeddings(root, index) == 2
    assert len(seen) == 2 and "x" * 26 not in str(seen) and "[redacted]" in str(seen)
    assert search.build_session_embeddings(root, index) == 0 and len(seen) == 2
    for method in ("semantic", "hybrid"):
        found = hits(root, method)
        assert len(found) == 1 and "checksum" in found[0].chunk_text and "x" * 26 not in str(found)
    monkeypatch.setenv("WINDVANE_SEMANTIC", "0")
    assert not hits(root)
    assert search.search_sessions(root, "checksum", method="keyword")
    monkeypatch.setenv("WINDVANE_SEMANTIC", "1")
    monkeypatch.setenv("WINDVANE_EMBED_MODEL", "new-model")
    assert not hits(root)
    monkeypatch.delenv("WINDVANE_EMBED_MODEL")
    write(root, path, "Keep the old schema", text, rollback=True)
    assert not hits(root)
    index = session_index.build_project_index(root)
    assert not hits(root)
    assert search.build_session_embeddings(root, index) == 1 and not hits(root)
    write(root, path, text)
    index = session_index.build_project_index(root)
    assert search.build_session_embeddings(root, index) == 1 and hits(root)
    path.rename(path.parent.parent / "archive.jsonl")
    assert not hits(root)


def test_incomplete_vectors_or_source_changes_never_publish_misaligned_hits(project, monkeypatch):
    root, path, seen = project
    write(root, path, "We use checksum validation", "Consider the schema next")
    index = session_index.build_project_index(root)
    monkeypatch.setenv("WINDVANE_SEMANTIC", "1")
    for bad in ([[1, 0]], [[1, 0], [1]], [[float("nan"), 1], [1, 0]]):
        monkeypatch.setattr(daemon, "embed_batch_via_server", lambda texts: bad)
        assert not search.build_session_embeddings(root, index)
        assert not hits(root)

    def change(texts):
        write(root, path, "Replacement text")
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(daemon, "embed_batch_via_server", change)
    assert not search.build_session_embeddings(root, index) and not hits(root)


def test_mcp_search_carries_the_explicit_tier_and_rejects_unknown_methods(project, monkeypatch):
    from windvane.codex import mcp

    root, path, seen = project
    sent = []
    monkeypatch.setattr(mcp, "dispatch", lambda req: sent.append(req) or {"text": "done", "isError": False})
    args = dict(operation="search", query="a phrase", project_path=root, method="semantic")
    for switch in ("1", "0"):
        monkeypatch.setenv("WINDVANE_SEMANTIC", switch)
        assert not mcp._call("mine", args, {"threadId": "root"})["isError"]
        assert sent[-1]["env"]["WINDVANE_SEMANTIC"] == switch
        assert sent[-1]["arguments"]["method"] == "semantic"
    assert mcp._call("mine", dict(args, method="missing"), {"threadId": "root"})["isError"]
    assert len(sent) == 2
