"""Read the last Codex response and its window from a bounded rollout tail."""

from dataclasses import dataclass
from datetime import datetime
import time

from windvane.codex.rollout import read_rollout

_MAX_AGE = 300  # Don't advise on an idle session until it has another measurement.


@dataclass(frozen=True)
class Usage:
    used: int
    window: int
    ts: float


def observe_model(state: dict, model: str, *, reset: bool = False) -> bool:
    """Fence off a lagging rollout even on a quick switch back to a previous
    model. A hook reset must work independently of the report's cycle debounce."""
    ps = state.setdefault("pressure", {})
    if not reset and ps.get("codex_model", "") == model:
        return False
    if reset or "codex_model" in ps:
        ps.update(codex_usage_since=time.time(), headsup_done=False, checkpoint_done=False)
    ps["codex_model"] = model
    return True


def _timestamp(row: dict) -> float:
    try:
        stamp = datetime.fromisoformat(str(row.get("timestamp")).replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo else 0
    except (ValueError, OSError, OverflowError):
        return 0


def _estimate(usage, info, ts: float, expected_window) -> Usage | None:
    if not isinstance(usage, dict) or not isinstance(info, dict) or usage != info.get("last_token_usage"):
        return None
    window = info.get("model_context_window")
    if expected_window is not None and window != expected_window:
        return None
    used = usage.get("total_tokens")
    incoming, outgoing = usage.get("input_tokens"), usage.get("output_tokens")
    if not all(type(n) is int and n >= 0 for n in (window, used, incoming, outgoing)):
        return None
    # Cached and reasoning tokens are already included. The synthetic count
    # after compaction can have a positive total with zero input and output.
    if incoming and incoming + outgoing == used <= window:
        return Usage(used, window, ts)
    return None


def read_usage(path: str, session_id: str, project: str, model: str, *, since: float = 0) -> Usage | None:
    """Pair a fresh per-response record with its own window. Never fall back
    to an earlier response across a reset, retry or incomplete measurement."""
    if not path or not model or not model.strip():
        return None
    rollout = read_rollout(path, session_id, project, limit=256 << 10)
    if not rollout.valid or not rollout.tail_intact or rollout.rewound:
        return None
    now = time.time()
    ts = 0
    # The bounded tail can begin mid-turn. Where available, the opening
    # records must agree with the hook and the paired response.
    turn = window = None
    model_matches = True
    pending = result = None
    for row in rollout.rows:
        payload = row["payload"]
        kind = payload.get("type") if row["type"] == "event_msg" else row["type"]
        item = payload.get("item")
        compact = isinstance(item, dict) and item.get("type") == "ContextCompaction"
        if compact or kind in ("compacted", "stream_error", "turn_aborted", "error"):
            pending = result = None
        elif kind in ("task_started", "turn_started"):
            pending = None
            turn = payload.get("turn_id")
            window = payload.get("model_context_window")
            if result and window != result.window:
                result = None
        elif kind in ("turn_context", "thread_settings_applied"):
            settings = payload if kind == "turn_context" else payload.get("thread_settings")
            if kind == "turn_context":
                turn = payload.get("turn_id")
                pending = None
            model_matches = isinstance(settings, dict) and settings.get("model") == model
            if not model_matches:
                pending = result = None
        elif kind == "token_usage_record":
            pending = result = None
            ts = _timestamp(row)
            if (model_matches and payload.get("model") == model and payload.get("thread_id") == rollout.meta["id"]
                    and (turn is None or payload.get("turn_id") == turn)
                    and since < ts <= now and now - ts <= _MAX_AGE):
                pending = payload.get("usage")
        elif kind == "token_count":
            result = _estimate(pending, payload.get("info"), ts, window)
            pending = None
    return result
