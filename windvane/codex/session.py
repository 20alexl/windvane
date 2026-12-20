"""Bind each request independently. A stdio server can serve several threads."""

import hashlib
import json
import os
from pathlib import Path
import re

from windvane.config import store_dir
from windvane.tools import _repo_root


def session_key(thread_id: str) -> str:
    """Keep the leading bytes distinctive for run reports that abbreviate the ID."""
    if not isinstance(thread_id, str) or not thread_id.strip() or len(thread_id) > 256:
        raise ValueError("Missing or invalid Codex thread ID.")
    return hashlib.sha256(thread_id.encode("utf-8")).hexdigest()[:32] + "-codex"


def request_for(name: str, arguments: dict, meta: dict) -> dict:
    """Only the MCP envelope can supply identity. Never inherit a Claude session."""
    thread = meta.get("threadId")
    if thread is None:
        # A client with no thread can inspect an explicit project. Never let a
        # missing identity fall through to the engine's shared hook_state.json.
        if not arguments.get("project_path") or not (
            name == "deps" or (name == "memory" and arguments.get("operation") in
                               ("recall", "recent", "search", "archive_search", "list_rules", "list_mistakes"))
        ):
            raise ValueError("This call needs a Codex thread ID. Run it from the Codex CLI.")
        sid = session_key("unbound-project-read")
    else:
        sid = session_key(thread)

    store = store_dir().resolve()
    cwd = Path.cwd()
    state_file = store / "sessions" / f"{sid}.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        state = {}
    if not isinstance(state, dict):
        raise ValueError("Invalid windvane session state.")
    active = state.get("active_project")
    if active:
        if not isinstance(active, str):
            raise ValueError("Invalid project in session state.")
        cwd = Path(active)
        if not cwd.is_absolute() or not cwd.is_dir():
            raise ValueError("The session project is unavailable. Reopen it in Codex.")
    elif cwd.resolve() == Path(__file__).resolve().parents[2]:
        # Both the plugin and manual registration start Python in the engine
        # directory. Tool discovery can precede trust in the SessionStart hook.
        explicit = Path(arguments.get("project_path") or "")
        if not explicit.is_absolute():
            raise ValueError("No project bound. Review /hooks and start a new chat, or pass an absolute project_path.")
        cwd = explicit.resolve()

    args = dict(arguments)
    # Identity only comes from the MCP envelope, never a model argument.
    args.pop("_codex_turn_id", None)
    context = meta.get("x-codex-turn-metadata")
    if name in ("checkpoint", "compact_now") and isinstance(context, dict) and context.get("thread_id") == thread:
        turn = context.get("turn_id")
        if isinstance(turn, str) and turn.strip() and len(turn) <= 256:
            args["_codex_turn_id"] = turn
    if args.get("project_path"):
        project = (cwd / args["project_path"]).resolve()
        if not project.is_dir():
            raise ValueError("The project directory does not exist.")
        saving = name == "compact_now" or (name == "checkpoint" and args.get("operation", "save") == "save")
        if active and saving:
            bound = Path(_repo_root(str(cwd)))
            target = Path(_repo_root(str(project)))
            if not (target.is_relative_to(bound) or bound.is_relative_to(target)):
                raise ValueError("The checkpoint project conflicts with the active Codex session.")
        args["project_path"] = str(project)
    if "task_id" in args and not re.fullmatch(r"task_[0-9]+", args["task_id"]):
        raise ValueError("Invalid checkpoint task ID.")
    env = {"CLAUDE_PROJECT_DIR": str(cwd), "CLAUDE_CODE_SESSION_ID": sid, "WINDVANE_DIR": str(store)}
    if name == "mine":
        env["CLAUDE_CONFIG_DIR"] = os.environ.get("CLAUDE_CONFIG_DIR", "")
        env["WINDVANE_SEMANTIC"] = os.environ.get("WINDVANE_SEMANTIC", "")
    if name in ("mine", "compact_now", "checkpoint"):
        home = os.environ.get("CODEX_HOME", "").strip()
        env["CODEX_HOME"] = str(Path(home).expanduser().resolve() if home else Path.home() / ".codex")
    return {
        "tool": name,
        "arguments": args,
        "env": env,
    }
