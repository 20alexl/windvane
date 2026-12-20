"""Observed Codex response tokens, independent of context fill and pricing."""

from datetime import datetime
import hashlib

from windvane.codex.usage import _timestamp


def sample(payload: dict, thread: str):
    """An echo lacks response identity. Cached and reasoning tokens are subsets."""
    turn, key = payload.get("turn_id"), payload.get("response_id")
    if (not thread or payload.get("thread_id") != thread or payload.get("root_turn_id", turn) != turn
            or not all(isinstance(v, str) and v.strip() and len(v) <= 256 for v in (turn, key))):
        return None
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None
    counts = tuple(usage.get(k) for k in ("input_tokens", "output_tokens", "total_tokens"))
    if not all(type(n) is int and 0 <= n < 2**63 for n in counts) or not counts[0] or sum(counts[:2]) != counts[2]:
        return None
    return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest(), (turn, *counts)


def unique(samples):
    """Drop an entire response when its receipts disagree."""
    found = {}
    for key, counts in samples:
        found[key] = counts if found.get(key, counts) == counts else None
    return found


def indexed(rows):
    samples = unique(r["codex_sample"] for r in rows if r.get("codex_sample"))
    if not samples:
        return None
    valid = [counts for counts in samples.values() if counts]
    return {"input": sum(r[1] for r in valid), "output": sum(r[2] for r in valid),
            "responses": len(valid)}


def _project(project, session, total):
    """The active thread plus current rows from this exact project index."""
    from windvane.mining import sources
    from windvane.mining.session_index import SessionIndex
    from windvane.paths import _project_hash_dir

    count = int(total > 0)
    try:
        folder = _project_hash_dir(project)
        if folder and (folder / "session_index.json").is_file():
            index = SessionIndex(folder / "session_index.json")
            peers = sorted(index.sessions.items(), key=lambda pair: pair[1].get("last_timestamp", ""), reverse=True)
            # Limit header reads at session end, even for a large workspace.
            for sid, meta in peers[:100]:
                usage = meta.get("codex_usage")
                if (sid == session or meta.get("session_id") != sid or meta.get("source") != "codex"
                        or not isinstance(usage, dict) or not usage.get("responses")):
                    continue
                if all(type(usage.get(k)) is int and usage[k] >= 0 for k in ("input", "output")) and sources.belongs(meta, project):
                    total += usage["input"] + usage["output"]
                    count += 1
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        pass
    return total, count


def measure(source, session: str, project: str) -> dict:
    """Report just the retained tail. Never add a cumulative usage snapshot."""
    thread = source.meta.get("id")
    responses, turns, boundaries = [], {}, []
    partial = source.incomplete or not source.tail_intact
    previous = None
    after = None
    for row in source.rows:
        p = row["payload"]
        kind = p.get("type") if row["type"] == "event_msg" else row["type"]
        if kind in ("task_started", "turn_started"):
            turn = p.get("turn_id")
            if isinstance(turn, str) and turn:
                turns.setdefault(turn, None)
            after = None
        elif kind == "token_usage_record":
            rec = sample(p, thread)
            if rec:
                responses.append(rec)
                turns.setdefault(rec[1][0], None)
                previous = rec[0]
            else:
                previous = None
                partial = True
            after = None
        elif kind == "compacted":
            stamp = _timestamp(row)
            after = {"ts": stamp, "at": datetime.fromtimestamp(stamp).isoformat(timespec="seconds") if stamp else "",
                     "pre_tokens": None, "post_tokens": None}
            boundaries.append((after, previous))
            previous = None
        elif kind == "token_count" and after is not None:
            info = p.get("info")
            last = info.get("last_token_usage") if isinstance(info, dict) else None
            if isinstance(last, dict):
                size = last.get("total_tokens")
                if (last.get("input_tokens") == last.get("output_tokens") == 0
                        and type(size) is int and 0 < size < 2**63):
                    after["post_tokens"] = size
                after = None

    records = unique(responses)
    for boundary, key in boundaries:
        if records.get(key):
            boundary["pre_tokens"] = records[key][3]
    for counts in records.values():
        if not counts:
            partial = True
            continue
        turn, incoming, outgoing, total = counts
        if not turns[turn]:
            turns[turn] = dict(input=0, output=0, total=0, responses=0)
        row = turns[turn]
        row["input"] += incoming
        row["output"] += outgoing
        row["total"] += total
        row["responses"] += 1
    measured = [dict(number=i, **v) for i, v in enumerate(turns.values(), 1) if v]
    totals = {k: sum(r[k] for r in measured) for k in ("input", "output", "total", "responses")}
    partial = partial or len(measured) != len(turns)
    project_total, sessions = _project(project, session, totals["total"])
    return dict(**totals, turns=measured, observed_turns=len(turns), project_total=project_total,
                project_sessions=sessions, coverage=("partial" if partial else "observed") if measured else "unknown",
                compactions=[b for b, _ in boundaries])


def lines(usage: dict, *, details: bool = False) -> list[str]:
    if not usage:
        return []
    turns = usage["turns"]
    text = (f"{usage['total']:,} ({usage['input']:,} input, {usage['output']:,} output)"
            if turns else "unknown")
    project = f"{usage['project_total']:,}" if usage["project_sessions"] else "unknown"
    result = [f"Observed Codex tokens — {text}. Coverage {usage['coverage']}, "
              f"{len(turns)}/{usage['observed_turns']} recorded turns.",
              f"Project sample — {project} tokens across {usage['project_sessions']} current or indexed Codex sessions.",
              "Counts exclude unobserved responses. Billing and cost are unknown."]
    if details and turns:
        result.extend(["", "| Turn | Responses | Input | Output | Total |", "|---|---|---|---|---|"])
        for t in turns:
            result.append(f"| {t['number']} | {t['responses']} | {t['input']} | {t['output']} | {t['total']} |")
    return result
