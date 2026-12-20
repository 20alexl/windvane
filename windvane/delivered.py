"""What windvane last put into a session's context, by kind.

Every hook's output passes through here: the kinds it carried (rules, the
checkpoint, history, a file's reminders, a context or budget note) are named
from the markers the engine writes, and the newest set is kept per session
in ``sessions/<id>.delivered`` so the pane and the Codex status can show it.
"""

import json
import time
from pathlib import Path

from windvane import atomic

SUFFIX = ".delivered"
MAX_LABELS = 4

# (label, markers): a kind counts when any of its markers is in the text.
GROUPS = (
    ("rules", ("Rules (", "<windvane-rule>")),
    ("checkpoint", ("CHECKPOINT [", "CHECKPOINT NOW", "Checkpoint fallback", "No deliberate checkpoint",
                    "Plan mode exited", "banked state")),
    ("history", ("Worked on:", "Recurring errors:", "Recurring struggles:")),
    ("read", ("<windvane-read-context>",)),
    ("edit", ("<windvane-edit-reminder>", "<windvane-precheck>", "<windvane-blast-radius>")),
    ("tests", ("<windvane-test-tracked>",)),
    ("search", ("<windvane-search>",)),
    ("context", ("Context pressure", "COMPACT AT A STEP END", "Compaction point", "Estimated Codex context")),
    ("budget", ("Usage budget",)),
    ("stall", ("<windvane-stall>", "<windvane-halt>")),
    ("error", ("<windvane-error>", "<windvane-error-tracked>")),
)


def labels(output: str) -> list:
    """The kinds a hook's output carried, in GROUPS order. A PreToolUse
    deny counts as a rule denial; its reason is not context."""
    found = []
    text = output
    try:
        block = json.loads(output)["hookSpecificOutput"]
        if block.get("permissionDecision") == "deny":
            found.append("rule denial")
        text = block.get("additionalContext", "") or ""
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    found.extend(name for name, markers in GROUPS if any(m in text for m in markers))
    return found[:MAX_LABELS]


def path_for(state_file: Path) -> Path:
    return state_file.with_name(state_file.stem + SUFFIX)


def record(state_file: Path, output: str, now: "float | None" = None) -> None:
    """Keep the kinds of the newest output that carried any. Never raises."""
    try:
        found = labels(output)
        if found:
            atomic.write_json(path_for(state_file), {"at": now or time.time(), "labels": found})
    except Exception:
        pass


def read(state_file: Path) -> dict:
    try:
        data = json.loads(path_for(state_file).read_bytes())
        if isinstance(data.get("labels"), list) and isinstance(data.get("at"), (int, float)):
            return data
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {}
