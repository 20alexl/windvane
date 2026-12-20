"""Thread-bound status shared by the terminal provider and the mine tool."""

import json
from pathlib import Path
import time

from windvane import atomic, config


def _state(session: str, project: str) -> tuple[Path, dict]:
    path = config.store_dir() / "sessions" / f"{session}.json"
    data = json.loads(path.read_bytes())
    if not data.get("active_project") or Path(data["active_project"]).resolve() != Path(project).resolve():
        raise ValueError("Unbound session")
    return path, data


def delivered(session: str, project: str, output: str) -> None:
    """Only remember categories that survived the adapter's output limit."""
    try:
        block = json.loads(output)["hookSpecificOutput"]
        text = block.get("additionalContext", "")
        labels = []
        if block.get("permissionDecision") == "deny":
            labels.append("rule denial")
        if text:
            groups = (("rules", ("Rules (", "<windvane-rule>")),
                      ("checkpoint", ("CHECKPOINT [", "CHECKPOINT NOW", "Checkpoint fallback")),
                      ("history", ("Worked on:", "Recurring errors:", "Recurring struggles:")),
                      ("read", ("<windvane-read-context>",)), ("edit", ("<windvane-edit-reminder>",)),
                      ("context", ("Estimated Codex context",)), ("budget", ("Usage budget.",)),
                      ("stall", ("<windvane-stall>", "<windvane-halt>")),
                      ("error", ("<windvane-error>",)))
            labels.extend(name for name, markers in groups if any(s in text for s in markers))
        if not labels:
            return
        path = config.store_dir() / "sessions" / f"{session}.json"
        with atomic.locked(path, wait=0):
            _, state = _state(session, project)
            state.setdefault("codex", {})["delivered"] = ", ".join(labels[:4])
            atomic.write_json(path, state)
    except (OSError, TypeError, ValueError, AttributeError, KeyError):
        pass


def details(state: dict) -> str:
    parts = []
    saved = max(float((state.get("pressure") or {}).get("last_manual_checkpoint_at") or 0),
                float((state.get("draft_bank") or {}).get("at") or 0),
                float((state.get("compact_draft") or {}).get("created") or 0))
    if 0 < saved <= time.time():
        seconds = int(time.time() - saved)
        age = f"{seconds}s" if seconds < 60 else f"{seconds // 60}m" if seconds < 3600 else f"{seconds // 3600}h"
        parts.append(f"checkpoint {age} ago")
    labels = (state.get("codex") or {}).get("delivered")
    if labels:
        parts.append(f"last shown {labels}")
    return " · ".join(parts)


def meter_details(thread: dict, project: str) -> str:
    from windvane.codex.session import session_key

    try:
        if project and thread.get("id"):
            return details(_state(session_key(thread["id"]), project)[1])
    except (ValueError, TypeError, OSError, AttributeError):
        pass
    return ""


def run_status(session: str, project: str, state: dict) -> str:
    from windvane import pressure
    from windvane.codex import accounting, evidence

    active = state.get("active_project")
    if not active or Path(active).resolve() != Path(project).resolve():
        return "No active Codex session bound to this project."
    obs = evidence.observations(session, project, state)
    a = pressure.current_assessment(state, session, project)
    context = "Context unknown"
    if a.get("window"):
        context = f"Estimated context {a['used']:,} / {a['window']:,} ({a['fill_pct']})"
    rows = [context, details(state), *accounting.lines(obs["usage"])]
    if obs["last_goal"]:
        rows.append(f"Last recorded goal ({obs['last_goal']['status']}, live status unknown) — {obs['last_goal']['objective']}")
    rows.append(f"Confirmed tool failures in recent calls — {obs['recent_tool_failures']}")
    return "\n".join(filter(None, rows))
