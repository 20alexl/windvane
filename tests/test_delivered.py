"""What windvane last put into a session's context, recorded per session."""

import io
import json
import sys

from windvane import delivered


def test_labels_name_each_kind_once_in_order():
    banner = "Rules (3, demo):\n  [a] x\nCHECKPOINT [manual, 0.1h ago]: y\nWorked on: a.py"
    assert delivered.labels(banner) == ["rules", "checkpoint", "history"]


def test_labels_read_hook_json_and_a_deny():
    out = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": "Rules (1) say no"}})
    assert delivered.labels(out) == ["rule denial"]
    note = json.dumps({"hookSpecificOutput": {"additionalContext": "<windvane-context>Context pressure: 80%</windvane-context>"}})
    assert delivered.labels(note) == ["context"]


def test_plain_output_without_markers_records_nothing(tmp_path):
    state = tmp_path / "s1.json"
    delivered.record(state, "nothing windvane-shaped")
    assert not delivered.path_for(state).exists()
    delivered.record(state, "<windvane-edit-reminder>x</windvane-edit-reminder>", now=5.0)
    assert delivered.read(state) == {"at": 5.0, "labels": ["edit"]}


def test_an_event_records_what_it_printed_and_prints_it_unchanged(tmp_path, monkeypatch):
    from windvane import events
    from windvane.events import common

    monkeypatch.setenv("WINDVANE_DIR", str(tmp_path))
    monkeypatch.setattr(common, "_session_id", "s1")
    monkeypatch.setattr(common, "_init_session_id", lambda: None)
    monkeypatch.setattr(common, "is_codex", lambda: False)
    text = "Rules (1, demo):\n  [a] keep it small\n"
    monkeypatch.setattr(events, "_handler", lambda _name: (lambda _project: print(text, end="")))
    monkeypatch.setattr(sys, "argv", ["windvane.events", "session_start"])
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    events.main()
    assert buf.getvalue() == text
    assert delivered.read(tmp_path / "sessions" / "s1.json")["labels"] == ["rules"]
