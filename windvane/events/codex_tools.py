"""Run Codex tool events through the engine's ordinary hook handlers."""

import hashlib
import json
import time

from windvane import atomic, events
from windvane.events import common as c


def permission_wait(project_dir: str) -> None:
    """Notify an explicitly unattended run of a wait. Leave the permission decision to the user."""
    from windvane import alerts, config

    data = c.read_payload()
    if not data or not data.get("turn_id") or not config.knob("autonomy", project_dir):
        return
    with atomic.locked(c.get_state_file(), wait=0):
        state = c.load_state()
        facts = state.setdefault("codex", {})
        seen = facts.setdefault("permission_notices", [])
        key = [data["turn_id"], data.get("tool_use_id") or ""]
        if key in seen:
            return
        seen.append(key)
        del seen[:-32]
        alerts.enqueue(f"Codex run {c._session_id[:8]} is waiting for approval.", project_dir,
                       kind="needs_input", state=state)
        c.save_state(state)


def _run(event: str, payload: dict) -> str:
    """Translate the engine's event-specific output back into one Codex reply."""
    sid, stdin = c._session_id, c._stdin_cache
    try:
        output = events.dispatch(event, json.dumps(payload))
    finally:
        c._session_id, c._stdin_cache = sid, stdin
    if not output:
        return ""
    return json.loads(output).get("hookSpecificOutput", {}).get("additionalContext", "")


def _targets(data: dict):
    # A patch is one host call. Give each path its own compliance key so
    # a match on the first file cannot hide a denial on the next.
    call = data["tool_use_id"]
    if data.get("targets"):
        for path, kind in data["targets"].items():
            suffix = hashlib.sha256(path.encode()).hexdigest()[:16]
            yield call + ":" + suffix, kind, {"file_path": path}
    else:
        yield call, data["tool_name"], data["tool_input"]


def _rules(project: str, data: dict, *, before: bool) -> tuple[list, list]:
    from windvane import compliance

    if not compliance.enabled(project):
        return [], []
    rules = compliance.rules_with_detectors(c.load_project_memory(project))
    if not any(r.get("detector") for r in rules):
        return [], []
    mode = data["permission_mode"]
    state = c.load_state()
    turn = int((state.get("pressure") or {}).get("stops_total", 0)) + 1
    matched, denied = [], []
    for key, name, args in _targets(data):
        hits = compliance.match_call(rules, name, args)
        if name != "apply_patch" and data["tool_name"] == "apply_patch":
            ids = {h["rule_id"] for h in hits}
            hits.extend(h for h in compliance.match_call(rules, "apply_patch", args) if h["rule_id"] not in ids)
        new = compliance.record(state, rules, hits, name, args, tool_use_id=key, turn=turn,
                                permission_mode=mode, agent_id=data.get("agent_id", ""))
        if before:
            # A lost daemon reply can be retried. Deduplicate the audit
            # entries but decide on all current matches on every delivery.
            blocked = compliance.should_deny(hits, mode, state)
            denied_ids = {h["rule_id"] for h in blocked}
            for entry in new:
                if entry["rule_id"] in denied_ids:
                    entry["verdict"] = "denied"
            denied.extend(blocked)
            matched.extend(hits)
    c.save_state(state)
    return matched, denied


def post_model(project_dir: str) -> None:
    """Keep the latest root attempt until a context-bearing event can use it."""
    data = c.read_payload()
    if not data or "sample" not in data:
        return
    with atomic.locked(c.get_state_file()):
        state = c.load_state()
        sample = data["sample"]
        previous = state.get("pressure", {}).get("codex_sample")
        if (sample and previous and sample["request_id"] == previous["request_id"]
                and sample["turn_id"] == previous["turn_id"] and sample["attempt"] <= previous["attempt"]):
            return
        c.note_rollout_path(state, data)
        if sample:
            # Record receipt after note_rollout_path fences off the old model.
            sample["at"] = time.time()
        state["pressure"]["codex_sample"] = sample
        c.save_state(state)


def pre_tool(project_dir: str) -> None:
    from windvane import compliance, shown
    from windvane.events import pre_tool as checks

    data = c.read_payload()
    if not data:
        return
    with atomic.locked(c.get_state_file(), must_land=True):
        if checks._denied_by_the_halt(data):
            return
        if "codex_model" in data:
            # A checkpoint tool can answer before PostToolUse sees the new model.
            from windvane.codex.usage import observe_model

            state = c.load_state()
            if observe_model(state, data["codex_model"]):
                c.save_state(state)
        project = c.session_project(project_dir)
        matched, denied = _rules(project, data, before=True)
        if matched:
            visible = denied[:1] or matched[:3]
            shown.log("detector", [{"id": h["rule_id"], "category": "rule"} for h in visible],
                      project=project, session=c._session_id)
        if denied:
            rule = denied[0]
            c.emit_deny(f"windvane: refused by rule [{rule['rule_id']}] {rule['rule'][:200]} -- {rule['what']}. "
                        "This unattended call needs approval. Stop and ask before continuing.")
            return
        lines = []
        if matched:
            # A steer can contain quoted text or a teammate's request.
            # File provenance can help a decision. A prompt cannot grant it.
            state = c.load_state()
            created = state.get("created_paths")
            if not compliance.needs_no_note(matched, data["tool_name"], data["tool_input"], created):
                note = checks._rule_context({"created_paths": created}, data["tool_input"])
                lines.append(compliance.rule_note(state, matched, data["permission_mode"], note))
                c.save_state(state)
        if data.get("targets") and not c.check_session_active(project_dir):
            c.mark_session_started(project_dir)
        _file_guidance(project_dir, data, lines)
    c.emit_context("PreToolUse", "\n".join(lines))


def _file_guidance(project: str, data: dict, lines: list) -> None:
    from windvane import precheck
    from windvane.events import pre_tool as checks
    from windvane.paths import resolve_project_for_file

    read = data.get("read_path")
    if read:
        reminder = checks.reminder_for_read(resolve_project_for_file(read, project), read)
        if reminder:
            lines.append(reminder)
    owners = {path: resolve_project_for_file(path, project) for path in data.get("targets", {})}
    if owners and not data.get("agent_id") and len(set(owners.values())) == 1:
        state = c.load_state()
        owner = next(iter(owners.values()))
        if state.get("patterns_deferred") and not c._is_hub(owner):
            from windvane.codex.history import orientation

            lines.extend(orientation(owner, c._session_id))
            state["patterns_deferred"] = False
            c.save_state(state)
    for path, owner in owners.items():
        parts = [checks.reminder_for_edit(owner, path)]
        imports = data.get("imports", {}).get(path)
        if imports:
            parts.append(precheck.precheck_edit(path, imports, owner))
        parts.append(precheck.blast_radius(path, owner))
        if any(parts):
            lines.append("\n".join([path, *filter(None, parts)]))


def post_tool(project_dir: str) -> None:
    data = c.read_payload()
    if not data or "outcome" not in data:
        return
    if not data.get("agent_id"):
        reconcile(project_dir, data)
    text = _account(project_dir, data)
    if text:
        c.emit_context("PostToolUse", text)


def reconcile(project_dir: str, data: dict, *, finish: bool = False) -> None:
    """A later hook can see completions that were missing at PostToolUse."""
    try:
        from windvane.codex.late import completed

        for result in completed(project_dir, c._session_id, c.load_state(), data, finish=finish):
            _account(project_dir, result, recovered=True)
    except Exception:
        pass  # Never lose the current event to a damaged rollout.


def _account(project_dir: str, data: dict, *, recovered: bool = False) -> str:
    # A local fallback can overlap another hook process. Serialize the
    # duplicate check and the effects, including the engine's state writes.
    with atomic.locked(c.get_state_file()):
        previous = c.load_state().get("codex", {})
        history = previous.get("tools", [])
        call, turn = data["tool_use_id"], data["turn_id"]
        closed = any(seen == turn for seen, _ in previous.get("stop_seen", []))
        outcome = data["outcome"]
        prior = next((r for r in history if r["id"] == call and r["turn"] == turn), None)
        if prior:
            if prior["outcome"] != "unknown" or outcome == "unknown" or prior["tool"] != data["tool_name"]:
                return ""
            history.remove(prior)
        if not prior:
            _rules(c.session_project(project_dir), data, before=False)
        payload = dict(data)
        if closed:
            payload["codex_closed_turn"] = True
        # The adapter already selected the child's own state. Claude's
        # subagent guard is for a child sharing its parent's state.
        payload.pop("agent_id", None)
        text = ""
        if data["tool_name"] == "apply_patch":
            payload["tool_name"] = "Edit"
        if outcome == "failure":
            text = _run("tool_failure_json", payload)
        elif outcome == "success" and data["tool_name"] == "Bash":
            text = _run("bash_json", payload)
        elif outcome == "success" and data.get("targets"):
            payload["paths"] = list(data["targets"])
            text = _run("post_edit_json", payload)
        from windvane.codex.draft_inputs import effects, plan_completions

        now = time.time()
        receipt = effects(data["tool_name"], outcome, data["tool_input"],
                          data.get("tool_response", ""), data.get("targets", {}))
        history.append({"id": call, "turn": turn, "tool": data["tool_name"], "outcome": outcome,
                        "at": now, **receipt})
        state = c.load_state()
        c.note_rollout_path(state, data)
        facts = state.setdefault("codex", {})
        facts["tools"] = history[-100:]
        if "plan" in data:
            # A first snapshot can contain old work. Only an observed open
            # step changing to completed closes a task in this session.
            if not data.get("agent_id"):
                opened = {step["step"] for step in facts.get("plan", []) if step["status"] != "completed"}
                for step in data["plan"]:
                    if step["status"] == "completed" and step["step"] and step["step"] in opened:
                        from windvane import pressure

                        ps = pressure.pressure_state(state)
                        since = ps.get("last_stop_at") or state.get("last_session_start") or 0
                        pressure.stage_milestone(state, step["step"], "task", since=since)
                        ps["stops_since_checkpoint"] = 0
                        break
            facts["plan_closed_at"] = plan_completions(data["plan"], facts.get("plan_closed_at", {}), now)
            facts.update(plan=data["plan"], plan_at=now, plan_id=call)
        if not closed and outcome == "success" and data["tool_name"] not in ("Bash", "apply_patch"):
            from windvane import stall

            # Shell and edit handlers already account for their own effects.
            name = data["tool_name"]
            activity = {"collaborationspawn_agent": "Agent", "collaborationwait_agent": "TaskOutput"}
            stall.note_tool(state, activity.get(name, name), data["tool_input"])
        if recovered:
            if text:
                from windvane.privacy import redact

                notes = facts.setdefault("late_notes", [])
                notes.append(redact(text)[:800])
                del notes[:-3]
            text = ""
        elif not data.get("agent_id"):
            warning = c.codex_pressure(state, project_dir)
            if warning:
                text = f"{text}\n{warning}" if text else warning
        c.save_state(state)
    return text
