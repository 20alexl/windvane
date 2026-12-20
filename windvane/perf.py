"""Hook timing: how long each hook waited for the daemon's lock and ran, by path.

The daemon records one sample per hook it serves, keyed by the hook type and
the path the event came by: ``bridge`` (the mod's POST /hook, no process
started) or ``client`` (a command hook's ``daemon_client.py`` process). A
client sample also carries the client's own time from its first line to the
daemon's receipt, which covers reading the payload and connecting; the
interpreter start before that first line is not visible from inside, and
``python -m windvane.perf --probe`` measures it on this machine.

Samples live in memory and are written to ``perf.json`` in the store at most
every FLUSH_S seconds, so another process (the CLI, the report) can read them.
The last KEEP samples per hook and path are kept. Nothing here may raise into
a hook: a failed write loses timing, never an event.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Optional

KEEP = 512
FLUSH_S = 30.0
FILE_NAME = "perf.json"
SCHEMA = 1

_lock = threading.Lock()
_mem: dict = {}
_loaded = False
_last_flush = 0.0
_dirty = False


def _path():
    from windvane.config import store_dir

    return store_dir() / FILE_NAME


def reset() -> None:
    """Forget the samples in memory (a fresh process). The file stays."""
    global _mem, _loaded, _last_flush, _dirty
    with _lock:
        _mem = {}
        _loaded = False
        _last_flush = 0.0
        _dirty = False


def _load_locked() -> None:
    global _mem, _loaded
    if _loaded:
        return
    _loaded = True
    try:
        from windvane import atomic

        data = atomic.read_json(_path(), default=None)
    except Exception:
        data = None
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return
    for hook, paths in hooks.items():
        if not isinstance(paths, dict):
            continue
        for via, series in paths.items():
            if not isinstance(series, dict):
                continue
            row = _mem.setdefault(str(hook), {}).setdefault(str(via), {"wait": [], "run": [], "client": []})
            for key in row:
                vals = series.get(key)
                if isinstance(vals, list):
                    row[key] = [float(v) for v in vals if isinstance(v, (int, float))][-KEEP:]


def record(hook: str, via: str, *, wait_ms: float, run_ms: float, client_ms: Optional[float] = None) -> None:
    """One served hook. Flushes to disk when the last write is FLUSH_S old."""
    global _dirty
    try:
        with _lock:
            _load_locked()
            row = _mem.setdefault(str(hook), {}).setdefault(str(via), {"wait": [], "run": [], "client": []})
            row["wait"].append(round(float(wait_ms), 2))
            row["run"].append(round(float(run_ms), 2))
            if client_ms is not None and client_ms >= 0:
                row["client"].append(round(float(client_ms), 2))
            for key in row:
                del row[key][:-KEEP]
            _dirty = True
            due = time.monotonic() - _last_flush >= FLUSH_S
        if due:
            flush()
    except Exception:
        pass


def flush() -> None:
    """Write the samples in memory to the store's perf.json."""
    global _last_flush, _dirty
    try:
        with _lock:
            if not _dirty:
                _last_flush = time.monotonic()
                return
            data = {"schema": SCHEMA, "written": time.time(), "hooks": _mem}
            from windvane import atomic

            atomic.write_json(_path(), data)
            _last_flush = time.monotonic()
            _dirty = False
    except Exception:
        pass


def _pct(vals: list, q: float) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    pos = (len(s) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (pos - lo), 2)


def summary() -> dict:
    """{hook: {via: {n, wait_p50, wait_p95, run_p50, run_p95, run_max, client_p50, client_p95}}}."""
    with _lock:
        _load_locked()
        out: dict = {}
        for hook, paths in _mem.items():
            for via, row in paths.items():
                run = row.get("run") or []
                out.setdefault(hook, {})[via] = {
                    "n": len(run),
                    "wait_p50": _pct(row.get("wait") or [], 0.5),
                    "wait_p95": _pct(row.get("wait") or [], 0.95),
                    "run_p50": _pct(run, 0.5),
                    "run_p95": _pct(run, 0.95),
                    "run_max": max(run) if run else None,
                    "client_p50": _pct(row.get("client") or [], 0.5),
                    "client_p95": _pct(row.get("client") or [], 0.95),
                }
        return out


def _fmt(v: Optional[float]) -> str:
    return "-" if v is None else (f"{v:.0f}" if v >= 10 else f"{v:.1f}")


def render() -> str:
    """A plain-text table of the recorded timings, in milliseconds."""
    s = summary()
    if not s:
        return "No hook timings recorded yet. The daemon records one per hook it serves."
    head = ("hook", "path", "n", "wait p50", "wait p95", "run p50", "run p95", "run max", "client p50", "client p95")
    rows = [head]
    for hook in sorted(s):
        for via in sorted(s[hook]):
            r = s[hook][via]
            rows.append((hook, via, str(r["n"]), _fmt(r["wait_p50"]), _fmt(r["wait_p95"]), _fmt(r["run_p50"]),
                         _fmt(r["run_p95"]), _fmt(r["run_max"]), _fmt(r["client_p50"]), _fmt(r["client_p95"])))
    widths = [max(len(r[i]) for r in rows) for i in range(len(head))]
    lines = ["  ".join(c.ljust(widths[i]) if i < 2 else c.rjust(widths[i]) for i, c in enumerate(r)) for r in rows]
    lines.append("")
    lines.append("Milliseconds. wait: queued behind the daemon's hook lock. run: the handler. "
                 "client: a command hook's process from its first line to the daemon (interpreter start not included; "
                 "--probe measures it).")
    return "\n".join(lines)


def probe(runs: int = 5) -> str:
    """Time a bare interpreter start, the part of a command hook no sample sees."""
    import subprocess

    times = []
    for _ in range(runs):
        t = time.perf_counter()
        subprocess.run([sys.executable, "-S", "-c", "import json, socket"], check=False)
        times.append((time.perf_counter() - t) * 1000)
    return f"Interpreter start ({runs} runs, {sys.executable} -S): p50 {_fmt(_pct(times, 0.5))} ms, max {_fmt(max(times))} ms"


def main(argv: Optional[list] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    print(render())
    if "--probe" in args:
        print()
        print(probe())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
