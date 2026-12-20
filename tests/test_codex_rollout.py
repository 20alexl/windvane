"""Read Codex's on-disk envelopes through the public draft reader."""

import json

from windvane.codex.rollout import read_rollout
from windvane.codex.session import session_key


def line(kind, **payload):
    row = {"timestamp": "T", "type": kind, "payload": payload}
    return json.dumps(row).encode() + b"\n"


def header(project, **extra):
    return line("session_meta", id="thread", cwd=str(project), **extra)


def snapshot(path, project, **options):
    return read_rollout(str(path), session_key("thread"), str(project), **options)


def test_hook_thread_and_descendant_project_bind_only_safe_metadata(tmp_path):
    path = tmp_path / "rollout.jsonl"
    child = tmp_path / "sub"
    child.mkdir()
    meta = header(child, cli_version="0.179.0", source="vscode", originator="codex-tui",
                  session_id="another", base_instructions="hidden")
    context = line("turn_context", turn_id="turn")
    path.write_bytes(meta + context)
    result = snapshot(path, tmp_path)
    assert result.valid and not result.incomplete
    assert result.rows == [json.loads(context)]
    assert result.meta == {"id": "thread", "cwd": str(child), "cli_version": "0.179.0"}
    assert result.offset == len(meta + context)
    assert result.identity is not None
    assert not read_rollout(str(path), session_key("another"), str(tmp_path)).valid
    assert not snapshot(path, tmp_path / "sibling").valid


def test_tail_starts_on_record_boundary_and_retries_partial_json(tmp_path):
    path = tmp_path / "rollout.jsonl"
    context = line("turn_context", turn_id="current")
    partial = line("event_msg", type="task_complete")
    prefix = header(tmp_path) + line("turn_context", turn_id="earlier")
    path.write_bytes(prefix + context + partial[:-1])
    for overlap in (0, 4):
        result = snapshot(path, tmp_path, limit=len(context + partial) - 1 + overlap)
        assert result.valid and result.incomplete
        assert result.rows == [json.loads(context)]
        assert result.offset == len(prefix + context)
    with path.open("ab") as stream:
        stream.write(b"\n")
    result = snapshot(path, tmp_path, limit=len(context + partial))
    assert result.rows == [json.loads(context), json.loads(partial)]
    assert result.offset == path.stat().st_size
    assert result.incomplete


def test_compaction_preserves_original_work_and_drops_embedded_history(tmp_path):
    path = tmp_path / "rollout.jsonl"
    work = line("response_item", type="message", role="user", content=[])
    compact = line("compacted", message="summary", replacement_history=[json.loads(work)],
                   retained_context=["hidden"])
    damage = b'bad\nnull\n{"type":"event_msg","payload":[]}\n'
    latest = line("token_usage_record", total_tokens=3)
    path.write_bytes(header(tmp_path) + work + line("future_event") + compact + damage + latest)
    result = snapshot(path, tmp_path)
    assert result.valid and result.incomplete
    assert result.rows == [json.loads(work), json.loads(line("compacted", message="summary")), json.loads(latest)]
    assert result.offset == path.stat().st_size


def test_rechecks_replaced_and_truncated_file_and_rejects_mixed_or_excluded_sources(tmp_path):
    path = tmp_path / "rollout.jsonl"
    work = line("turn_context", turn_id="first")
    path.write_bytes(header(tmp_path) + work)
    old = snapshot(path, tmp_path)
    newer = tmp_path / "other.jsonl"
    newer.write_bytes(header(tmp_path) + line("turn_context", turn_id="other"))
    newer.replace(path)
    current = snapshot(path, tmp_path)
    assert current.valid and old.identity != current.identity
    assert current.rows[0]["payload"]["turn_id"] == "other"
    path.write_bytes(header(tmp_path))
    assert snapshot(path, tmp_path).rows == []
    for data in (
        header(tmp_path, source={"subagent": "review"}),
        header(tmp_path, thread_source="review"),
        header(tmp_path) + work + line("session_meta", id="different", cwd=str(tmp_path)),
        header(tmp_path)[:-1],
    ):
        path.write_bytes(data)
        result = snapshot(path, tmp_path)
        assert not result.valid and not result.rows
    archived = tmp_path / "archived_sessions" / path.name
    archived.parent.mkdir()
    archived.write_bytes(header(tmp_path) + work)
    assert not snapshot(archived, tmp_path).valid


def test_rollback_keeps_known_turns_and_revert_discards_uncertain_history(tmp_path):
    path = tmp_path / "rollout.jsonl"
    first = line("event_msg", type="task_started", turn_id="one")
    context = line("turn_context", turn_id="one")
    second = line("event_msg", type="task_started", turn_id="two")
    dropped = line("turn_context", turn_id="two") + line("event_msg", type="task_complete")
    rollback = line("event_msg", type="thread_rolled_back", num_turns=1)
    latest = line("turn_context", turn_id="three")
    path.write_bytes(header(tmp_path) + first + context + second + dropped + rollback + latest)
    result = snapshot(path, tmp_path)
    assert result.valid and result.rewound
    assert result.rows == [json.loads(first), json.loads(context), json.loads(latest)]
    for marker in (line("event_msg", type="thread_rollback", num_turns=True), line("revert")):
        path.write_bytes(header(tmp_path) + first + context + marker + latest)
        result = snapshot(path, tmp_path)
        assert result.rewound and result.incomplete
        assert result.rows == [json.loads(latest)]


def test_fork_only_reports_the_supplied_branch_and_marks_ancestry_incomplete(tmp_path):
    path = tmp_path / "rollout.jsonl"
    own = line("turn_context", turn_id="own")
    path.write_bytes(header(tmp_path, forked_from_id="parent", history_mode="paginated") + own)
    result = snapshot(path, tmp_path)
    assert result.valid and result.incomplete and not result.rewound
    assert result.rows == [json.loads(own)]
