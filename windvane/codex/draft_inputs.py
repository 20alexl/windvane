"""Translate Codex evidence into the inputs consumed by the shared draft."""

from windvane import draft
from windvane.codex.records import conversation
from windvane.codex.rollout import read_rollout
from windvane.codex.rollout_tools import tool_records
from windvane.events import common
from windvane.privacy import clean


def effects(name: str, outcome: str, args: dict, output: str, paths) -> dict:
    """Keep enough for a late rollout without storing commands, outputs or patch bodies."""
    if outcome == "unknown":
        return {}
    if name == "apply_patch" and outcome == "success":
        return {"files": clean(list(paths)[-draft.MAX_FILES:])}
    if name != "Bash":
        return {}
    command = args.get("command", "")
    result = {}
    if (common._is_test_invocation(command)
            or (common._command_can_run_tests(command) and common._output_has_test_markers(output))):
        result["passed"] = outcome == "success"
    if outcome == "success":
        subjects = draft.commit_subjects(command, read_files=False)
        if subjects:
            result["commits"] = [draft._cut(s, draft.SUMMARY_CHARS) for s in subjects[-draft.MAX_COMPLETED:]]
    return result


def _activity(rows: list, cwd: str, times: list, facts: dict) -> list:
    """A confirmed inner call replaces its hook receipt, never a second result."""
    by_id = {r["id"]: r for r in facts.get("tools", []) if isinstance(r, dict) and r.get("id")}
    if "plan" in facts:
        key = facts.get("plan_id", "")
        by_id[key] = {"plan": facts["plan"], "at": facts.get("plan_at", 0),
                      "closed": facts.get("plan_closed_at", {})}
    for call in tool_records(rows, cwd):
        outcome = call["outcome"]
        if outcome == "unknown":
            continue
        item = effects(call["name"], outcome, call["args"], call["output"], call["paths"])
        item["at"] = times[call["pos"]]
        if call["name"] == "update_plan" and outcome == "success":
            item["plan"] = call["args"]["plan"]
        by_id[call["id"]] = item
    return sorted(by_id.values(), key=lambda item: item.get("at", 0))


def plan_completions(steps: list, previous: dict, at: float) -> dict:
    """Track when each still-completed step first closed, including hook-only turns."""
    return {row["step"]: previous.get(row["step"], at)
            for row in steps if row["status"] == "completed"}


def _apply_plans(result: dict, plans: list, since: float) -> list:
    """A snapshot replaces the previous one. Repeating a closed step is not a new completion."""
    if not plans:
        return []
    closed = {}
    for entry in plans:
        closed = plan_completions(entry["plan"], {**entry.get("closed", {}), **closed}, entry["at"])
    current = plans[-1]["plan"]
    result["has_plan"] = True
    result["plan_at"] = plans[-1]["at"]
    result["open_tasks"] = [row["step"] for row in current if row["status"] != "completed"]
    result["current_task"] = next((row["step"] for row in current if row["status"] == "in_progress"), "")
    done = [(at, text) for text, at in closed.items() if at >= since]
    result["done_tasks"] = [text for _, text in done]
    return done


def read_transcript(path: str, sid: str, project: str, state: dict, since: float) -> dict:
    """Keep successful operations, the user's first prompt and the last final reply."""
    source = read_rollout(path, sid, project)
    rows = source.rows if source.valid else []
    times = [draft._epoch(row.get("timestamp")) for row in rows]
    result = draft.empty_transcript()
    result["incomplete"] = source.incomplete
    result["earliest"] = next((t for t in times if t), 0.0)
    facts = {} if source.rewound else state.get("codex") or {}
    last_turn, last_at = "", 0.0
    for event in conversation(rows):
        if event["kind"] == "user" and not result["first_prompt"]:
            result["first_prompt"] = event["text"]
        elif event["kind"] == "assistant":
            result["last_text"] = event["text"]
            last_turn, last_at = event["turn"], times[event["pos"]]
        elif event["kind"] == "compact":
            result["compacted"] = True
    if facts.get("first_prompt") and (not result["first_prompt"] or source.incomplete):
        result["first_prompt"] = facts["first_prompt"]
    if facts.get("last_reply") and (not result["last_text"] or (
            facts.get("stop_turn") != last_turn and facts.get("last_reply_at", 0) >= last_at)):
        result["last_text"] = facts["last_reply"]

    files = {}
    tests = []
    plans = []
    commits = []
    for entry in _activity(rows, source.meta.get("cwd", project), times, facts):
        at = entry.get("at", 0)
        if "plan" in entry:
            plans.append(entry)
        if "passed" in entry:
            tests.append(entry["passed"])
        if at >= since:
            commits.extend((at, f"commit: {s}") for s in entry.get("commits", []))
        for path in entry.get("files", []):
            files.pop(path, None)
            files[path] = True
    done = _apply_plans(result, plans, since)
    result["commits"] = [text for _, text in commits]
    result["completed"] = [text for _, text in sorted(done + commits, key=lambda pair: pair[0])]
    if not source.rewound and not files:
        files = state.get("files_edited_this_session") or state.get("last_session_files") or []
    result["files"] = list(files)[-draft.MAX_FILES:]
    if tests:
        runs = 0 if source.rewound else int(state.get("test_runs_this_session") or 0)
        result["tests"] = max(runs, len(tests)), tests[-1]
    elif source.rewound:
        result["tests"] = 0, None
    return clean(result)
