"""
Background Miner — subprocess spawner for session log processing.

Heavy mining can't happen in hooks (1-2s timeout). This module spawns
a detached background process that runs after the hook returns.

Follows the same pattern as the daemon (windvane.daemon): subprocess.Popen
with CREATE_NO_WINDOW on Windows, start_new_session on Unix.
"""

from typing import Any
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

# The package's parent directory: what ``python -m windvane.mining.background``
# needs on sys.path. The plugin runs the engine from its own folder, not an
# install, so the spawned miner starts with this as its working directory.
ENGINE_DIR = Path(__file__).resolve().parent.parent.parent


def _storage() -> Path:
    """The store the lock and status live in (honors WINDVANE_DIR, so a
    bench never touches the real miner's lock)."""
    from windvane.paths import get_windvane_storage_dir

    return get_windvane_storage_dir()


def _lock_file() -> Path:
    return _storage() / "mining.lock"


def _status_file() -> Path:
    return _storage() / "mining_status.json"


# A post-session run that completes within this many seconds of the last one
# is downgraded to a live tick: three sessions plus a workflow ended, compacted
# and resumed within minutes and each launched the full 3 GB, 7-minute run.
POST_SESSION_GAP_SECS = 600

# A live tick re-extracts a session already extracted only once it has grown
# by this many main messages: every tick re-read a 513 MB transcript whole
# for a turn or two of growth (2026-10-09). The session-end run takes any
# growth.
LIVE_MIN_GROWTH = 10

# ...and only once that growth is this fraction of what was mined: under a
# session with ten subagents, eleven active sessions had each grown by ten
# messages at every tick, 7.7 GB of transcripts re-read and re-scored every
# five minutes (2026-10-11). The session-end run takes any growth.
LIVE_GROWTH_FRACTION = 0.1

_HELD = None  # this process's miner lock, while it runs


def _live_marker() -> Path:
    return _storage() / "live_mine_last"


def mark_live_tick() -> None:
    """Restart the live interval from now. The turn-end check reads the
    marker's age; the spawner writes it when a tick starts, so a tick longer
    than the interval was followed by the next at the first turn end after
    it, and the miner ran back to back (a 7-minute tick on a 5-minute
    interval, 2026-10-11). The miner writes it again when its tick ends."""
    try:
        _live_marker().write_text(str(time.time()))
    except OSError:
        pass


def is_mining_running() -> bool:
    """Is a miner alive? The process lock (windvane.proc_lock) says: the
    kernel releases it when the holder exits, so a stale lock cannot exist
    and a check-then-write race cannot admit two (four started together all
    won the old pid-file lock, measured 2026-09-25)."""
    from windvane import proc_lock

    return proc_lock.held(_lock_file())


def get_mining_status() -> dict:
    """Get current mining status."""
    status_file = _status_file()
    if not status_file.exists():
        return {"status": "idle"}
    try:
        return json.loads(status_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"status": "unknown"}


def _write_status(status: dict):
    """Write mining status atomically."""
    status_file = _status_file()
    status_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = status_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(status), encoding="utf-8")
    tmp.replace(status_file)


def _acquire_lock() -> bool:
    """Take the miner lock for this process's lifetime. False = held elsewhere."""
    global _HELD
    from windvane import proc_lock

    lock = proc_lock.acquire(_lock_file())
    if lock is None:
        return False
    _HELD = lock
    try:
        # Informational: the pid behind the lock, for a census or a human.
        (_lock_file().parent / "mining.pid").write_text(str(os.getpid()))
    except OSError:
        pass
    return True


def _release_lock():
    """Release this process's miner lock (a no-op for a non-holder)."""
    global _HELD
    if _HELD is not None:
        _HELD.release()
        _HELD = None


def _rss_mb() -> int:
    try:
        import psutil

        return int(psutil.Process().memory_info().rss / 1e6)
    except Exception:
        return -1


class PhaseMeter:
    """Peak resident memory per phase, sampled by a background thread. A
    reading at the end of a phase misses what the phase held and freed:
    the patterns phase ended at 300 MB after climbing to 3.1 GB."""

    def __init__(self, interval: float = 0.5):
        import threading

        self._interval = interval
        self._phase = ""
        self._peaks: dict[str, int] = {}
        # Seconds per phase beside the peaks: a 7-minute live tick said
        # nothing about which phase took the time (2026-10-11).
        self._secs: dict[str, float] = {}
        self._since = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._started = False

    def start(self, phase: str) -> None:
        self._sample()
        self._close()
        self._phase = phase
        self._since = time.time()
        self._sample()
        if not self._started:
            self._started = True
            self._thread.start()

    def _close(self) -> None:
        if self._phase:
            self._secs[self._phase] = round(self._secs.get(self._phase, 0.0) + time.time() - self._since, 1)

    def seconds(self) -> dict[str, float]:
        """Seconds spent in each phase so far (the open phase counted to now)."""
        out = dict(self._secs)
        if self._phase:
            out[self._phase] = round(out.get(self._phase, 0.0) + time.time() - self._since, 1)
        return out

    def _sample(self) -> None:
        if self._phase:
            rss = _rss_mb()
            if rss > self._peaks.get(self._phase, -1):
                self._peaks[self._phase] = rss

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self._sample()

    def stop(self) -> dict[str, int]:
        self._sample()
        self._close()
        self._phase = ""
        self._stop.set()
        if self._started:
            self._thread.join(timeout=2)
        return dict(self._peaks)


def _recent_full_run(status: dict, now: float) -> bool:
    return (
        status.get("status") == "completed"
        and status.get("mode") in ("post_session", "bootstrap", "full")
        and now - float(status.get("completed") or 0) < POST_SESSION_GAP_SECS
    )


def start_mining_background(
    project_path: str,
    mode: str = "post_session",
    windvane_storage_dir: str = "",
) -> bool:
    """
    Spawn a background mining process. Fire-and-forget.

    Args:
        project_path: The project directory to mine sessions for
        mode: Mining mode:
            - "post_session": Index + extract from current session (default)
            - "index_only": Just update session index (fast)
            - "bootstrap": Full historical mining (all sessions)
            - "embed": Generate/update search embeddings
            - "full": Everything including pattern detection
            - "live": Mid-session freshness tick — index + extract + embed
              the active session's new tail and refresh the two most recent
              code indexes; skips patterns/memory maintenance (session-end work)
        windvane_storage_dir: windvane storage directory; empty means the one
            WINDVANE_DIR names (a literal default path sent every
            hook-spawned miner to the real store)

    Returns:
        True if process was spawned, False if mining already running.
    """
    if os.environ.get("WINDVANE_NO_DAEMON", "").strip():
        # Benches and test runs on a temporary store: no background process
        # of any kind may outlive the run (the daemon spawns honour the same
        # switch).
        return False
    if not windvane_storage_dir:
        from windvane.paths import get_windvane_storage_dir

        windvane_storage_dir = str(get_windvane_storage_dir())
    if is_mining_running():
        return False
    if mode == "post_session" and _recent_full_run(get_mining_status(), time.time()):
        mode = "live"  # the full run just happened; index the tail only

    try:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "cwd": str(ENGINE_DIR),
        }
        # The miner is background work: below-normal priority, so a pass
        # never takes cores from what the person is running. On Unix the
        # child lowers itself (the __main__ block).
        if platform.system() == "Windows":
            CREATE_NO_WINDOW = 0x08000000
            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            kwargs["creationflags"] = CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS
        else:
            kwargs["start_new_session"] = True

        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "windvane.mining.background",
                "--project",
                project_path,
                "--mode",
                mode,
                "--storage",
                windvane_storage_dir,
            ],
            **kwargs,
        )
        return True
    except Exception:
        return False


# ── Background worker entry point ────────────────────────────────────────


def _recent_subprojects(index, root: str, limit: int = 5) -> list[str]:
    """Sub-project roots whose files recent sessions actually edited.

    The root build's file walk prunes nested project-marker dirs, so each
    active sub-project needs its own (incremental, cheap) build — otherwise
    the indexes that pre-edit hooks and deps_map symbol lookup read go stale.
    """
    from windvane.paths import _normalize_path, resolve_project_for_file

    norm_root = _normalize_path(root)

    def _get(meta, key, default):
        if isinstance(meta, dict):
            return meta.get(key, default)
        return getattr(meta, key, default)

    sessions = sorted(
        index.sessions.values(),
        key=lambda m: _get(m, "last_timestamp", ""),
        reverse=True,
    )[:10]
    out: list[str] = []
    for meta in sessions:
        for f in _get(meta, "files_edited", [])[:200]:
            try:
                sub = _normalize_path(resolve_project_for_file(f, norm_root))
            except Exception:
                continue
            if sub and sub != norm_root and sub not in out:
                out.append(sub)
                if len(out) >= limit:
                    return out
    return out


def _recent_session_files(index, sessions: int = 15) -> set:
    """Basenames edited in the most recent sessions — the "active area"
    signal mistake hygiene uses to keep mistakes near current work hot."""
    metas = sorted(
        (m for m in index.sessions.values()),
        key=lambda m: (
            m.get("last_timestamp", "")
            if isinstance(m, dict)
            else getattr(m, "last_timestamp", "")
        ),
        reverse=True,
    )[:sessions]
    out: set = set()
    for meta in metas:
        files = (
            meta.get("files_edited", [])
            if isinstance(meta, dict)
            else getattr(meta, "files_edited", [])
        )
        for f in files:
            try:
                out.add(Path(f).name.lower())
            except Exception:
                continue
    return out


def _schema_canary(index) -> str:
    """Detect a collapse in JSONL recognition rate (a Claude Code log-format
    change would silently degrade everything mining produces). Compares the
    newest sessions against the historical baseline; returns a warning line,
    or "" when healthy or there's not enough data to judge."""
    MIN_LINES = 50  # ignore tiny sessions — their ratios are noise
    MIN_BASELINE_SESSIONS = 5
    RECENT_WINDOW = 3

    sessions = [
        m for m in index.sessions.values() if m.get("line_count", 0) >= MIN_LINES
    ]
    if len(sessions) < MIN_BASELINE_SESSIONS + RECENT_WINDOW:
        return ""
    sessions.sort(key=lambda m: m.get("last_timestamp", ""))
    recent = sessions[-RECENT_WINDOW:]
    baseline = sessions[:-RECENT_WINDOW]

    def rate(group):
        lines = sum(m.get("line_count", 0) for m in group)
        known = sum(m.get("known_type_count", 0) for m in group)
        return (known / lines) if lines else 1.0

    base_rate = rate(baseline)
    recent_rate = rate(recent)
    if base_rate >= 0.8 and recent_rate < 0.5 * base_rate:
        return (
            f"session-log recognition collapsed: {recent_rate:.0%} of recent "
            f"log lines recognized vs {base_rate:.0%} baseline — Claude Code "
            f"may have changed its log format; session mining is degraded "
            f"(update windvane or report an issue)"
        )
    return ""


def run_mining(project_path: str, mode: str, windvane_storage_dir: str):
    """Keep the dedicated worker's lock, status and indirect writes in its selected store."""
    previous = os.environ.get("WINDVANE_DIR")
    storage = Path(windvane_storage_dir).expanduser().resolve() if windvane_storage_dir else _storage()
    os.environ["WINDVANE_DIR"] = str(storage)
    try:
        _run_mining(project_path, mode, str(storage))
    finally:
        if previous is None:
            os.environ.pop("WINDVANE_DIR", None)
        else:
            os.environ["WINDVANE_DIR"] = previous


def _run_mining(project_path: str, mode: str, windvane_storage_dir: str):
    """
    Main mining worker. Runs in a background subprocess.

    Called by __main__ block below.
    """
    if not _acquire_lock():
        return

    started = time.time()
    current_phase = "indexing"
    # Per-phase failures are isolated and recorded here instead of aborting the
    # remaining phases: a runtime error in extraction must not silently kill
    # patterns/cleanup/code-index for the run (the old blocks caught only
    # ImportError, so any other exception did exactly that).
    phase_errors: dict[str, str] = {}
    # Peak resident memory per phase: the miner reached 3.1 GB resident /
    # 3.6 GB committed on 2026-09-25 and nothing said where.
    meter = PhaseMeter()
    meter.start(current_phase)

    def _phase_status(phase: str, **extra):
        nonlocal current_phase
        current_phase = phase
        meter.start(phase)
        _write_status(
            {
                "status": "running",
                "project": project_path,
                "mode": mode,
                "started": started,
                "phase": phase,
                "rss_by_phase": meter._peaks,
                "seconds_by_phase": meter.seconds(),
                **extra,
            }
        )

    try:
        _phase_status("indexing")

        # Phase 1: Build/update session index. Not isolated: every later phase
        # consumes the index, so there is nothing useful to continue with.
        from windvane.mining.session_index import build_project_index

        if mode == "codex":
            from windvane.codex.history import refresh_index

            index, batch = refresh_index(project_path, Path(windvane_storage_dir))
        else:
            index = build_project_index(project_path, windvane_storage_dir)

        if not index:
            _write_status(
                {
                    "status": "completed",
                    "project": project_path,
                    "mode": mode,
                    "result": {"sessions": 0, "messages": 0, "extractions": 0},
                    "completed": time.time(),
                }
            )
            return

        sessions_count = index.get_session_count()
        messages_count = index.get_total_messages()

        # Phase 2: Run extractors (if mode supports it). "live" runs them
        # too: extraction skips already-seen sessions and re-extracts grown
        # ones, so mid-session runs only pay for the active session's tail.
        extraction_count = 0
        if mode in ("post_session", "bootstrap", "full", "live") or (mode == "codex" and batch.sessions):
            _phase_status("extracting", sessions_indexed=sessions_count)
            try:
                from windvane.mining.extractors import run_extraction_pipeline

                # A live tick re-reads a grown session only once it has
                # grown by a few turns and by a tenth of what was mined; the
                # session-end run takes every one.
                extraction_count = run_extraction_pipeline(
                    project_path,
                    batch if mode == "codex" else index,
                    windvane_storage_dir,
                    min_growth=LIVE_MIN_GROWTH if mode == "live" else 1,
                    growth_fraction=LIVE_GROWTH_FRACTION if mode == "live" else 0.0,
                )
            except ImportError:
                pass  # optional dependency missing -- expected, not an error
            except Exception as e:
                phase_errors["extracting"] = str(e)[:200]

            # Mined entries are inserted with auto_embed=False (bulk path), so
            # nothing gave them vectors until the next post_session sweep of
            # the session's OWN project -- and attribution files them under
            # sub-projects, which that sweep never touched. The vector half of
            # hybrid_search stayed empty there, leaving only the keyword half's
            # zero-score tail (2026-09-10). Embed exactly the projects that
            # just received entries. This is the background miner: a hook
            # process never reaches run_mining (it spawns this module), so the
            # cost never lands in the edit path.
            try:
                from windvane.mining.extractors import projects_fed_last_run
                from windvane.store import MemoryStore

                fed = projects_fed_last_run()
                if fed:
                    _mstore = MemoryStore(storage_dir=windvane_storage_dir)
                    for _fed_project in fed:
                        _mstore.embed_all_memories(_fed_project)
            except ImportError:
                pass
            except Exception as e:
                phase_errors["mined_embedding"] = str(e)[:200]

        # Phase 3: Generate embeddings (incremental -- watermarks mean only
        # the new transcript tail embeds, so it is cheap to refresh every
        # session end and every live tick)
        if mode == "codex" and batch.sessions:
            from windvane.codex import vectors

            _phase_status("embedding")
            try:
                vectors.build(batch._path.parent, project_path, batch)
            except Exception as e:
                phase_errors["embedding"] = str(e)[:200]
        if mode in ("post_session", "embed", "bootstrap", "full", "live"):
            _phase_status("embedding")
            try:
                from windvane.mining.search import build_session_embeddings

                build_session_embeddings(project_path, index, windvane_storage_dir)
            except ImportError:
                pass  # search/embedding deps not installed
            except Exception as e:
                phase_errors["embedding"] = str(e)[:200]

        # Phase 4: Pattern detection -- run every session end so the session-start
        # "recurring errors / struggles" banner stays current instead of frozen at
        # the one-time bootstrap (cheap: aggregates the already-built index)
        if mode in ("post_session", "bootstrap", "full") or (mode == "codex" and batch.sessions):
            _phase_status("patterns")
            try:
                from windvane.mining.patterns import detect_all_patterns

                detect_all_patterns(project_path, index, windvane_storage_dir)
            except ImportError:
                pass
            except Exception as e:
                phase_errors["patterns"] = str(e)[:200]

        # Phase 5: Store hygiene (dedup + broken removal) AND keep memory
        # embeddings fresh. embed_all_memories is incremental (only new entries),
        # so hybrid_search "just works" without a manual embed_all — fixing the
        # stale embeddings.npy. Both reuse one store; embedding has its own try
        # so a cleanup failure never blocks it.
        # A standing session rarely ends, so its live ticks take the phase
        # too, at most once a day (windvane.hygiene.due).
        from windvane import hygiene

        if mode in ("post_session", "bootstrap", "full") or (mode == "live" and hygiene.due(windvane_storage_dir)):
            _phase_status("memory_maintenance")
            try:
                from windvane.store import MemoryStore

                store = MemoryStore(storage_dir=windvane_storage_dir)
                try:
                    store.cleanup_memories(project_path, dry_run=False)
                except Exception as e:
                    phase_errors["memory_cleanup"] = str(e)[:200]
                # Mistake hygiene: one-off auto-captured mistakes that went
                # stale (3+ weeks, never recurred, away from current work)
                # move to the archive so pre-edit banners keep their signal.
                # Sub-projects hold their own mistake stores — sweep the
                # recently-active ones too.
                try:
                    recent = _recent_session_files(index)
                    # Sweep EVERY registered project, not just recent ones:
                    # dormant projects (an old sub-project's store) are
                    # exactly where stale mistakes pile up, and the sweep is
                    # a cheap json pass per project.
                    from windvane.paths import _get_manifest

                    for proj_path in (
                        _get_manifest().get("projects", {}) or {project_path: 1}
                    ):
                        store.archive_stale_mistakes(
                            proj_path, recent_files=recent, dry_run=False
                        )
                except Exception as e:
                    phase_errors["mistake_hygiene"] = str(e)[:200]
                # Checkpoint task files older than the retention that no
                # ring names any more (checkpoints.prune_task_files).
                try:
                    from windvane.checkpoints import prune_task_files

                    prune_task_files(Path(windvane_storage_dir).expanduser())
                except Exception as e:
                    phase_errors["task_file_retention"] = str(e)[:200]
                # Curated-lessons bridge: dated entries in lesson files
                # sync as protected "lesson" memories with code-index-joined
                # triggers. STRICTLY opt-in: runs only when config.json
                # sets lessons_globs; no default path ships with the tool.
                try:
                    from windvane.mining.lessons import sync_lessons

                    sync_lessons(store, project_path)
                    for sub in _recent_subprojects(index, project_path):
                        sync_lessons(store, sub)
                except Exception as e:
                    phase_errors["lessons"] = str(e)[:200]
                try:
                    store.embed_all_memories(project_path)
                except Exception as e:
                    phase_errors["memory_embedding"] = str(e)[:200]
                # Every other project: cleaned without aging, and the gone
                # empty ones forgotten (windvane.hygiene), once a day.
                if hygiene.due(windvane_storage_dir):
                    try:
                        swept = hygiene.sweep_projects(store, project_path)
                        if swept["errors"]:
                            phase_errors["project_sweep"] = str(swept["errors"])[:200]
                    except Exception as e:
                        phase_errors["project_sweep"] = str(e)[:200]
                    hygiene.stamp(windvane_storage_dir)
            except Exception as e:
                phase_errors["memory_maintenance"] = str(e)[:200]

        # Phase 6: Code index (per-project symbol table) -- the substrate for
        # pre-edit import/export verification + blast-radius. Incremental,
        # mtime-keyed, ast-only, scoped to one project (cheap every session end).
        if mode in ("post_session", "bootstrap", "full", "live"):
            _phase_status("code_index")
            try:
                from windvane.code_index import build_code_index
                from windvane.paths import get_project_memory_dir

                build_code_index(project_path, get_project_memory_dir(project_path))
                # Sub-projects the recent sessions actually edited get their
                # own refresh: the root build's walk prunes nested
                # project-marker dirs, so without this the per-sub-project
                # indexes (read by pre-edit hooks and deps_map symbol lookup)
                # go stale forever in workspace setups. Live ticks sweep only
                # the two most recent (= the active session's projects).
                try:
                    limit = 2 if mode == "live" else 5
                    for sub in _recent_subprojects(index, project_path, limit=limit):
                        build_code_index(sub, get_project_memory_dir(sub))
                except Exception as e:
                    phase_errors["code_index_subprojects"] = str(e)[:200]
            except Exception as e:
                phase_errors["code_index"] = str(e)[:200]

        final = {
            "status": "completed",
            "project": project_path,
            "mode": mode,
            "result": {
                "sessions": sessions_count,
                "messages": messages_count,
                "extractions": extraction_count,
            },
            "rss_by_phase": meter.stop(),
            "seconds_by_phase": meter.seconds(),
            "completed": time.time(),
        }
        try:
            warning = _schema_canary(index)
            if warning:
                final["schema_warning"] = warning
        except Exception:
            pass  # the canary must never break the run it watches
        if phase_errors:
            final["phase_errors"] = phase_errors
        _write_status(final)

    except Exception as e:
        status = {
            "status": "error",
            "project": project_path,
            "mode": mode,
            "phase": current_phase,
            "error": str(e),
            "rss_by_phase": meter.stop(),
            "seconds_by_phase": meter.seconds(),
            "completed": time.time(),
        }
        if phase_errors:
            status["phase_errors"] = phase_errors
        _write_status(status)
    finally:
        if mode == "live":
            mark_live_tick()
        _release_lock()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="windvane session miner")
    parser.add_argument("--project", required=True, help="Project path")
    parser.add_argument("--mode", default="post_session", help="Mining mode")
    parser.add_argument("--storage", default="", help="Storage dir")
    args = parser.parse_args()

    if hasattr(os, "nice"):
        try:
            os.nice(10)  # background work (Windows sets the class at spawn)
        except OSError:
            pass
    run_mining(args.project, args.mode, args.storage)
