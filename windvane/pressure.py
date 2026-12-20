"""Context pressure: distance to the compaction point, and the nudges keyed on it.

Codex uses a recent rollout estimate against the reported model window.
The statusline and auto-compaction settings below apply only to Claude Code.

Claude Code hooks receive no context-usage figures. The statusline does: on every update
it gets ``context_window.total_input_tokens`` and ``context_window_size``
(verified against the statusline docs, Claude Code 2.1.267). So the statusline
script mirrors those numbers to a per-session file -- the same pattern as the
``WINDVANE_LAST_FILE_PATH`` mirror -- and the hooks read the mirror and
compute how far the session is from the point where auto-compaction fires.

Everything is a DISTANCE to the compaction point, never a raw percent. The
statusline's ``used_percentage`` is against the full window (200K or 1M), but
compaction does not fire at 100%: with nothing configured a 200K model compacts
at the 200K boundary and a native-1M model at about 967K (model-config docs).
``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` (env, wins over everything), the
``--autocompact`` launch flag and the ``autoCompactWindow`` setting move that
point. The flag is not in a hook's environment, but a background job
(``claude --bg``) saves its launch flags in ``~/.claude/jobs/<id>/state.json``
(``respawnFlags``, the flags the harness relaunches with on a resume), so for
a job the flag is read from there. An interactive session's flag stays
invisible; the assessment falls back to the model default and names its
source so the reader knows.

Two nudges, once each per compaction cycle:

  heads-up     ~10% of the window before the point: finish the step, start
               nothing long.
  checkpoint   a fixed margin above the auto-compaction trigger: write a
               deliberate ``checkpoint_save`` NOW. PreCompact's automatic
               entry stays as the floor for the case where the model doesn't.

Plus a cadence nudge every ``CADENCE_STOPS`` turns without a deliberate
checkpoint, so a long run banks checkpoints on a schedule and the
pre-compaction one is never the only one.

No statusline, or a statusline that never calls ``record_statusline()``, means
no signal. That is announced at session start (no statusLine configured) or
after a few silent minutes (configured but not recording) -- never silently
absent -- and the cadence nudge still runs.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Optional

from windvane import config

MIRROR_SUFFIX = ".ctx.json"
# The engine's marks for the session, written beside the mirror each time
# the fill is assessed: the mod reads them, so its segment and band stand
# where the engine's notes say (the percent knobs move the marks; the mod
# knows only the computed defaults).
MARKS_SUFFIX = ".marks.json"

# "compact before the window fills, at about 967K tokens by default"
# (model-config docs, native-1M models). Approximate by the docs' own wording.
DEFAULT_COMPACT_1M = 967_000
SMALL_WINDOW = 200_000

HEADSUP_FRACTION = 0.10  # of the window, before the point
# Auto-compaction does not fire AT the configured number: Claude Code keeps
# room for the model's output first. Measured 2026-09-10 on a 1M-window
# session with `autoCompactWindow` 750K: the auto compaction's own record
# (`compactMetadata.preTokens`) read 717,578 -- ~32K under the setting, the
# size of the maximum output. A "3% out" band (30K on 1M, 10K on 200K) sat
# inside that reserve and never fired; so the last band is an absolute
# distance above the measured trigger, not a fraction of the window.
OUTPUT_RESERVE = 32_000
CHECKPOINT_MARGIN = 20_000  # above the trigger: room for one checkpoint call
CHECKPOINT_MARGIN_SMALL = 10_000  # windows <= 200K
# Fallback only. The real trigger is the model's own "step done" (see
# milestones.py); this fires when a run goes this long with NEITHER a
# deliberate checkpoint NOR a completion claim -- which is closer to a stall
# signal than a save schedule.
CADENCE_STOPS = 60

# Subscription usage windows. A run that hits the 5-hour or weekly limit ends
# on an API error (StopFailure: rate_limit), which no Stop hook sees and which
# Claude Code does not retry -- the goal loop cannot save it. Said once per
# window, with the reset time, at these fractions of the window. Any other
# window kind the statusline reports (a per-model weekly cap, say) uses
# BUDGET_PCT.
BUDGET_FIVE_HOUR_PCT = 90
BUDGET_SEVEN_DAY_PCT = 95
BUDGET_PCT = 90

# A statusLine is configured but no mirror has appeared this long after the
# session started: the script is not calling record_statusline(). Say so once.
NOT_RECORDING_AFTER_SECS = 300

_ENV_MIN_WINDOW = 100_000  # the documented lower bound for the env var

# A sessions/<sid>.mod marker younger than this means the windvane mod is
# writing the mirror itself (every 10 s); statusline writers stay out.
MOD_MARKER_FRESH_SECS = 120


def _storage_dir() -> Path:
    """The store (``WINDVANE_DIR``, else ``~/.windvane``)."""
    return Path(config.store_dir()).expanduser()


# ---------------------------------------------------------------------------
# Mirror: statusline -> per-session file -> hooks
# ---------------------------------------------------------------------------


def mirror_path(session_id: str) -> Path:
    """Per-session mirror file, next to the per-session hook state."""
    return _storage_dir() / "sessions" / f"{session_id}{MIRROR_SUFFIX}"


def record_statusline(data: dict) -> Optional[Path]:
    """Mirror the statusline payload's context numbers to the session file.

    Called from a statusline script with the JSON Claude Code fed it. Returns
    the mirror path, or None when the payload names no session (nothing to key
    on) or the write failed. Never raises: a statusline must keep rendering.
    """
    try:
        sid = str(data.get("session_id") or "").strip()
    except Exception:
        return None
    if not sid:
        return None
    # The windvane mod writes this record from the session's own figures and
    # refreshes sessions/<sid>.mod with every write; while that marker is
    # under two minutes old the statusline stays out of the file.
    try:
        if time.time() - mod_marker_path(sid).stat().st_mtime < MOD_MARKER_FRESH_SECS:
            return mirror_path(sid)
    except Exception:
        pass
    ctx = data.get("context_window") or {}
    model = data.get("model") or {}
    rec = {
        "session_id": sid,
        "ts": time.time(),
        "total_input_tokens": ctx.get("total_input_tokens"),
        "context_window_size": ctx.get("context_window_size"),
        "used_percentage": ctx.get("used_percentage"),
        "model_id": model.get("id", "") or "",
        "model_name": model.get("display_name", "") or "",
        "total_cost_usd": (data.get("cost") or {}).get("total_cost_usd"),
    }
    # Subscription usage windows (Claude.ai plans; absent on API keys):
    # rate_limits.<kind> {used_percentage, resets_at}. Every kind is kept
    # under ``rate_limits`` (kind -> {pct, resets_at}); the 5-hour and 7-day
    # windows also keep their flat keys, which the mod's mirror writes too.
    rl = data.get("rate_limits") or {}
    kinds: dict = {}
    if isinstance(rl, dict):
        for kind, w in rl.items():
            if not isinstance(w, dict) or w.get("used_percentage") is None:
                continue
            kinds[str(kind)] = {"pct": w.get("used_percentage"), "resets_at": w.get("resets_at")}
            if kind in ("five_hour", "seven_day"):
                rec[f"{kind}_pct"] = w.get("used_percentage")
                rec[f"{kind}_resets_at"] = w.get("resets_at")
    if kinds:
        rec["rate_limits"] = kinds
    path = mirror_path(sid)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(rec), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        return None
    return path


def marks_path(session_id: str) -> Path:
    """Per-session marks file, beside the mirror: where the engine's marks
    sit, for the mod's segment and band."""
    return _storage_dir() / "sessions" / f"{session_id}{MARKS_SUFFIX}"


def write_marks(session_id: str, a: dict) -> Optional[Path]:
    """Write the assessment's marks for the mod: the window and point they
    were computed against, and the three marks as token counts and as
    percents of the point. The mod computes the same defaults itself; this
    file carries the knobs (headsup_percent, last_call_percent,
    output_reserve) it cannot read, and the mod takes it only while its own
    point matches. Written only when the figures changed; never raises."""
    if not session_id or a.get("band") == "nodata":
        return None
    rec = {
        "session_id": session_id,
        "window": a.get("window"),
        "point": a.get("point"),
        "headsup_at": a.get("headsup_at"),
        "checkpoint_at": a.get("checkpoint_at"),
        "trigger_at": a.get("trigger_at"),
        "headsup_pct": a.get("headsup_pct"),
        "checkpoint_pct": a.get("checkpoint_pct"),
        "trigger_pct": a.get("trigger_pct"),
    }
    path = marks_path(session_id)
    try:
        if path.is_file():
            old = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(old, dict) and {k: old.get(k) for k in rec} == rec:
                return path
        path.parent.mkdir(parents=True, exist_ok=True)
        rec["ts"] = time.time()
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(rec), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        return None
    return path


# The mod rewrites its marker (sessions/<id>.mod) every ten seconds while it
# is loaded. A marker this long without a rewrite means Claude Code unloaded
# the mod: it blames a plugin when its shared hooks worker stalls, and the
# plugin's tools go with it until /reload-plugins, while the command hooks
# (and so these notes) keep running. A session ran on to 85% of its
# compaction point with no compact_now and nobody told (2026-10-12). The
# marker, not the mirror: a statusline takes the mirror over once the mod
# goes quiet.
MOD_STALE_SECS = 300


def mod_gone_note(state: dict, session_id: str, now: Optional[float] = None) -> str:
    """The note for a session whose mod went quiet, once per drop (keyed by
    the marker's last write, so a reload and a later drop warn again); ""
    otherwise, and "" for a session that never had the mod (headless).
    Marks the state; the caller saves it."""
    try:
        if not session_id:
            return ""
        p = mod_marker_path(session_id)
        if not p.is_file():
            return ""
        ts = round(p.stat().st_mtime, 3)
        age = (time.time() if now is None else now) - ts
        if ts <= 0 or age < MOD_STALE_SECS or state.get("mod_gone_warned") == ts:
            return ""
        state["mod_gone_warned"] = ts
        mins = max(1, round(age / 60))
        return (
            f"windvane's mod has been silent for {mins} minutes: Claude Code unloaded it, so the "
            "checkpoint, compact_now, memory, log, mine and deps tools are gone and nothing compacts "
            "before Claude Code's own trigger. These notes and the recorder still run. Tell the person "
            "in your reply to run /reload-plugins, which brings the tools back (the windvane-keeper "
            "plugin does that by itself), then carry on."
        )
    except Exception:
        return ""


def read_mirror(session_id: str) -> Optional[dict]:
    if not session_id:
        return None
    try:
        p = mirror_path(session_id)
        if not p.is_file():
            return None
        rec = json.loads(p.read_text(encoding="utf-8"))
        return rec if isinstance(rec, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Where compaction fires
# ---------------------------------------------------------------------------


def parse_window_value(value) -> Optional[int]:
    """Parse an ``autoCompactWindow`` value in the forms the docs list for the
    command and the setting: a plain token count (``200000``), a ``k``/``M``
    suffix (``500k``, ``1M``), or a bare 100..1000 meaning thousands."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        n = int(value)
    else:
        s = str(value).strip().lower().replace(",", "").replace("_", "")
        if not s:
            return None
        mult = 1
        if s.endswith("k"):
            mult, s = 1_000, s[:-1]
        elif s.endswith("m"):
            mult, s = 1_000_000, s[:-1]
        try:
            n = int(float(s) * mult)
        except ValueError:
            return None
    if 100 <= n <= 1000:
        n *= 1000
    return n if n > 0 else None


def _managed_dir() -> Path:
    """Where managed (enterprise) settings live, per the docs: macOS
    ``/Library/Application Support/ClaudeCode``, Linux and WSL
    ``/etc/claude-code``, Windows ``C:\\Program Files\\ClaudeCode``."""
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode")
    if sys.platform.startswith("win"):
        return Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "ClaudeCode"
    return Path("/etc/claude-code")


def _managed_files() -> list[Path]:
    """``managed-settings.json`` plus the ``managed-settings.d/`` drop-ins,
    which Claude Code merges in alphabetical order (later wins), so they
    are listed highest precedence first: drop-ins reversed, then the file."""
    d = _managed_dir()
    out: list[Path] = []
    try:
        dropins = sorted((d / "managed-settings.d").glob("*.json"))
    except Exception:
        dropins = []
    out += list(reversed(dropins))
    out.append(d / "managed-settings.json")
    return out


def _managed_registry() -> dict:
    """Windows only: ``HKLM`` then ``HKCU`` ``SOFTWARE\\Policies\\ClaudeCode``,
    value ``Settings`` holding the settings JSON as a string."""
    if not sys.platform.startswith("win"):
        return {}
    try:
        import winreg  # type: ignore[import-not-found]
    except Exception:
        return {}
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(root, r"SOFTWARE\Policies\ClaudeCode") as k:
                raw, _kind = winreg.QueryValueEx(k, "Settings")
            d = json.loads(os.path.expandvars(str(raw)))
            if isinstance(d, dict):
                return d
        except Exception:
            continue
    return {}


def _settings_files(project_dir: str = "") -> list[Path]:
    """Settings files that can carry ``autoCompactWindow``, highest precedence
    first: managed, project-local, project, user. The ``--settings`` command
    line file sits between managed and project-local and is not visible to
    a hook."""
    out: list[Path] = list(_managed_files())
    if project_dir:
        p = Path(project_dir)
        out += [p / ".claude" / "settings.local.json", p / ".claude" / "settings.json"]
    # CLAUDE_CONFIG_DIR is Claude Code's own relocation of ~/.claude; honoring
    # it is correct for users who set it and is the test-isolation seam.
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    out.append((Path(cfg) if cfg else Path.home() / ".claude") / "settings.json")
    return out


def _read_settings(path: Path) -> dict:
    try:
        if path.is_file():
            d = json.loads(path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
    except Exception:
        pass
    return {}


def settings_autocompact(project_dir: str = "") -> Optional[int]:
    return settings_autocompact_detail(project_dir)[0]


def settings_autocompact_detail(project_dir: str = "") -> tuple[Optional[int], str]:
    """(value, source): ``managed`` for the enterprise registry / files,
    ``settings`` for project-local, project and user files."""
    n = parse_window_value(_managed_registry().get("autoCompactWindow"))
    if n:
        return n, "managed"
    managed = set(_managed_files())
    for f in _settings_files(project_dir):
        n = parse_window_value(_read_settings(f).get("autoCompactWindow"))
        if n:
            return n, ("managed" if f in managed else "settings")
    return None, ""


def statusline_configured(project_dir: str = "") -> bool:
    """True when any settings file in scope declares a ``statusLine``."""
    return any(bool(_read_settings(f).get("statusLine")) for f in _settings_files(project_dir))


def _jobs_dir() -> Path:
    """Where ``claude --bg`` keeps its job state, next to the user settings."""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return (Path(cfg) if cfg else Path.home() / ".claude") / "jobs"


def _job_state(session_id: str) -> dict:
    """The ``state.json`` of the background job running ``session_id``, or {}.

    The job dir is named by the first eight characters of the session id, but
    the file's own ``sessionId`` / ``resumeSessionId`` is what identifies it:
    the named dir is tried first, then every other job file, and a file that
    names a different session is never used.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return {}
    root = _jobs_dir()
    candidates = [root / sid[:8] / "state.json"]
    try:
        candidates += sorted(p for p in root.glob("*/state.json") if p != candidates[0])
    except Exception:
        pass
    for p in candidates:
        try:
            if not p.is_file():
                continue
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(d, dict) and sid in (d.get("sessionId"), d.get("resumeSessionId")):
            return d
    return {}


def _flag_value(flags, name: str) -> Optional[str]:
    """The value of ``--name X`` or ``--name=X`` in an argv-style list."""
    if not isinstance(flags, list):
        return None
    for i, tok in enumerate(flags):
        if not isinstance(tok, str):
            continue
        if tok == name and i + 1 < len(flags) and isinstance(flags[i + 1], str):
            return flags[i + 1]
        if tok.startswith(name + "="):
            return tok[len(name) + 1 :]
    return None


def job_autocompact(session_id: str) -> Optional[int]:
    """The ``--autocompact`` window a background job was launched with, from
    its saved ``respawnFlags``; None for an interactive session, a job
    without the flag, or a value that does not parse."""
    return parse_window_value(_flag_value(_job_state(session_id).get("respawnFlags"), "--autocompact"))


def compaction_point(window: int, project_dir: str = "", session_id: str = "") -> tuple[int, str]:
    """(token count where auto-compaction fires, where that number came from).

    Precedence per the docs: the env var beats the command, the flag and the
    setting; the flag beats the setting; otherwise the model default. Claude
    Code caps the window at the model's context window, so we do too. The
    launch flag is read from the background job's saved ``respawnFlags`` when
    ``session_id`` names one (source ``launch flag``); an interactive session
    that set its window only that way still reads as ``model-default`` here.
    """
    d = compaction_point_detail(window, project_dir, session_id)
    return d["point"], d["source"]


def compaction_point_detail(window: int, project_dir: str = "", session_id: str = "") -> dict:
    """compaction_point() plus what was CONFIGURED and whether the window
    capped it. A fixed autoCompactWindow is a token count, not a fraction:
    750K is 75% of a 1M model and, capped, the whole window of a 200K one --
    no headroom at all. ``recommended`` is 75% of this model's window, the
    number to give ``/autocompact`` on it."""
    window = int(window)
    configured = 0
    source = "model-default"
    env = os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "").strip()
    if env:
        # A k or M suffix too, since 2.1.304: a plain int() read "200k" as
        # nothing and the marks stood elsewhere. A bare number stays a token
        # count here; the bare 100..1000 meaning thousands is the setting's.
        if env[-1:].lower() in ("k", "m"):
            n = parse_window_value(env) or 0
        else:
            try:
                n = int(env)
            except ValueError:
                n = 0
        if n >= _ENV_MIN_WINDOW:
            configured, source = n, "env"
    if not configured and session_id:
        n = job_autocompact(session_id)
        if n:
            configured, source = int(n), "launch flag"
    if not configured:
        n, label = settings_autocompact_detail(project_dir)
        if n:
            configured, source = int(n), label
    if configured:
        point = min(configured, window)
    elif window > SMALL_WINDOW:
        point = min(DEFAULT_COMPACT_1M, window)
    else:
        point = window
    return {
        "point": point,
        "source": source,
        "configured": configured,
        "capped": bool(configured and configured > window),
        "recommended": recommended_point(window),
    }


def recommended_point(window: int) -> int:
    """75% of the window, rounded down to a whole thousand."""
    return (int(window) * 3 // 4) // 1000 * 1000


def _knob_percent(key: str, project_dir: str = "", **options) -> Optional[float]:
    """A knob that is a percentage in (0, 100); unset or anything else is
    None, which means the computed default."""
    v = config.knob(key, project_dir, **options)
    if v is None:
        return None
    try:
        p = float(v)
    except (TypeError, ValueError):
        return None
    return p if 0 < p < 100 else None


def _knob_positive(key: str, default: int, project_dir: str = "", **options) -> int:
    """A knob that must be a positive integer; anything else is the default."""
    v = config.knob(key, project_dir, **options)
    if v is None:
        return default
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return n if n > 0 else default


def thresholds(window: int, point: int, project_dir: str = "", *, codex: bool = False) -> dict:
    """Where each mark sits: a token count, and the same as a percent of the
    compaction point (the figure the status segment shows).

    ``trigger_at`` is where auto-compaction actually fires: the configured
    point minus the output reserve (see OUTPUT_RESERVE). The last call
    (``checkpoint_at``, the CHECKPOINT NOW note) and the heads-up are set as
    percentages of the point, the last_call_percent and headsup_percent
    knobs. Unset, each is computed: the last call a fixed margin under the
    trigger (20K, or 10K on a 200K window), the heads-up a tenth of the
    window under the point. A mark set at or above the one over it is
    pulled under it, so the order always holds. A point small against the
    window (100K on a 1M window) leaves those margins no room, and a mark at or
    near zero would fire on every call: a computed or pulled mark stops at half
    the mark over it. A mark set low on purpose stays where it was set."""
    options = {"include_plugin": False} if codex else {}
    reserve = _knob_positive("output_reserve", OUTPUT_RESERVE, project_dir, **options)
    margin = CHECKPOINT_MARGIN_SMALL if window <= SMALL_WINDOW else CHECKPOINT_MARGIN
    trigger_at = max(int(point - reserve), int(point / 2))
    last = _knob_percent("last_call_percent", project_dir, **options)
    checkpoint_at = int(point * last / 100) if last is not None else trigger_at
    if last is None or checkpoint_at >= trigger_at:
        checkpoint_at = max(int(trigger_at - margin), int(trigger_at / 2))
    hu = _knob_percent("headsup_percent", project_dir, **options)
    headsup_at = int(point * hu / 100) if hu is not None else int(point - HEADSUP_FRACTION * window)
    pulled = headsup_at >= checkpoint_at
    if pulled:
        headsup_at = int(checkpoint_at - HEADSUP_FRACTION * window / 2)
    if hu is None or pulled:
        headsup_at = max(headsup_at, int(checkpoint_at / 2))
    return {
        "headsup_at": headsup_at,
        "checkpoint_at": checkpoint_at,
        "trigger_at": trigger_at,
        "headsup_pct": _pct(headsup_at, point),
        "checkpoint_pct": _pct(checkpoint_at, point),
        "trigger_pct": _pct(trigger_at, point),
    }


def assess(mirror: Optional[dict], project_dir: str = "") -> dict:
    """Distance to the compaction point from a mirror record.

    ``band`` is one of ``nodata`` (no mirror, or no tokens counted yet),
    ``clear``, ``early`` (the mod's early_compaction mark, below the
    heads-up), ``headsup``, ``checkpoint`` (the last call).
    """
    out: dict = {"band": "nodata", "reason": ""}
    if not mirror:
        out["reason"] = "no mirror"
        return out
    used = mirror.get("total_input_tokens") or 0
    window = mirror.get("context_window_size") or 0
    if not used or not window:
        out["reason"] = "no tokens counted yet"
        return out
    used, window = int(used), int(window)
    # The mirror names its session, which is how a background job's launch
    # flag is found; a mirror without one resolves as an interactive session.
    d = compaction_point_detail(window, project_dir, str(mirror.get("session_id") or ""))
    point, source = d["point"], d["source"]
    th = thresholds(window, point, project_dir)
    band = "clear"
    # The mod's early_compaction row marks a fill below the heads-up; the
    # mirror says so with the row's value, which the nudge names. The three
    # marks are their own bands, each said once per cycle, in order.
    early = str(mirror.get("early_band") or "").strip()
    if used >= th["checkpoint_at"]:
        band = "checkpoint"
    elif used >= th["headsup_at"]:
        band = "headsup"
    elif early:
        band = "early"
    if early:
        out["early"] = early
    out.update(
        band=band,
        used=used,
        fill_pct=_pct(used, point),
        window=window,
        point=point,
        source=source,
        configured=d["configured"],
        capped=d["capped"],
        recommended=d["recommended"],
        distance=point - used,
        ts=mirror.get("ts"),
        mirror_source=str(mirror.get("source") or "statusline"),
        model=mirror.get("model_name") or mirror.get("model_id") or "",
        **th,
    )
    return out


# ---------------------------------------------------------------------------
# Nudges (state-latched, once per band per compaction cycle)
# ---------------------------------------------------------------------------


def _k(n: int) -> str:
    return f"{n / 1000:.0f}K"


def _pct(n: int, window: int) -> str:
    return f"{100.0 * n / window:.0f}%" if window else "?"


def pressure_state(state: dict) -> dict:
    ps = state.get("pressure")
    if not isinstance(ps, dict):
        ps = {}
        state["pressure"] = ps
    ps.setdefault("cycle", 0)  # compactions seen this session
    ps.setdefault("early_done", False)
    ps.setdefault("headsup_done", False)
    ps.setdefault("checkpoint_done", False)
    ps.setdefault("compacted_at", 0.0)
    ps.setdefault("stops_since_checkpoint", 0)
    ps.setdefault("last_manual_checkpoint_at", 0.0)
    ps.setdefault("not_recording_announced", False)
    ps.setdefault("last_stop_at", 0.0)
    ps.setdefault("milestone_pending", None)
    # A save past the early mark whose reply put the compaction to the model;
    # the next turn asks once what became of it (compact_choice_text).
    ps.setdefault("compact_pending", None)
    ps.setdefault("setpoint_notice_done", False)
    ps.setdefault("budget_5h_noticed_reset", 0)  # resets_at the 5-hour notice was for
    ps.setdefault("budget_7d_noticed_reset", 0)
    # Every other rate-limit window kind: kind -> resets_at its notice was for.
    if not isinstance(ps.get("budget_noticed_reset"), dict):
        ps["budget_noticed_reset"] = {}
    return ps


def note_manual_checkpoint(state: dict) -> None:
    """A deliberate checkpoint_save happened: reset the cadence counter and
    drop any staged milestone nudge -- it was answered."""
    ps = pressure_state(state)
    ps["stops_since_checkpoint"] = 0
    ps["last_manual_checkpoint_at"] = time.time()
    ps["milestone_pending"] = None
    # Where the session's edit count stood at the save: an edit after it
    # means the record describes the state before the edit, and the turn-end
    # and before-compaction hooks bring it up to the draft (windvane.draft
    # refresh_deliberate).
    try:
        ps["edits_at_manual_checkpoint"] = int(state.get("edits_total") or 0)
    except (TypeError, ValueError):
        ps["edits_at_manual_checkpoint"] = 0


def _ring_manual_after(project_dir: str, t: float) -> bool:
    """Is there a deliberate (manual) checkpoint in the project's ring newer
    than ``t``? The ring is what any process writes; the state flag is not."""
    if not project_dir or not t:
        return False
    try:
        from windvane.events.common import get_handoff_data

        entry = get_handoff_data(project_dir) or {}
        if str(entry.get("kind", "")) != "manual":
            return False
        created = float(entry.get("created") or entry.get("timestamp") or 0.0)
        return created > t
    except Exception:
        return False


MILESTONE_NUDGE_GAP_SECS = 3600  # at most one prose-triggered nudge an hour


def _turn_corroborates_a_close(state: dict, quote: str) -> bool:
    """A sentence alone is not a close. A field trial (2026-09-11) got four
    nudges quoting status-report lines to the person ("Track B is built and
    merged", a bullet relaying another agent's work); the model tuned them
    out. A claim counts only when the turn that made it did something: a
    commit, an edit, a delegated agent (stall.py accounts these to the open
    turn, judged after this runs). A list bullet is a relay, never a close
    of the model's own."""
    q = (quote or "").lstrip()
    if q.startswith(("- ", "* ", "• ", "-**", "*  ")):
        return False
    _stall = state.get("stall")
    turn = (_stall if isinstance(_stall, dict) else {}).get("turn")
    if not isinstance(turn, dict):
        return False
    effects = turn.get("effects") or []
    return bool(effects) or bool(turn.get("delegated"))


def _turn_banked_with_remember(state: dict, claimed: bool) -> bool:
    """Did this turn call memory(remember) in place of a checkpoint? True
    when a remember landed, no checkpoint_save did, and either the final
    message closes a step or the remembered text reads as resume state
    (stall.py marks that). A remember beside a checkpoint is fine: a fact
    and the resume state are two different records. stall.py tags a record
    ``<short tool name>:<operation>``: ``memory:remember`` from
    ``mcp__windvane__memory``, ``checkpoint:save`` from
    ``mcp__windvane__checkpoint``."""
    _stall = state.get("stall")
    turn = (_stall if isinstance(_stall, dict) else {}).get("turn")
    if not isinstance(turn, dict):
        return False
    recs = turn.get("records") or []
    if "memory:remember" not in recs or "checkpoint:save" in recs:
        return False
    return bool(claimed) or bool(turn.get("remember_state"))


def stage_milestone(state: dict, quote: str, kind: str = "claim", since: float = 0.0) -> None:
    """Remember that a unit closed without a deliberate checkpoint; the next
    injection point asks for one. The newest claim wins. ``since`` is the
    start of the turn that made the claim: a checkpoint saved anywhere in
    that turn -- before the closing sentence, the usual order -- answers it."""
    ps = pressure_state(state)
    ps["milestone_pending"] = {"quote": quote[:160], "kind": kind, "at": time.time(), "since": float(since or 0.0)}


def note_stop(state: dict, last_message: str = "") -> None:
    """One assistant turn ended (the Stop hook). If the model's final message
    declares a step done and no deliberate checkpoint landed this turn, stage
    the milestone nudge. A checkpoint that DID land this turn is the ideal
    path and nothing is staged."""
    ps = pressure_state(state)
    ps["stops_since_checkpoint"] = int(ps.get("stops_since_checkpoint", 0)) + 1
    ps["stops_total"] = int(ps.get("stops_total", 0)) + 1
    prev_stop = float(ps.get("last_stop_at") or 0.0)
    ps["last_stop_at"] = time.time()
    if not last_message:
        return
    if float(ps.get("last_manual_checkpoint_at") or 0.0) > prev_stop:
        return  # banked this turn already
    try:
        from windvane.milestones import is_completion_claim

        claimed, quote = is_completion_claim(last_message)
    except Exception:
        return
    if _turn_banked_with_remember(state, claimed):
        # memory(remember) was called as if it were the checkpoint (a field
        # trial, 2026-09-12: two remembers, then a restore that served a
        # 13-hour-old entry). Structural, never rate-limited.
        stage_milestone(state, quote if claimed else "", "claim_remember", since=prev_stop)
        ps["stops_since_checkpoint"] = 0
        return
    if claimed and _turn_corroborates_a_close(state, quote):
        stage_milestone(state, quote, "claim", since=prev_stop)
        # A completion claim is a unit boundary; the fallback cadence counts
        # turns with neither a checkpoint nor a claim.
        ps["stops_since_checkpoint"] = 0


def note_compaction(state: dict) -> None:
    """PostCompact: open a new cycle. Latches clear; a mirror written before
    this moment still shows the pre-compaction count and is ignored until the
    statusline writes a fresh one. Also appends a compaction record for the
    run report (sizes come from the transcript's compact_boundary metadata;
    this record adds the moment and, via note_restored, what was restored).
    Idempotent within two minutes: PostCompact and the SessionStart(compact)
    banner both call it for the same compaction, in an order Claude Code
    does not document, and one compaction is one cycle."""
    ps = pressure_state(state)
    if time.time() - float(ps.get("compacted_at") or 0) < 120:
        return
    ps["cycle"] = int(ps.get("cycle", 0)) + 1
    ps["early_done"] = False
    ps["headsup_done"] = False
    ps["checkpoint_done"] = False
    ps["compact_pending"] = None  # the compaction answers the save's question
    ps["compacted_at"] = time.time()
    comps = ps.get("compactions")
    if not isinstance(comps, list):
        comps = []
    comps.append({"at": ps["compacted_at"], "cycle": ps["cycle"], "restored": None})
    ps["compactions"] = comps[-50:]


def note_restored(state: dict, entry: Optional[dict]) -> None:
    """PostCompact re-injected this ring entry; pin it to the latest
    compaction record so the report can say what each compaction restored."""
    ps = pressure_state(state)
    comps = ps.get("compactions")
    if not isinstance(comps, list) or not comps or not isinstance(entry, dict):
        return
    comps[-1]["restored"] = {
        "kind": entry.get("kind", "auto"),
        "task_id": entry.get("task_id", ""),
        "summary": str(entry.get("summary") or entry.get("task_description") or "")[:120],
    }


def _codex_assessment(state: dict, session_id: str, project_dir: str) -> dict:
    """Mark against the native limit and show fill against the reported window."""
    from windvane.codex.limits import effective_limit
    from windvane.codex.usage import pressure_band, read_status

    run = state.get("run") or {}
    ps = state.get("pressure") or {}
    since = max(ps.get("codex_usage_since", 0), ps.get("compacted_at", 0))
    reading, budget = read_status(run.get("codex_transcript_path", ""), session_id, project_dir,
                                  ps.get("codex_model", ""), since=since, sample=ps.get("codex_sample"))
    if not reading:
        return {"source": "codex", "band": "nodata", "budget": budget}
    used, window = reading.used, reading.window
    limit = effective_limit(window, reading.cwd or project_dir)
    band = pressure_band(used, window, project_dir, limit=limit)
    return {"source": "codex", "band": band, "used": used, "window": window,
            "fill_pct": _pct(used, window), "limit": limit, "ts": reading.ts, "budget": budget}


def _codex_text(a: dict, *, saved: bool = False) -> str:
    if a["band"] == "nodata":
        return ""
    fill = f"Estimated Codex context use is {a['fill_pct']} of the reported model window."
    if saved:
        if a["band"] != "clear":
            fill += " The checkpoint is saved. The user can run /compact at a step boundary."
        return fill
    if a["band"] == "checkpoint":
        return f"<windvane-context>CHECKPOINT NOW. {fill} Save a checkpoint before continuing.</windvane-context>"
    label = "Early mark" if a["band"] == "early" else "Heads-up"
    return f"<windvane-context>{label}. {fill} Save a checkpoint at the next step boundary.</windvane-context>"


def current_assessment(state: dict, session_id: str, project_dir: str = "") -> dict:
    """Read only the current host's pressure source."""
    from windvane.checkpoints import session_host

    if session_host(session_id) == "codex":
        return _codex_assessment(state, session_id, project_dir)
    ps = pressure_state(state)
    mirror = read_mirror(session_id)
    if mirror and ps.get("compacted_at") and (mirror.get("ts") or 0) <= ps["compacted_at"]:
        a = assess(None, project_dir)
        a["reason"] = "mirror predates the last compaction"
        return a
    a = assess(mirror, project_dir)
    # The marks the assessment stood on, for the mod's segment and band.
    write_marks(session_id, a)
    return a


def early_text(a: dict) -> str:
    """The person's early_compaction mark: the first of the three marks,
    far below the trigger. The model is told, and decides. A note that said
    NOW here was obeyed as "save now", mid-step (seen 2026-10-06)."""
    return (
        "<windvane-context>COMPACT AT A STEP END: the fill is "
        f"{a['fill_pct']} of the {_k(a['point'])} compaction point, the early_compaction "
        f"setting ({a['early']}); auto-compaction fires at {a['trigger_pct']}, so there is no "
        "hurry, and nothing compacts before it unless you call compact_now. Finish the "
        "step in hand. Each checkpoint save from here answers with the fill; at a step "
        "end, call compact_now if the phase has closed and the work ahead does not need "
        "what is in the context, otherwise carry on and compact at a later step end. "
        f"A heads-up comes at {a['headsup_pct']} and a last call at {a['checkpoint_pct']}. "
        + _DRAFTED
        + "</windvane-context>"
    )


def context_after_save(state: dict, session_id: str, project_dir: str = "") -> str:
    """The checkpoint tool's save reply: the fill as a percent of the
    compaction point and, past the early mark, the choice the save raises.
    The save is where the model decides what comes next, so the fill belongs
    in its reply rather than in a note said once per cycle: a session saved
    "phase DONE" at 46% and "new phase starting" at 59% and kept everything
    until the heads-up (2026-10-07). Empty when nothing is known (no mirror,
    or the reading still predates the last compaction)."""
    a = current_assessment(state, session_id, project_dir)
    if a.get("source") == "codex":
        return _codex_text(a, saved=True)
    if a["band"] == "nodata":
        return ""
    ps = pressure_state(state)
    head = (
        f"Context: {a['fill_pct']} of the {_k(a['point'])} compaction point "
        f"(heads-up at {a['headsup_pct']}, last call at {a['checkpoint_pct']}, "
        f"auto-compaction at {a['trigger_pct']})."
    )
    if a["band"] == "clear":
        ps["compact_pending"] = None
        return head
    # Past the early mark the save puts the compaction to the model, and the
    # next turn asks once what became of it (nudge): a question at the tail
    # of a tool result was read as status and skipped seven saves running
    # (2026-10-07), while a note at the top of a turn is read.
    ps["compact_pending"] = {"at": time.time(), "fill_pct": a["fill_pct"], "band": a["band"]}
    if a["band"] == "early":
        return (
            head + " This save closed a step: call compact_now now and end the turn, so "
            "the next step starts in a fresh context with this checkpoint restored. "
            + _CARRY_ON_ONLY
        )
    return (
        head + " Call compact_now now unless the step in hand is mid-flight; the next "
        "step starts in a fresh context with this checkpoint restored."
    )


# The one reason to keep the context past a closed step. The default is the
# compaction: "call compact_now if the next step does not need the context,
# otherwise carry on" read as carry on by default and was never taken.
_CARRY_ON_ONLY = (
    "Carry on only if the next step needs something only this context holds, "
    "such as an edit half made or a result not yet written down."
)


def compact_choice_text(fill_pct: str) -> str:
    """The follow-through on the save's question, said once per save at the
    next turn's start: the save closed a step past the early mark and no
    compact_now followed."""
    return (
        f"<windvane-context>Last turn's checkpoint save at {fill_pct} of the compaction "
        "point closed a step and no compact_now followed. Compact at this step end: call "
        "compact_now and end the turn, and the next step starts in a fresh context with "
        f"that checkpoint restored. {_CARRY_ON_ONLY}</windvane-context>"
    )


def _ring_compact_now_after(project_dir: str, t: float) -> bool:
    """Did a compact_now bank land in the project's ring after ``t``? The
    compaction it asks for answers the save's question before it runs."""
    if not project_dir or not t:
        return False
    try:
        from windvane.events.common import get_handoff_data

        entry = get_handoff_data(project_dir) or {}
        if str(entry.get("trigger", "")) != "compact_now":
            return False
        return float(entry.get("created") or entry.get("timestamp") or 0.0) > t
    except Exception:
        return False


def headsup_text(a: dict, cycle: int) -> str:
    return (
        "<windvane-context>Context pressure: the fill is "
        f"{a['fill_pct']} of the {_k(a['point'])} compaction point ({a['source']}); "
        f"auto-compaction fires at {a['trigger_pct']}. Compaction #{cycle + 1} is coming. "
        "Finish the current step and start nothing long; at its end save a checkpoint "
        "and call compact_now, so the compaction comes at a step boundary. "
        f"The last call comes at {a['checkpoint_pct']}."
        "</windvane-context>"
    )


# The recorder drafts the checkpoint; the nudges say how to accept or amend
# it and what the draft reads.
_DRAFTED = (
    "The recorder has drafted the checkpoint from your task list, your edits and "
    "commits and the end of your last reply. Calling the checkpoint tool with "
    "operation save and no other argument accepts it; a call with one field amends "
    "that field. Keep the tasks current (TaskUpdate) and end the reply with what is "
    "next."
)


def checkpoint_text(a: dict) -> str:
    """The last call: the fixed margin under the trigger, where a compaction
    the model does not start comes by itself. The instruction leads and the
    cost of skipping it is said: a note that opened with the draft paragraph
    and closed with "left alone, the auto-compaction banks the draft" was
    read through on Sonnet, which made its edits and ended the turn with no
    save at all, twice running (2026-10-08)."""
    return (
        "<windvane-context>CHECKPOINT NOW: the fill is "
        f"{a['fill_pct']} of the {_k(a['point'])} compaction point and auto-compaction "
        f"fires at {a['trigger_pct']}. This turn must end with the save and the compaction: "
        "finish the step in hand and start nothing new, then call the checkpoint tool "
        "(operation save, no other argument), call compact_now, and end the turn. A turn "
        "that ends without them leaves the compaction to Claude Code, which cuts in the "
        "middle of whatever step is then in hand and keeps only the recorder's draft, "
        "not your closing lines. "
        + _DRAFTED
        + "</windvane-context>"
    )


def cadence_text(stops: int) -> str:
    return (
        "<windvane-context>Checkpoint fallback: "
        f"{stops} turns with neither a deliberate checkpoint nor a completed step. "
        "Either a unit is closing without being declared, or the run is not "
        "progressing. " + _DRAFTED + "</windvane-context>"
    )


def setpoint_text(a: dict) -> str:
    """The configured compaction point does not fit this model. Once per
    session, with the number to use on it."""
    rec = a.get("recommended") or 0
    rec_arg = f"{rec // 1000}k"
    if a.get("capped"):
        return (
            "<windvane-context>Compaction point: autoCompactWindow "
            f"{_k(a['configured'])} ({a['source']}) is above this model's "
            f"{_k(a['window'])} window, so Claude Code caps it at the boundary: "
            "compaction fires with no headroom for a checkpoint. The setting is a "
            "token count, not a fraction; the right number here is "
            f"`/autocompact {rec_arg}` (75%). Only the person at the terminal can "
            "change it for this session.</windvane-context>"
        )
    return (
        "<windvane-context>Compaction point: no autoCompactWindow is set and this "
        f"model's window is {_k(a['window'])}, so compaction fires at the boundary "
        "with no headroom for a checkpoint. `/autocompact "
        f"{rec_arg}` (75%) gives the checkpoint call room on this model."
        "</windvane-context>"
    )


def setpoint_mismatch(a: dict) -> bool:
    if a.get("band") == "nodata" or not a.get("window"):
        return False
    if a.get("capped"):
        return True
    return a.get("source") == "model-default" and int(a["window"]) <= SMALL_WINDOW


def _fmt_reset(ts) -> str:
    """'14:05 (in 41 min)' or '' when unknown."""
    try:
        t = float(ts or 0)
    except (TypeError, ValueError):
        return ""
    if t <= 0:
        return ""
    left = t - time.time()
    when = time.strftime("%a %H:%M", time.localtime(t))
    if left <= 0:
        return f"{when} (passed)"
    if left < 3600:
        return f"{when} (in {left / 60:.0f} min)"
    if left < 48 * 3600:
        return f"{when} (in {left / 3600:.1f} h)"
    return f"{when} (in {left / 86400:.1f} d)"


_NUMBER_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "ten": "10", "twelve": "12",
    "thirty": "30",
}


def kind_words(kind: str) -> str:
    """A rate-limit window kind in words: ``five_hour`` -> ``5-hour``,
    ``seven_day_opus`` -> ``7-day opus``. A number word or digits joins the
    unit after it with a hyphen; every other part stays a word."""
    parts = [p for p in str(kind or "").strip().lower().split("_") if p]
    out: list[str] = []
    i = 0
    while i < len(parts):
        tok = parts[i]
        num = _NUMBER_WORDS.get(tok) or (tok if tok.isdigit() else "")
        if num and i + 1 < len(parts):
            out.append(f"{num}-{parts[i + 1]}")
            i += 2
            continue
        out.append(num or tok)
        i += 1
    return " ".join(out) or "usage"


def budget_text(window: str, pct, resets_at) -> str:
    reset = _fmt_reset(resets_at)
    reset_s = f", resets {reset}" if reset else ""
    if window == "five_hour":
        return (
            f"<windvane-context>Usage budget: the 5-hour window is at {float(pct):.0f}%{reset_s}. "
            "A limit hit ends the turn on an API error that no Stop hook sees and Claude Code "
            "does not retry; a goal loop dies there. Finish the current step, bank a "
            "checkpoint (the checkpoint tool, operation save), and park on a ScheduleWakeup or Monitor until the reset "
            "instead of running into it mid-step.</windvane-context>"
        )
    if window == "seven_day":
        return (
            f"<windvane-context>Usage budget: the 7-day window is at {float(pct):.0f}%{reset_s}. "
            "Nothing unattended should start before it resets; checkpoint what is open."
            "</windvane-context>"
        )
    return (
        f"<windvane-context>Usage budget: the {kind_words(window)} window is at "
        f"{float(pct):.0f}%{reset_s}. A limit hit ends the turn on an API error that no "
        "Stop hook sees and Claude Code does not retry. Finish the current step, bank a "
        "checkpoint (the checkpoint tool, operation save), and start nothing unattended before it resets."
        "</windvane-context>"
    )


_OLD_KINDS = ("five_hour", "seven_day")
_OLD_LATCHES = {"five_hour": "budget_5h_noticed_reset", "seven_day": "budget_7d_noticed_reset"}
_KIND_KNOBS = {
    "five_hour": ("budget_five_hour_pct", BUDGET_FIVE_HOUR_PCT),
    "seven_day": ("budget_seven_day_pct", BUDGET_SEVEN_DAY_PCT),
}


def budget_windows(mirror: Optional[dict]) -> list[tuple[str, object, object]]:
    """(kind, pct, resets_at) for every rate-limit window the mirror records:
    the flat five_hour_* / seven_day_* keys (older mirrors and the mod's),
    else their ``rate_limits`` entries, then every other kind in name order."""
    if not mirror:
        return []
    kinds = mirror.get("rate_limits")
    kinds = kinds if isinstance(kinds, dict) else {}
    out: list[tuple[str, object, object]] = []
    for kind in _OLD_KINDS:
        if mirror.get(f"{kind}_pct") is not None:
            out.append((kind, mirror.get(f"{kind}_pct"), mirror.get(f"{kind}_resets_at")))
            continue
        w = kinds.get(kind)
        if isinstance(w, dict) and w.get("pct") is not None:
            out.append((kind, w.get("pct"), w.get("resets_at")))
    for kind in sorted(k for k in kinds if k not in _OLD_KINDS):
        w = kinds.get(kind)
        if isinstance(w, dict) and w.get("pct") is not None:
            out.append((str(kind), w.get("pct"), w.get("resets_at")))
    return out


def _latch_get(ps: dict, kind: str) -> int:
    try:
        if kind in _OLD_LATCHES:
            return int(ps.get(_OLD_LATCHES[kind]) or 0)
        return int((ps.get("budget_noticed_reset") or {}).get(kind) or 0)
    except (TypeError, ValueError):
        return 0


def _latch_set(ps: dict, kind: str, value: int) -> None:
    if kind in _OLD_LATCHES:
        ps[_OLD_LATCHES[kind]] = value
    else:
        ps["budget_noticed_reset"][kind] = value


def budget_nudges(state: dict, mirror: Optional[dict], project_dir: str = "", *, codex: bool = False) -> list[str]:
    """Once per window (keyed by resets_at), per window kind: the 5-hour
    window at ``budget_five_hour_pct``, the weekly at ``budget_seven_day_pct``,
    any other kind at ``budget_pct``. Absent fields (API-key sessions) mean
    nothing fires."""
    if not mirror:
        return []
    ps = pressure_state(state)
    out: list[str] = []
    for kind, pct, resets in budget_windows(mirror):
        try:
            pct_f = float(pct)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        try:
            resets_i = int(float(resets or 0))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            resets_i = 0
        key, default = _KIND_KNOBS.get(kind, ("budget_pct", BUDGET_PCT))
        threshold = _knob_positive(key, default, project_dir, include_plugin=not codex)
        if pct_f < threshold:
            continue
        # Same window already announced (same reset stamp) -> quiet.
        seen = _latch_get(ps, kind)
        if resets_i and seen == resets_i:
            continue
        if not resets_i and seen == -1:
            continue
        _latch_set(ps, kind, resets_i or -1)
        if codex:
            reset = _fmt_reset(resets_i)
            when = f", resets {reset}" if reset else ""
            out.append(f"<windvane-context>Usage budget. The {kind_words(kind)} window is at {pct_f:.0f}%{when}. "
                       "Finish the current step and save a checkpoint before the limit.</windvane-context>")
        else:
            out.append(budget_text(kind, pct_f, resets_i))
    return out


def not_recording_text() -> str:
    return (
        "<windvane-context>Context pressure: a statusLine is configured but no "
        "context reading has arrived from it. windvane cannot see how close "
        "compaction is; pre-compaction checkpoint nudges are off and only the "
        "turn cadence runs. Add record_statusline() to the statusline script "
        "or point statusLine at `python -m windvane.pressure "
        "statusline` (README: Context pressure).</windvane-context>"
    )


def _codex_nudges(ps: dict, a: dict, project_dir: str) -> tuple[str, bool]:
    band = a["band"]
    if band in ("early", "headsup", "checkpoint") and not ps[band + "_done"]:
        ps["early_done"] = True
        if band != "early":
            ps["headsup_done"] = True
        if band == "checkpoint":
            ps["checkpoint_done"] = True
        # A deliberate save can precede the first hook to see this sample.
        return (_codex_text(a) if a["ts"] > ps["last_manual_checkpoint_at"] else ""), True
    return _step_reminders(ps, project_dir, [], False, codex=True)


def nudge(state: dict, session_id: str, project_dir: str = "") -> tuple[str, bool]:
    """Return (text, state_changed). Text is "" when nothing is due.

    Called wherever a hook can inject context (UserPromptSubmit, PreToolUse,
    PostToolUse). Each band fires once per compaction cycle; the cadence nudge
    fires every CADENCE_STOPS turns until a deliberate checkpoint resets it.
    The caller saves state when the flag is set.
    """
    ps = pressure_state(state)
    a = current_assessment(state, session_id, project_dir)
    if a.get("source") == "codex":
        note, changed = _codex_nudges(ps, a, project_dir)
        budget = budget_nudges(state, a.get("budget"), project_dir, codex=True)
        return "\n".join(filter(None, [note, *budget])), changed or bool(budget)
    changed = False
    texts: list[str] = []

    # Right after a compaction nothing is due: the checkpoint the banner
    # restored is current until a turn ends, and the fill Claude Code reports
    # is the pre-compaction size until the next request records the
    # rewritten conversation's (a mirror written in between carries it with
    # a fresh timestamp). The bands wait for the first Stop of the new cycle
    # (a CHECKPOINT NOW landed on the continue prompt, 2026-10-05).
    settled = not ps.get("compacted_at") or float(ps.get("last_stop_at") or 0.0) > float(ps["compacted_at"])

    # Three marks, each said once per cycle, in order; a mark passed without
    # a word (the fill jumped) is latched with the one that is said. The
    # compaction itself is the model's call (compact_now) at every one of
    # them; the auto-compaction at the trigger is the floor.
    if a["band"] == "checkpoint" and not ps["checkpoint_done"] and settled:
        ps["checkpoint_done"] = True
        ps["headsup_done"] = True
        ps["early_done"] = True
        changed = True
        texts.append(checkpoint_text(a))
    elif a["band"] == "headsup" and not ps["headsup_done"] and settled:
        ps["headsup_done"] = True
        ps["early_done"] = True
        changed = True
        texts.append(headsup_text(a, int(ps["cycle"])))
    elif a["band"] == "early" and not ps["early_done"] and settled:
        ps["early_done"] = True
        changed = True
        texts.append(early_text(a))
    elif a["band"] == "nodata" and a.get("reason") == "no mirror":
        started = state.get("last_session_start") or 0
        if (
            not ps["not_recording_announced"]
            and started
            and time.time() - started > NOT_RECORDING_AFTER_SECS
            and statusline_configured(project_dir)
        ):
            ps["not_recording_announced"] = True
            changed = True
            texts.append(not_recording_text())

    # The setpoint is a token count and the model's window decides whether
    # it fits. Said once per session, with the number for this model.
    if not ps["setpoint_notice_done"] and setpoint_mismatch(a):
        ps["setpoint_notice_done"] = True
        changed = True
        texts.append(setpoint_text(a))

    # Subscription usage windows, once per window, from the same mirror.
    _budget = budget_nudges(state, read_mirror(session_id), project_dir)
    if _budget:
        changed = True
        texts.extend(_budget)

    # A save past the early mark put the compaction to the model and the turn
    # ended without a compact_now: asked once, at the next turn's start. A
    # compaction since clears it (note_compaction); a compact_now banked since
    # answers it silently. It waits for the save's turn to end, like a task
    # close: inside that turn the model may still be about to call it.
    cpd = ps.get("compact_pending")
    if isinstance(cpd, dict) and float(ps.get("last_stop_at") or 0.0) > float(cpd.get("at") or 0.0):
        ps["compact_pending"] = None
        changed = True
        if a["band"] not in ("clear",) and not _ring_compact_now_after(project_dir, float(cpd.get("at") or 0.0)) and not texts:
            texts.append(compact_choice_text(str(cpd.get("fill_pct") or a.get("fill_pct") or "?")))

    return _step_reminders(ps, project_dir, texts, changed)


def _step_reminders(ps: dict, project_dir: str, texts: list[str], changed: bool,
                    *, codex: bool = False) -> tuple[str, bool]:
    # A closed step with no deliberate checkpoint behind it. Delivered once;
    # a checkpoint that landed since the claim answers it silently.
    mp = ps.get("milestone_pending")
    # A task-tool close waits for its turn to end: the save usually follows
    # the TaskUpdate in the same turn, and a nudge between the two asked for
    # what was about to happen (2026-10-04). It stays staged until a Stop.
    if isinstance(mp, dict) and mp.get("kind") == "task" and float(ps.get("last_stop_at") or 0.0) < float(mp.get("at") or 0.0):
        mp = None
    if isinstance(mp, dict) and not texts:
        ps["milestone_pending"] = None
        changed = True
        claim_at = float(mp.get("at") or 0.0)
        # The turn that made the claim started at ``since``; the usual order
        # is save first, closing sentence last, so a save anywhere in that
        # turn answers the claim.
        window_start = float(mp.get("since") or 0.0) or claim_at
        answered = float(ps.get("last_manual_checkpoint_at") or 0.0) > window_start
        if not answered:
            # The state flag is set by checkpoint_save in THIS session's
            # process; a save made from another process (a script, a tool
            # served under a different session id) reaches the ring but not
            # the flag. The ring is the record, so read it: a manual entry
            # newer than the turn's start answers the nudge. (Three false
            # nudges on 2026-09-10 came from exactly that.)
            answered = _ring_manual_after(project_dir, window_start)
        # One prose nudge an hour: past that it is wallpaper (the trial's
        # verdict). Task-tool closes are structural and not rate-limited.
        recent = time.time() - float(ps.get("milestone_nudged_at") or 0.0) < MILESTONE_NUDGE_GAP_SECS
        if not answered and not (recent and mp.get("kind") == "claim"):
            from windvane.milestones import milestone_text

            ps["milestone_nudged_at"] = time.time()
            texts.append(milestone_text(str(mp.get("quote", "")), str(mp.get("kind", "claim"))))

    cadence = _knob_positive("checkpoint_cadence", CADENCE_STOPS, project_dir, include_plugin=not codex)
    stops = int(ps.get("stops_since_checkpoint", 0))
    if stops >= cadence and not texts:
        # Re-arm rather than latch: fires again after another full cadence
        # until a deliberate save resets the count.
        ps["stops_since_checkpoint"] = 0
        changed = True
        if codex:
            texts.append(
                f"<windvane-context>Checkpoint fallback. {stops} {'turn has' if stops == 1 else 'turns have'} passed without a checkpoint "
                "or completed step. Save the current draft with the checkpoint tool, operation save, "
                "and record the next step.</windvane-context>"
            )
        else:
            texts.append(cadence_text(stops))

    return ("\n".join(texts), changed)


def rhythm_text(state: dict, session_id: str, project_dir: str = "") -> str:
    """One line for the PostCompact banner: which compaction this was and where
    the nudges sit, so the model plans work in units that finish before the
    checkpoint call. Uses whatever mirror exists for the window size only --
    that number does not change across a compaction."""
    ps = pressure_state(state)
    cycle = int(ps.get("cycle", 0))
    mirror = read_mirror(session_id)
    window = int((mirror or {}).get("context_window_size") or 0)
    cadence = _knob_positive("checkpoint_cadence", CADENCE_STOPS, project_dir)
    if not window:
        return (
            f"Compaction #{cycle}. No context reading (statusline mirror missing); "
            f"checkpoint on cadence, every {cadence} turns."
        )
    d = compaction_point_detail(window, project_dir, session_id)
    point, source = d["point"], d["source"]
    th = thresholds(window, point, project_dir)
    capped = ""
    if d["capped"]:
        capped = (
            f"; the configured {_k(d['configured'])} is capped at the "
            f"{_k(window)} window -- `/autocompact {d['recommended'] // 1000}k` fits this model"
        )
    # The person's early mark, when set: the plugin row, read raw.
    early = str(config.knob("early_compaction", project_dir) or "").strip()
    early_mark = f"early mark at {early}, " if early.endswith("%") else ""
    return (
        f"Compaction #{cycle}. Rhythm, as percent of the compaction point (the {_k(point)} "
        f"{source} setting{capped}): {early_mark}heads-up at {th['headsup_pct']}, last call at "
        f"{th['checkpoint_pct']}, auto-compaction at {th['trigger_pct']} (the point minus "
        "the output reserve). Compaction is your call (compact_now) at a step end; "
        "plan work in units that finish before the last call."
    )


def mod_marker_path(session_id: str) -> Path:
    """Written by the windvane mod at its session.start: a mod is present and
    writes the mirror itself, so no statusline is needed."""
    return _storage_dir() / "sessions" / f"{session_id}.mod"


def mod_present(session_id: str) -> bool:
    try:
        return bool(session_id) and mod_marker_path(session_id).is_file()
    except Exception:
        return False


BRIEF_MARKER_FRESH_SECS = 120


def brief_marker_path(session_id: str) -> Path:
    """Written by the mod's session.compact hook when it put the rules and
    the checkpoint inside the compacted conversation itself."""
    return _storage_dir() / "sessions" / f"{session_id}.briefed"


def compaction_briefed(session_id: str) -> bool:
    """True while the marker is fresh: the SessionStart(compact) banner then
    leaves the rules and the checkpoint out instead of showing them twice."""
    try:
        return bool(session_id) and time.time() - brief_marker_path(session_id).stat().st_mtime < BRIEF_MARKER_FRESH_SECS
    except Exception:
        return False


def session_start_text(project_dir: str = "", session_id: str = "") -> str:
    """Line for the SessionStart banner when there is no statusLine at all.
    Silent when a statusLine is configured or the windvane mod is writing
    the mirror for this session."""
    if statusline_configured(project_dir) or mod_present(session_id) or read_mirror(session_id):
        return ""
    return (
        "Context pressure: no statusLine configured, so windvane cannot see context "
        "usage. Pre-compaction checkpoint nudges are off; cadence nudges only. "
        "See README: Context pressure."
    )


# ---------------------------------------------------------------------------
# CLI: a ready-made statusline, and a debugging view
# ---------------------------------------------------------------------------


def _fmt_statusline(data: dict) -> str:
    model = (data.get("model") or {}).get("display_name", "") or ""
    model = model.replace("Claude ", "")
    ctx = data.get("context_window") or {}
    used = ctx.get("total_input_tokens") or 0
    window = ctx.get("context_window_size") or 0
    parts = [p for p in [model] if p]
    if used and window:
        point, _ = compaction_point(int(window))
        parts.append(f"ctx {_k(int(used))}/{_k(int(window))}")
        parts.append(f"compact at {_k(point)} ({_k(point - int(used))} left)")
    cost = (data.get("cost") or {}).get("total_cost_usd")
    if cost is not None:
        parts.append(f"${cost:.2f}")
    five = ((data.get("rate_limits") or {}).get("five_hour") or {}).get("used_percentage")
    if five is not None:
        try:
            parts.append(f"5h {float(five):.0f}%")
        except (TypeError, ValueError):
            pass
    cwd = data.get("cwd") or ""
    if cwd:
        parts.append(os.path.basename(cwd))
    return " | ".join(parts)


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "statusline"
    if cmd == "statusline":
        try:
            data = json.load(sys.stdin)
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        record_statusline(data)
        print(_fmt_statusline(data), end="")
        return 0
    if cmd == "assess":
        sid = args[1] if len(args) > 1 else os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        project_dir = args[2] if len(args) > 2 else ""
        print(json.dumps(assess(read_mirror(sid), project_dir), indent=2))
        return 0
    print("usage: python -m windvane.pressure statusline | assess [session_id] [project_dir]")
    return 2


if __name__ == "__main__":
    sys.exit(main())
