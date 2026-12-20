"""Read the last Codex response and its window from a bounded rollout tail."""

from dataclasses import dataclass, replace
from datetime import datetime
import re
import time

from windvane.codex.limits import effective_limit
from windvane.codex.rollout import read_rollout

_MAX_AGE = 300  # Don't advise on an idle session until it has another measurement.
_BUDGET_KINDS = {300: "five_hour", 10_080: "seven_day"}


@dataclass(frozen=True)
class Usage:
    used: int
    window: int
    ts: float
    cwd: str = ""


def pressure_band(used: int, window: int, project: str = "", *, limit: int | None = None) -> str:
    """Use the same marks for the notes and the optional terminal meter."""
    from windvane import config, pressure

    if limit is None:
        limit = effective_limit(window, project)
    marks = pressure.thresholds(window, limit, project, codex=True)
    if used >= marks["checkpoint_at"]:
        return "checkpoint"
    if used >= marks["headsup_at"]:
        return "headsup"
    # Codex reports tokens without a reliable price for the turn.
    # Share the plugin's early mark. The window and status line are host-specific.
    raw = config.knob("early_compaction", project)
    if isinstance(raw, str) and (match := re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*%", raw.strip())):
        percent = float(match[1])
        if 0 < percent < 100 and used * 100 >= limit * percent:
            return "early"
    return "clear"


def sample_payload(data: dict) -> dict:
    """Only retain counters and correlation fields. An empty sample invalidates the last one."""
    counts = data.get("token_usage")
    attempt = data.get("attempt_number")
    ids = ("turn_id", "request_id", "response_id")
    if (data.get("status") != "completed" or not isinstance(counts, dict)
            or type(attempt) is not int or attempt < 1
            or not all(isinstance(data.get(k), str) and 0 < len(data[k]) <= 256 for k in ids)):
        return {}
    usage = {k: counts.get(k) for k in ("input_tokens", "output_tokens", "total_tokens")}
    if not all(type(n) is int and n >= 0 for n in usage.values()):
        return {}
    return {**{k: data[k] for k in ids}, "attempt": attempt, "usage": usage}


def observe_model(state: dict, model: str, *, reset: bool = False) -> bool:
    """Fence off a lagging rollout even on a quick switch back to a previous
    model. A hook reset must work independently of the report's cycle debounce."""
    ps = state.setdefault("pressure", {})
    if not reset and ps.get("codex_model", "") == model:
        return False
    if reset or "codex_model" in ps:
        ps.pop("codex_sample", None)
        ps.update(codex_usage_since=time.time(), early_done=False, headsup_done=False, checkpoint_done=False)
    ps["codex_model"] = model
    return True


def _timestamp(row: dict) -> float:
    try:
        stamp = datetime.fromisoformat(str(row.get("timestamp")).replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo else 0
    except (ValueError, OSError, OverflowError):
        return 0


def _measurement(usage: dict, window, ts: float) -> Usage | None:
    used = usage.get("total_tokens")
    incoming, outgoing = usage.get("input_tokens"), usage.get("output_tokens")
    if not all(type(n) is int and n >= 0 for n in (window, used, incoming, outgoing)):
        return None
    # Cached and reasoning tokens are already included. The synthetic count
    # after compaction can have a positive total with zero input and output.
    if incoming and incoming + outgoing == used <= window:
        return Usage(used, window, ts)
    return None


def _estimate(usage, info, ts: float, expected_window) -> Usage | None:
    if not isinstance(usage, dict) or not isinstance(info, dict) or usage != info.get("last_token_usage"):
        return None
    window = info.get("model_context_window")
    if expected_window is not None and window != expected_window:
        return None
    return _measurement(usage, window, ts)


def read_usage(path: str, session_id: str, project: str, model: str, *, since: float = 0,
               sample: dict | None = None) -> Usage | None:
    return read_status(path, session_id, project, model, since=since, sample=sample)[0]


def read_status(path: str, session_id: str, project: str, model: str, *, since: float = 0,
                sample: dict | None = None) -> tuple[Usage | None, dict | None]:
    """Read context and budget from one project-bound, bounded tail."""
    if not path:
        return None, None
    rollout = read_rollout(path, session_id, project, limit=256 << 10)
    if not rollout.valid or not rollout.tail_intact:
        return None, None
    rows = rollout.rows[rollout.after_rewind:]
    now = time.time()
    reading = _context(rows, rollout.meta["id"], model, since, sample, now)
    usage = replace(reading, cwd=rollout.meta["cwd"]) if reading else None
    return usage, _budget(rows, rollout.meta["id"], since, now)


def _budget(rows: list[dict], thread: str, since: float, now: float) -> dict | None:
    """Only the latest token event speaks for the account. Drop all non-window fields."""
    for row in reversed(rows):
        payload = row["payload"]
        if row["type"] != "event_msg" or payload.get("type") != "token_count":
            continue
        ts = _timestamp(row)
        limits = payload.get("rate_limits")
        if (not isinstance(limits, dict) or payload.get("thread_id", thread) != thread
                or not since < ts <= now or now - ts > _MAX_AGE):
            return None
        windows = {}
        for slot in ("primary", "secondary"):
            window = limits.get(slot)
            if not isinstance(window, dict):
                continue
            minutes = window.get("window_minutes")
            pct = window.get("used_percent")
            reset = window.get("resets_at")
            if (type(minutes) is not int or not 0 < minutes < 2**63
                    or type(pct) not in (int, float) or not 0 <= pct <= 100
                    or type(reset) is not int or not now < reset < 2**63):
                continue
            # The weekly limit can occupy the primary slot by itself.
            kind = _BUDGET_KINDS.get(minutes, f"{minutes}_minute")
            reading = {"pct": pct, "resets_at": reset}
            if kind in windows and windows[kind] != reading:
                return None  # The two slots disagree on the same window.
            windows[kind] = reading
        return {"rate_limits": windows} if windows else None
    return None


def _context(rows: list[dict], thread: str, model: str, since: float,
             sample: dict | None, now: float) -> Usage | None:
    """Pair a fresh per-response record with its own window. Never fall back
    to an earlier response across a reset, retry or incomplete measurement."""
    if not model or not model.strip():
        return None
    if sample is not None and not (sample and since < sample["at"] <= now and now - sample["at"] <= _MAX_AGE):
        return None
    ts = 0
    # The bounded tail can begin mid-turn. Where available, the opening
    # records must agree with the hook and the paired response.
    turn = window = window_turn = None
    model_matches = True
    pending = result = None
    for row in rows:
        payload = row["payload"]
        kind = payload.get("type") if row["type"] == "event_msg" else row["type"]
        item = payload.get("item")
        compact = isinstance(item, dict) and item.get("type") == "ContextCompaction"
        if compact or kind in ("compacted", "stream_error", "turn_aborted", "error"):
            pending = result = window_turn = None
        elif kind in ("task_started", "turn_started"):
            pending = None
            turn = window_turn = payload.get("turn_id")
            window = payload.get("model_context_window")
            if result and window != result.window:
                result = None
        elif kind in ("turn_context", "thread_settings_applied"):
            settings = payload if kind == "turn_context" else payload.get("thread_settings")
            if kind == "turn_context":
                turn = payload.get("turn_id")
                pending = None
                if window_turn and turn != window_turn:
                    result = window_turn = None
            model_matches = isinstance(settings, dict) and settings.get("model") == model
            if not model_matches:
                pending = result = window_turn = None
            elif sample and kind == "turn_context" and turn == window_turn == sample["turn_id"]:
                # PostModelRequest can precede both usage rows. Only the same
                # root turn's model and opening window make that count usable.
                result = _measurement(sample["usage"], window, sample["at"])
        elif kind == "token_usage_record":
            pending = result = None
            ts = _timestamp(row)
            if sample:
                usage = payload.get("usage")
                if (payload.get("response_id") != sample["response_id"]
                        or payload.get("turn_id") != sample["turn_id"]
                        or not isinstance(usage, dict)
                        or any(usage.get(k) != v for k, v in sample["usage"].items())):
                    continue
            if (model_matches and payload.get("model") == model and payload.get("thread_id") == thread
                    and (turn is None or payload.get("turn_id") == turn)
                    and since < ts <= now and now - ts <= _MAX_AGE):
                pending = payload.get("usage")
                if sample and window_turn == sample["turn_id"]:
                    # The echo can land in a later write. The opening window
                    # and matching response already identify this reading.
                    result = _measurement(pending, window, sample["at"])
        elif kind == "token_count":
            if payload.get("info") is None and isinstance(payload.get("rate_limits"), dict):
                continue  # A budget-only update has no context measurement.
            result = _estimate(pending, payload.get("info"), ts, window)
            pending = None
    return result
