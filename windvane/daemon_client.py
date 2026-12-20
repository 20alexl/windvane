"""
Thin hook client -- the process Claude Code actually spawns per hook event.

Run with ``python -S`` (skip site initialization) by the plugin's classic
hooks:

    python -S "<plugin root>/windvane/daemon_client.py" <event>

with the hook's JSON on stdin. This file imports only stdlib modules, so a
hook costs interpreter start + one TCP round trip to the daemon (~30-60ms)
instead of the full package import chain (~220ms). When the daemon is down,
unsupported, or anything at all goes wrong, it falls back to running the
real handler in-process (``windvane.events.dispatch``) -- same behaviour,
original cost -- and fire-and-forgets a daemon (re)start for the next call.

Invoked by path, not as a module (``-S`` leaves site-packages off sys.path,
and the plugin is not installed); the engine directory is derived from
__file__ for the fallback import and the daemon spawn.
"""

from typing import Any
import json
import os
import socket
import sys
import threading
import time

_T0 = time.time()  # this process's first line, for the daemon's timing (windvane.perf)

# Events this client sends to the daemon. Lifecycle events (session
# start/end, stop, compaction) run in-process from here: they are rare and
# this path pays an interpreter start either way. The daemon serves most of
# them too (daemon._HOOK_EVENTS), for the plugin's hooks module.
DAEMON_EVENTS = {
    "pre_edit_json",
    "post_edit_json",
    "bash_json",
    "prompt_json",
    "codex_prompt_json",
    "codex_post_tool_json",
    "codex_post_model_json",
    "codex_pre_tool_json",
    "pre_read_json",
    "tool_failure_json",
    "post_batch_json",
    "pre_bash_json",
    "pre_tool_json",
    "pre_call_json",
}

# The events whose answer can deny a tool call. Without an answer the call goes
# ahead, so a lost reply falls back to the handler here: a repeat of a check
# costs one more recorded denial at worst (compliance dedupes by tool call).
GUARDS = {"pre_call_json", "pre_tool_json", "pre_bash_json", "pre_edit_json", "pre_read_json", "codex_pre_tool_json"}

# How long to wait for the reply, in seconds, inside each hook's budget in
# hooks.json. A guard leaves its fallback room to run. Every other event is not
# run a second time, so it can use what the fallback would have had.
GUARD_WAIT_S = 1.5
REPLY_WAIT_S = 2.5
_LONG_REPLY_WAIT_S = {"prompt_json": 9.0, "codex_prompt_json": 9.0}  # its budget is 10 s, and the reply is the banner

# daemon.HTTP_MAX_BODY, copied (a test keeps the two in step). The daemon refuses
# a longer line, so a hook with a result that large runs here without asking.
MAX_LINE_BYTES = 16 * 1024 * 1024

# daemon.SESSION_ENV, copied: this file imports nothing of the package's
# (python -S). A test keeps the two in step.
CODEX_MARKS = ("WINDVANE_EARLY_COMPACTION", "WINDVANE_HEADSUP_PERCENT",
               "WINDVANE_LAST_CALL_PERCENT", "WINDVANE_OUTPUT_RESERVE",
               "WINDVANE_CHECKPOINT_CADENCE", "WINDVANE_BUDGET_FIVE_HOUR_PCT",
               "WINDVANE_BUDGET_SEVEN_DAY_PCT", "WINDVANE_BUDGET_PCT",
               "WINDVANE_STALL_TURNS", "WINDVANE_STALL_DECAY", "WINDVANE_SEMANTIC")
SESSION_ENV = (
    "CLAUDE_PROJECT_DIR",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "WINDVANE_AUTONOMY",
    "WINDVANE_ALERT_COMMAND",
    "WINDVANE_STRIKE_CAP",
    "WINDVANE_GOAL_TURN_CAP",
    "WINDVANE_LIVE_MINE",
    *CODEX_MARKS,
)

# The plugin root: the directory that holds the windvane package.
_ENGINE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _storage_dir() -> str:
    """The store, resolved the way windvane.config.store_dir() resolves it:
    WINDVANE_DIR when set, else ~/.windvane."""
    override = os.environ.get("WINDVANE_DIR", "").strip()
    if override:
        return os.path.expanduser(override)
    return os.path.join(os.path.expanduser("~"), ".windvane")


def _read_stdin(timeout_secs: float = 0.5) -> str:
    """One payload, or "" when stdin gives nothing within the timeout."""
    result = {"data": ""}

    def _read():
        try:
            result["data"] = sys.stdin.read()
        except Exception:
            pass

    t = threading.Thread(target=_read, daemon=True)
    t.start()
    t.join(timeout=timeout_secs)
    return result["data"]


_DEBUG = os.environ.get("WINDVANE_HOOK_DEBUG", "")


def _dbg(msg: str) -> None:
    if _DEBUG:
        sys.stderr.write(f"[daemon_client] {msg}\n")


def _engine_version() -> str:
    """This install's version, sent so a daemon left running from an older
    install exits after answering (daemon.note_client_version)."""
    if _ENGINE_DIR not in sys.path:
        sys.path.insert(0, _ENGINE_DIR)
    try:
        from windvane import __version__

        return __version__
    except Exception:
        return ""


def _try_daemon(hook_type: str, payload: str) -> bool:
    """One TCP round trip. True = the daemon has it (its output printed, or
    the outcome unknown); False = use the fallback. Once the request is sent, a
    lost reply says nothing about the handler, which may have finished, so it
    is not run a second time here: the event would be recorded twice, on a
    machine already too busy to answer in time. A guard is the exception: it
    has no answer without its output, and no answer lets the tool call through."""
    guard = hook_type in GUARDS
    sent = False
    port_file = os.path.join(_storage_dir(), "daemon_port")
    token_file = os.path.join(_storage_dir(), "daemon_token")
    try:
        with open(port_file) as f:
            port = int(f.read().strip())
        with open(token_file) as f:
            token = f.read().strip()  # the daemon's secret; a request without it is refused
        if not token:
            return False
        request = {
            "token": token,
            "hook_event": hook_type,
            "stdin": payload,
            # This process's own session environment, which the daemon
            # applies for the call (daemon.SESSION_ENV).
            "env": {k: os.environ.get(k, "") for k in SESSION_ENV
                    if k not in CODEX_MARKS or hook_type.startswith("codex_")},
            "t0": _T0,
            "version": _engine_version(),
        }
        line = (json.dumps(request) + "\n").encode("utf-8")
        if len(line) > MAX_LINE_BYTES:
            return False
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.25)
        sock.connect(("127.0.0.1", port))
        # Handlers are ~5-30ms warm, and a busy daemon queues hooks behind one
        # lock.
        sock.settimeout(GUARD_WAIT_S if guard else _LONG_REPLY_WAIT_S.get(hook_type, REPLY_WAIT_S))
        sent = True
        sock.sendall(line)
        data = b""
        while b"\n" not in data:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
        sock.close()
        response = json.loads(data.decode("utf-8").strip())
        if "output" not in response:
            _dbg(f"daemon error response: {str(response)[:120]}")
            return bool(response.get("ran")) and not guard  # refused unrun: the real handler runs here
        out = response["output"]
        if out:
            sys.stdout.write(out)
            sys.stdout.flush()
        _dbg("served by daemon")
        return True
    except Exception as e:
        repeat = guard or not sent
        _dbg(f"daemon unreachable: {type(e).__name__}: {e}" + ("" if repeat else " (request sent, not repeated)"))
        return not repeat


def _run_fallback(hook_type: str, payload: str) -> None:
    """Run the real handler in this process (engine dir on sys.path; the
    site initialization skipped by -S doesn't matter for a source tree)."""
    sys.path.insert(0, _ENGINE_DIR)
    try:
        from windvane import events

        dispatch = getattr(events, "dispatch", None)
        if callable(dispatch):
            out = dispatch(hook_type, payload)
            if out:
                sys.stdout.write(out)
                sys.stdout.flush()
        else:
            # The argv-style entry: it reads the event from sys.argv[1] (as
            # this process already has it) and the cached stdin from common.
            from windvane.events import common

            common._stdin_cache = payload
            sys.argv = ["windvane.events", hook_type]
            events.main()
    except SystemExit:
        pass
    except Exception:
        pass


def _nudge_daemon() -> None:
    """Fire-and-forget daemon start so the NEXT hook call is fast. After the
    fallback has produced its output, so the only cost is this spawn.

    A 30s-TTL marker keeps a burst of falling-back hooks from spawning a
    pile of interpreters; the daemon's own process lock (windvane.proc_lock)
    is what guarantees that at most one of them stays."""
    if os.environ.get("WINDVANE_NO_DAEMON", "").strip():
        return  # benches / temporary stores: never spawn from here
    marker = os.path.join(_storage_dir(), "daemon_starting")
    try:
        if os.path.exists(marker) and time.time() - os.path.getmtime(marker) < 30:
            return
        with open(marker, "w") as f:
            f.write(str(time.time()))
    except Exception:
        pass
    try:
        import subprocess

        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(
            [sys.executable, "-m", "windvane.daemon"],
            cwd=_ENGINE_DIR,
            **kwargs,
        )
    except Exception:
        pass


def main() -> None:
    hook_type = sys.argv[1] if len(sys.argv) > 1 else ""
    if not hook_type:
        return
    dispatch(hook_type, _read_stdin())


def dispatch(hook_type: str, payload: str) -> None:
    """Route a translated event exactly as the command entry point would."""
    if hook_type in DAEMON_EVENTS and _try_daemon(hook_type, payload):
        return

    _run_fallback(hook_type, payload)
    if hook_type in DAEMON_EVENTS:
        _nudge_daemon()


if __name__ == "__main__":
    main()
