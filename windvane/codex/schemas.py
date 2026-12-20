"""The tool catalog for Codex. Operation names come from the Python dispatcher."""

from windvane.tools import OPERATIONS, TOOLS


def _text(description: str) -> dict:
    return {"type": "string", "description": description}


def _list(description: str) -> dict:
    return {"type": "array", "items": {"type": "string"}, "description": description}


_LIMIT = {"type": "integer", "description": "Maximum number of results."}
_FILE = _text("File to look up, relative to the project or absolute.")
_DESCRIPTIONS = {
    "checkpoint": "Save, restore or list checkpoints. A bare call saves the recorder's draft. Supply fields to amend it.",
    "compact_now": ("Save the drafted checkpoint at a step boundary. Codex compacts automatically at its limit "
                    "as work continues. The user can type /compact to compact immediately."),
    "memory": "Manage project discoveries, rules, detectors and tracked mistakes. Forget clears the project memory.",
    "log": "Record a mistake and how to avoid it, or a decision and its reasons.",
    "mine": "Search project sessions or rebuild the index. Use run_status for this thread's context, tokens and last reminders, run_report for details.",
    "deps": "Map a symbol or file to its dependencies, or check the impact of changing a file.",
}
_FIELDS = {
    "checkpoint": {
        "task_description": _text("The task in one sentence."),
        "current_step": _text("The step in progress."),
        "completed_steps": _list("Steps already done."),
        "pending_steps": _list("Remaining steps, next first."),
        "files_involved": _list("Files being worked on."),
        "handoff_summary": _text("The note the next session should read first."),
        "handoff_warnings": _list("What the next session must avoid."),
        "handoff_context_needed": _list("What to read before continuing."),
        "index": {
            "type": "integer",
            "description": "On restore, omit the index or use 0 to prefer the current session. "
                           "Use 1 or higher to select that numbered entry from checkpoint(list).",
        },
        "task_id": _text("Restore the specific task ID returned by a save."),
    },
    "compact_now": {},
    "memory": {
        "content": _text("Discovery, rule or replacement text."),
        "reason": _text("Why a rule is needed. Used by add_rule and promote."),
        "query": _text("Terms to search for in live or archived memory."),
        "memory_id": _text("Entry ID shown in brackets. Use for changes, restoration or acknowledgement."),
        "limit": _LIMIT,
        "detector": {
            "type": "object",
            "description": "Match a rule by tools, command regex, path globs, input regex or note. Use {} to clear.",
        },
    },
    "log": {
        "description": _text("What went wrong."),
        "how_to_avoid": _text("How to prevent a repeat."),
        "file_path": _text("File involved in a mistake."),
        "decision": _text("What was decided."),
        "reason": _text("Why this option was chosen."),
        "alternatives": _list("Other options considered."),
    },
    "mine": {
        "method": {"type": "string", "enum": ["keyword", "hybrid", "semantic"],
                   "description": "Search method. Semantic matching needs the optional local tier."},
        "mode": {"type": "string", "enum": ["bootstrap", "incremental"], "description": "How to reindex."},
        "query": _text("Terms for search or decisions."),
        "file_path": _FILE,
        "kind": _text("Filter hits by decision, next-step, error or narration."),
        "limit": _LIMIT,
    },
    "deps": {"symbol": _text("Symbol to locate with map."), "file_path": _FILE},
}


def _spec(name: str) -> dict:
    fields = {"project_path": _text("Project directory. Omit to use the session's project."), **_FIELDS[name]}
    schema = {"type": "object", "properties": fields, "additionalProperties": False}
    if OPERATIONS[name]:
        fields["operation"] = {"type": "string", "enum": list(OPERATIONS[name])}
        if name == "checkpoint":
            fields["operation"]["default"] = "save"
        else:
            schema["required"] = ["operation"]
    return {"name": name, "description": _DESCRIPTIONS[name], "inputSchema": schema}


CATALOG = {name: _spec(name) for name in TOOLS}


def validate(name: str, args: dict) -> None:
    """Check the advertised types before dispatch, including fields that select a write."""
    schema = CATALOG[name]["inputSchema"]
    for required in schema.get("required", ()):
        if required not in args:
            raise ValueError(f"Missing {required}.")
    for key, value in args.items():
        field = schema["properties"].get(key)
        if not field:
            raise ValueError("Unknown tool argument. Check the tool's input schema.")
        expected = {"string": str, "integer": int, "array": list, "object": dict}[field["type"]]
        if type(value) is not expected or (expected is list and not all(isinstance(s, str) for s in value)):
            raise ValueError(f"Invalid type for {key}.")
        if "enum" in field and value not in field["enum"]:
            raise ValueError(f"Invalid {key}. Choose from " + ", ".join(field["enum"]) + ".")
