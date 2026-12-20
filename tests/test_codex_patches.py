"""Redacted patch hook and FileChange payload shapes, with synthetic paths."""

import pytest

from windvane.codex.patches import patch_outcome, patch_targets


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("WINDVANE_DIR", str(tmp_path / "store"))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("WINDVANE_LIVE_MINE", "0")
        yield


def test_patch_headers_include_both_sides_of_a_move_and_ignore_diff_content():
    command = """*** Begin Patch
*** Add File: docs/new  file.txt
+*** Add File: inside
*** Update File: old.py
*** Move to: lib/new.py
@@
 *** Update File: context
-*** Delete File: old
+*** Move to: new
*** Delete File: /repo/unused
*** Update File: ./lib/../old.py
@@
-a
+b
*** End Patch"""
    assert patch_targets(command, "/repo") == {
        "/repo/docs/new  file.txt": "Write", "/repo/old.py": "Edit",
        "/repo/lib/new.py": "Write", "/repo/unused": "Edit",
    }


def test_windows_headers_and_rollout_paths_merge_in_first_seen_order():
    command = "*** Begin Patch\r\n*** Add File: docs/a.txt\r\n+text\r\n*** End Patch"
    item = {
        "type": "FileChange",
        "status": "completed",
        "changes": {
            r"C:\Repo\DOCS\a.txt": {"type": "add", "content": "text\n"},
            r"C:\repo\old.txt": {"type": "update", "move_path": "new name.txt"},
            "D:/data/file": {"type": "delete"},
        },
    }
    assert patch_targets(command, r"C:\repo", item) == {
        r"C:\repo\docs\a.txt": "Write", r"C:\repo\old.txt": "Edit",
        r"C:\repo\new name.txt": "Write", r"D:\data\file": "Edit",
    }


@pytest.mark.parametrize(("status", "expected"), [
    ("completed", "success"),
    ("failed", "failure"),
    ("in_progress", "unknown"),
    (None, "unknown"),
])
def test_only_terminal_file_changes_set_the_outcome_without_an_envelope(status, expected):
    assert patch_outcome({"type": "FileChange", "status": status}, None) == expected
    assert patch_outcome({"type": "CommandExecution", "status": status}, None) == "unknown"


@pytest.mark.parametrize(("status", "response", "expected"), [
    (None, "Exit code: 0\nWall time: 0.1 seconds\nOutput:\nA a.txt\n", "success"),
    (None, "Exit code: 12\r\nOutput:\r\nExit code: 0", "failure"),
    (None, "Output:\nExit code: 0", "unknown"),
    (None, "Exit code: 0 words", "unknown"),
    (None, {"text": "Exit code: 0"}, "unknown"),
    ("completed", "Exit code: 0", "success"),
    ("failed", "Exit code: 1", "failure"),
    ("completed", "Exit code: 1", "unknown"),
    ("failed", "Exit code: 0", "unknown"),
])
def test_only_a_leading_exit_code_consistent_with_the_rollout_counts(status, response, expected):
    item = {"type": "FileChange", "status": status} if status else {}
    assert patch_outcome(item, response) == expected
