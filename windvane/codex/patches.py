"""Paths and completion signals carried by Codex apply_patch calls."""

import ntpath
import posixpath
import re


# Hunk lines carry a space, + or - even when their text starts with a header.
_HEADER = re.compile(r"^\*\*\* ((?:Add|Update|Delete) File|Move to): (.+)$", re.MULTILINE)


def patch_targets(command: str, cwd: str, item: dict | None = None) -> dict[str, str]:
    """Combine patch headers with a matched rollout item, including moved files."""
    names = [(m[2].strip(), m[1] in ("Add File", "Move to")) for m in _HEADER.finditer(command)]
    if item and item.get("type") == "FileChange":
        changes = item.get("changes")
        if isinstance(changes, dict):
            for name, change in changes.items():
                change = change if isinstance(change, dict) else {}
                names.append((name, change.get("type") == "add"))
                names.append((change.get("move_path"), True))

    # Edits can add or remove the target. Normalize without filesystem access.
    flavor = ntpath if ntpath.splitdrive(cwd)[0] else posixpath
    paths = {}
    for name, creates in names:
        if isinstance(name, str) and name and "\0" not in name:
            path = flavor.normpath(flavor.join(cwd, name))
            key = flavor.normcase(path)
            spelling, kind = paths.get(key, (path, "Edit"))
            paths[key] = (spelling, "Write" if creates else kind)
    return dict(paths.values())


def patch_outcome(item: dict, response: object) -> str:
    """Use the completed item's status and the patch response's first line only."""
    signals = set()
    if item and item.get("type") == "FileChange":
        if item.get("status") == "completed":
            signals.add("success")
        elif item.get("status") == "failed":
            signals.add("failure")
    if isinstance(response, str):
        code = re.match(r"Exit code: (0|-?[1-9][0-9]*)(?:\r?\n|\Z)", response)
        if code:
            signals.add("success" if code[1] == "0" else "failure")
    return signals.pop() if len(signals) == 1 else "unknown"
