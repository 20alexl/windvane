"""Resolve a child brief from the parent's recorded spawn, never from order."""

import json
from pathlib import Path
import re

from windvane.codex.rollout import read_rollout

_FILE = re.compile(r"""(?:^|[\s"'\x60(])([^\s"'\x60<>()|,;]+?\.[\w-]+)(?::\d+)?(?=$|[\s"'\x60),.;:])""")


def spawn_files(project: str, session: str, state: dict, child: str) -> tuple[str, list[str]]:
    """SubagentStart supplies the child's rollout and a new turn ID. Only
    the parent's started item ties the child thread to the original call."""
    fallback = (child, [])
    try:
        path = state.get("run", {}).get("codex_transcript_path", "")
        source = read_rollout(path, session, project, limit=1 << 20)
        if not source.valid or not source.tail_intact:
            return fallback
        starts = set()
        requests = {}
        for row in source.rows:
            p = row["payload"]
            if row["type"] == "event_msg" and p.get("type") == "item_completed":
                item = p.get("item") or {}
                if (item.get("type") == "SubAgentActivity" and item.get("kind") == "started"
                        and p.get("thread_id", source.meta["id"]) == source.meta["id"]):
                    starts.add((item["id"], item["agent_thread_id"]))
            elif row["type"] == "response_item" and p.get("type") == "function_call":
                key = p.get("call_id")
                if key:
                    requests[key] = p if requests.get(key, p) == p else None
        matches = [key for key, agent in starts if agent == child]
        if len(matches) != 1 or sum(key == matches[0] for key, _ in starts) != 1:
            return fallback
        call = matches[0]
        request = requests.get(call) or {}
        if request.get("namespace") != "collaboration" or request.get("name") != "spawn_agent":
            return fallback
        args = request["arguments"]
        if isinstance(args, str):
            args = json.loads(args)
        message = args.get("message", "")
        root = Path(project).resolve()
        cwd = Path(source.meta["cwd"]).resolve()
        files = []
        for match in _FILE.finditer(message[:16384]):
            name = match[1]
            if len(name) > 512 or name.startswith(("//", "\\\\")):
                continue
            file = cwd / name
            if file.is_relative_to(root) and ".." not in file.parts and file.resolve() == file and file.is_file():
                files.append(file.relative_to(root).as_posix())
                if len(files) == 8:
                    break
        return call, files
    except (OSError, TypeError, ValueError, KeyError, AttributeError, RuntimeError):
        return fallback
