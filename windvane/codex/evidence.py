"""Read historical observations without turning them into run controls."""

from windvane.codex.rollout import read_rollout
from windvane.privacy import redact

_STATUSES = ("active", "paused", "blocked", "usageLimited", "budgetLimited", "complete")


def last_goal(source) -> dict | None:
    """A clear can leave no rollout event. Even 'active' is historical."""
    if not source.valid or not source.tail_intact:
        return None
    thread = source.meta["id"]
    for row in reversed(source.rows):
        event = row["payload"]
        if row["type"] != "event_msg" or event.get("type") not in ("thread_goal_updated", "thread_goal_cleared"):
            continue
        if event.get("threadId") != thread or event["type"] == "thread_goal_cleared":
            return None
        goal = event.get("goal")
        if not isinstance(goal, dict) or goal.get("threadId") != thread or goal.get("status") not in _STATUSES:
            return None
        text = goal.get("objective")
        if not isinstance(text, str) or not text.strip():
            return None
        return {"objective": " ".join(redact(text).split())[:500], "status": goal["status"]}
    return None


def observations(session: str, project: str, state: dict) -> dict:
    from windvane.codex.accounting import measure

    path = (state.get("run") or {}).get("codex_transcript_path", "")
    source = read_rollout(path, session, project)
    calls = (state.get("codex") or {}).get("tools", [])
    failed = {(call["turn"], call["id"]) for call in calls[-100:] if isinstance(call, dict)
              and call.get("outcome") == "failure"
              and all(isinstance(call.get(key), str) and call[key] for key in ("turn", "id"))
              and call["turn"] not in source.removed_turns}
    return {"last_goal": last_goal(source), "recent_tool_failures": len(failed),
            "usage": measure(source, session, project)}
