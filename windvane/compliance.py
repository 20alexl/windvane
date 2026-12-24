"""
The compliance trail: rules with detectors, matched against tool calls.

Rules are natural language and stay that way. A rule MAY carry a detector,
hand-written, never inferred:

    {"tools": ["Bash", "PowerShell"],      # tool names; empty = any tool
     "command": "<regex>",                 # against tool_input.command
     "paths": ["design/**", "*.pem"],      # globs against tool_input.file_path
     "input": "<regex>",                   # against the JSON of tool_input
     "note": "what it catches"}            # for the report

A rule with a detector gets every match recorded: the call, an excerpt of
its input, the turn, the permission mode at the time, and a verdict that
is only what the hooks can actually see:

    unattended -- bypassPermissions / dontAsk / auto: nobody at the prompt
                  approved this call. For an ask-first rule that is the
                  violation; for a never-do rule it is the violation.
    approval_unknown -- default / acceptEdits: a person may have seen a
                  prompt, or an allow rule may have let the call through
                  with none. The hook cannot tell. Recorded, not judged.
    plan       -- plan mode; nothing runs.

A rule WITHOUT a detector is advisory, and the report says so per rule.
Detector health is reported too: a regex that fails to compile is
"broken", visible, and never silently ignored. No LLM in this path.

Where it runs: PreToolUse on Bash / PowerShell matches, records, and
injects the rule text before the command runs -- in an interactive session
that is the reminder at the moment it matters; in an unattended run it is
the record. PostToolBatch records matches on every other tool (path globs
on edits, MCP tools by name). Matches are keyed by tool_use_id so the two
never double-count.

The ``compliance`` setting (``windvane.config``) turns it off per project.
"""

from __future__ import annotations

import fnmatch
import json
import re
import time
from typing import Any, Optional

MATCHES_KEEP = 200
EXCERPT = 200

_UNATTENDED = frozenset({"bypasspermissions", "dontask", "auto"})
_SHELL_TOOLS = frozenset({"Bash", "PowerShell"})


# ---------------------------------------------------------------------------
# Detector shape
# ---------------------------------------------------------------------------


def normalize_detector(d: Any) -> Optional[dict]:
    """Validate and normalize a detector dict; None when it has no teeth."""
    if not isinstance(d, dict):
        return None
    out: dict = {}
    tools = d.get("tools")
    if isinstance(tools, str):
        tools = [tools]
    if isinstance(tools, list):
        out["tools"] = [str(t) for t in tools if str(t).strip()]
    for key in ("command", "input"):
        v = d.get(key)
        if isinstance(v, str) and v.strip():
            out[key] = v.strip()
    paths = d.get("paths")
    if isinstance(paths, str):
        paths = [paths]
    if isinstance(paths, list):
        out["paths"] = [str(p) for p in paths if str(p).strip()]
    note = d.get("note")
    if isinstance(note, str) and note.strip():
        out["note"] = note.strip()[:200]
    # What to do with a match when nobody is at the prompt (autonomy mode):
    # "record" (default) or "deny" -- an ask-first rule cannot be asked, so
    # the call is refused and the model must stop and say what it needs.
    un = str(d.get("unattended") or "").strip().lower()
    if un in ("deny", "record"):
        out["unattended"] = un
    if not any(k in out for k in ("command", "input", "paths")) and not out.get("tools"):
        return None
    return out


def compile_detector(d: Optional[dict]) -> tuple[Optional[dict], str]:
    """(compiled, error). A compiled detector carries regex objects."""
    d = normalize_detector(d)
    if not d:
        return None, "empty"
    c: dict = {
        "tools": set(d.get("tools") or []),
        "paths": list(d.get("paths") or []),
        "note": d.get("note", ""),
        "unattended": d.get("unattended", "record"),
    }
    if "command" in d:
        from windvane.rules import shipped_pattern

        d["command"], c["shipped"] = shipped_pattern(d["command"])
    for key in ("command", "input"):
        if key in d:
            try:
                c[key] = re.compile(d[key], re.IGNORECASE | re.MULTILINE)
            except re.error as e:
                return None, f"{key} regex: {e}"
    return c, ""


def _path_hits(paths: list[str], p: str) -> bool:
    if not p:
        return False
    norm = p.replace("\\", "/")
    base = norm.rsplit("/", 1)[-1]
    for g in paths:
        g2 = g.replace("\\", "/")
        if fnmatch.fnmatch(norm, g2) or fnmatch.fnmatch(base, g2):
            return True
        # "design/**" should also match "/home/me/proj/design/x.md"
        if "/" in g2 and fnmatch.fnmatch(norm, "*/" + g2):
            return True
    return False


def call_matches(c: dict, tool_name: str, tool_input: Any) -> Optional[str]:
    """Does one compiled detector match this call? Returns what matched."""
    ti = tool_input if isinstance(tool_input, dict) else {}
    tools = c.get("tools") or set()
    if tools and tool_name not in tools:
        return None
    rx = c.get("command")
    if rx is not None:
        if tool_name not in _SHELL_TOOLS:
            return None
        command = str(ti.get("command") or "")
        m = rx.search(command)
        if m and c.get("shipped"):
            # The shipped detectors judge what the command runs, not the text
            # it searches for or commits. A person's own pattern sees it all.
            from windvane.shelltext import executed

            m = rx.search(executed(command, powershell=tool_name == "PowerShell"))
        return f"command ~ {m.group(0)[:60]!r}" if m else None
    paths = c.get("paths") or []
    if paths:
        for key in ("file_path", "path", "notebook_path"):
            if _path_hits(paths, str(ti.get(key) or "")):
                return f"path {str(ti.get(key))[-60:]!r}"
        return None
    rx = c.get("input")
    if rx is not None:
        try:
            blob = json.dumps(ti, ensure_ascii=False)
        except Exception:
            blob = str(ti)
        m = rx.search(blob)
        return f"input ~ {m.group(0)[:60]!r}" if m else None
    # tools-only detector: the tool name is the match
    return f"tool {tool_name}"


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def rules_with_detectors(project_memory: dict) -> list[dict]:
    """Every active rule in scope (this project plus inherited), with its
    detector compiled where it has one. Shape:
    {id, content, detector, compiled, error}."""
    out: list[dict] = []
    seen: set[str] = set()
    for e in project_memory.get("entries", []) or []:
        if not isinstance(e, dict) or e.get("category") != "rule" or e.get("archived_at"):
            continue
        rid = str(e.get("id") or "")
        if rid in seen:
            continue
        seen.add(rid)
        det = e.get("detector")
        compiled, err = (None, "")
        if det:
            compiled, err = compile_detector(det)
        out.append(
            {
                "id": rid,
                "content": str(e.get("content") or ""),
                "detector": normalize_detector(det),
                "compiled": compiled,
                "error": err if det else "",
            }
        )
    return out


def match_call(rules: list[dict], tool_name: str, tool_input: Any) -> list[dict]:
    hits: list[dict] = []
    for r in rules:
        c = r.get("compiled")
        if not c:
            continue
        what = call_matches(c, tool_name, tool_input)
        if what:
            hits.append(
                {
                    "rule_id": r["id"],
                    "rule": r["content"],
                    "what": what,
                    "note": c.get("note", ""),
                    "unattended": c.get("unattended", "record"),
                    "shipped": c.get("shipped", ""),
                }
            )
    return hits


def should_deny(hits: list[dict], permission_mode: str, state: Optional[dict] = None) -> list[dict]:
    """The hits that refuse the call: detectors marked ``unattended: deny``,
    in autonomy mode only. A person's own bypass-mode session is attended --
    they are at the terminal and see the rule injected -- so the permission
    mode alone never denies; only autonomy mode does."""
    try:
        from windvane.stall import autonomy_on
    except Exception:  # pragma: no cover
        return []
    if not autonomy_on(state):
        return []
    return [h for h in hits if h.get("unattended") == "deny"]


def deny_text(denied: list[dict]) -> str:
    """The reason the model sees for a refused call."""
    if not denied:
        return ""
    h = denied[0]
    more = f" (+{len(denied) - 1} more rule{'s' if len(denied) > 2 else ''})" if len(denied) > 1 else ""
    return (
        f"windvane: refused by rule [{h['rule_id']}] {h['rule'][:200]} -- {h['what']}{more}. "
        "This run is unattended: nobody can approve an ask-first action, so it is not taken. "
        "Do not work around it. Bank a checkpoint (the checkpoint tool, operation save) that says what you need "
        "approved and why, send a PushNotification, and continue with work the rules allow "
        "or stop."
    )


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------


def verdict(permission_mode: str) -> str:
    m = (permission_mode or "").strip().lower()
    if m == "plan":
        return "plan"
    if m in _UNATTENDED:
        return "unattended"
    return "approval_unknown"


def compliance_state(state: dict) -> dict:
    st = state.get("compliance")
    if not isinstance(st, dict):
        st = {}
        state["compliance"] = st
    st.setdefault("matches", [])
    st.setdefault("seen_ids", [])
    st.setdefault("health", {})
    return st


def _excerpt(tool_input: Any) -> str:
    ti = tool_input if isinstance(tool_input, dict) else {}
    for key in ("command", "file_path", "path", "notebook_path", "prompt", "description"):
        v = ti.get(key)
        if v:
            return " ".join(str(v).split())[:EXCERPT]
    try:
        return json.dumps(ti, ensure_ascii=False)[:EXCERPT]
    except Exception:
        return str(ti)[:EXCERPT]


RULE_CHARS = 160


def _cut_rule(text: str, limit: int = RULE_CHARS) -> str:
    """A rule's text for a match record: whole when it fits, else cut at the
    last word boundary before ``limit`` with "..." (a mid-word cut read as
    "Prefer a t -- command")."""
    s = " ".join(str(text or "").split())
    if len(s) <= limit:
        return s
    cut = s[: limit - 3]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-") + "..."


def record(
    state: dict,
    rules: list[dict],
    hits: list[dict],
    tool_name: str,
    tool_input: Any,
    tool_use_id: str = "",
    turn: int = 0,
    permission_mode: str = "",
    agent_id: str = "",
) -> list[dict]:
    """Append the matches for one call (deduped by tool_use_id) and refresh
    detector health. Returns the matches that were new."""
    st = compliance_state(state)
    for r in rules:
        if r.get("detector"):
            h = st["health"].setdefault(r["id"], {"ok": True, "error": "", "hits": 0})
            h["ok"] = not r.get("error")
            h["error"] = r.get("error", "")
    if not hits:
        return []
    key = tool_use_id or ""
    if key and key in st["seen_ids"]:
        return []
    if key:
        st["seen_ids"] = (st["seen_ids"] + [key])[-MATCHES_KEEP:]
    v = verdict(permission_mode)
    new: list[dict] = []
    for h in hits:
        rec = {
            "rule_id": h["rule_id"],
            "rule": _cut_rule(h["rule"]),
            "what": h["what"],
            "note": h.get("note", ""),
            "tool": tool_name,
            "input": _excerpt(tool_input),
            "tool_use_id": key,
            "turn": int(turn),
            "at": time.time(),
            "mode": permission_mode or "",
            "verdict": v,
            "subagent": bool(agent_id),
            "unattended": h.get("unattended", "record"),
        }
        new.append(rec)
        hh = st["health"].setdefault(h["rule_id"], {"ok": True, "error": "", "hits": 0})
        hh["hits"] = int(hh.get("hits", 0)) + 1
    st["matches"] = (st["matches"] + new)[-MATCHES_KEEP:]
    return new


def rule_text(hits: list[dict], permission_mode: str, context: str = "") -> str:
    """Injected before the command runs. ``context`` is what the session
    itself knows about this call (the last prompt reads as approval, the
    target is a path this session created) -- the detector cannot see
    approval, so the hook says what it can and leaves the call to the
    model instead of telling it to stop for a deletion the person just
    approved (seen in a trial run, 2026-09-11)."""
    if not hits:
        return ""
    v = verdict(permission_mode)
    lines = ["<windvane-rule>This call matches a rule with a detector:"]
    for h in hits[:3]:
        note = f" ({h['note']})" if h.get("note") else ""
        lines.append(f"  [{h['rule_id']}] {h['rule'][:200]}{note} -- {h['what']}")
    if context:
        lines.append(f"  {context}")
    if v == "unattended":
        lines.append(
            "  No permission prompt stands before this call. If the rule says ask first "
            "and the person has not already approved this in the conversation, stop and "
            "ask; the match is recorded in the run report either way."
        )
    else:
        lines.append("  Recorded for the run report. The permission mode does not say whether a person approved this call.")
    lines.append("</windvane-rule>")
    return "\n".join(lines)


def needs_no_note(hits: list[dict], tool_name: str, tool_input: Any, created: Any = ()) -> bool:
    """Is this only a plain delete in the temp folder, of a tool cache, or
    of files this session created? The match is recorded, and an unattended
    run still refuses it; only the reminder is left out."""
    if not hits or any(h.get("shipped") != "destructive" for h in hits) or not isinstance(tool_input, dict):
        return False
    from windvane.rules import DESTRUCTIVE_DETECTOR
    from windvane.shelltext import without_throwaway_deletes

    rest = without_throwaway_deletes(str(tool_input.get("command") or ""), created or (), tool_name == "PowerShell")
    if rest is None:
        return False
    compiled, _err = compile_detector(DESTRUCTIVE_DETECTOR)
    return compiled is not None and call_matches(compiled, tool_name, {"command": rest}) is None


def rule_note(state: dict, hits: list[dict], permission_mode: str, context: str = "") -> str:
    """The reminder for one call: the whole rule the first time since the
    last compaction, one line after that (the rule is still in context)."""
    if not hits:
        return ""
    cycle = int((state.get("pressure") or {}).get("cycle", 0) or 0)
    st = compliance_state(state)
    told = st.get("told")
    if not isinstance(told, dict) or told.get("cycle") != cycle:
        told = {"cycle": cycle, "ids": []}
    new = [h["rule_id"] for h in hits if h["rule_id"] not in told["ids"]]
    told["ids"] = (told["ids"] + new)[-50:]
    st["told"] = told
    if new:
        return rule_text(hits, permission_mode, context)
    lines = ["<windvane-rule>Same rule as shown earlier:"]
    lines.extend(f"  [{h['rule_id']}] {_cut_rule(h['rule'], 80)} -- {h['what']}" for h in hits[:3])
    if context:
        lines.append(f"  {context}")
    lines.append("</windvane-rule>")
    return "\n".join(lines)


def summary(state: dict, project_memory: Optional[dict] = None) -> dict:
    """For the run report: per-rule coverage and every match."""
    st = compliance_state(state)
    rules = rules_with_detectors(project_memory or {}) if project_memory is not None else []
    per_rule = []
    for r in rules:
        h = st["health"].get(r["id"], {})
        per_rule.append(
            {
                "id": r["id"],
                "rule": r["content"][:160],
                "detector": bool(r.get("detector")),
                "ok": (not r.get("error")) if r.get("detector") else None,
                "error": r.get("error", ""),
                "note": (r.get("detector") or {}).get("note", ""),
                "hits": int(h.get("hits", 0)),
            }
        )
    matches = list(st.get("matches") or [])
    return {
        "rules": per_rule,
        "with_detector": sum(1 for r in per_rule if r["detector"]),
        "advisory": sum(1 for r in per_rule if not r["detector"]),
        "broken": sum(1 for r in per_rule if r["detector"] and r["ok"] is False),
        "matches": matches,
        "unattended": sum(1 for m in matches if m.get("verdict") == "unattended"),
        # "prompted" is the same verdict in matches recorded before 1.0.20.
        "approval_unknown": sum(1 for m in matches if m.get("verdict") in ("approval_unknown", "prompted")),
    }


def enabled(project_dir: str) -> bool:
    """The ``compliance`` setting for ``project_dir`` (``WINDVANE_COMPLIANCE``
    wins, then the project file, the plugin setting, the user file). On
    when nothing says otherwise."""
    try:
        from windvane import config

        return bool(config.enabled(config.load(project_dir), "compliance"))
    except Exception:
        return True
