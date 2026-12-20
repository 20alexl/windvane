"""Read native compaction settings without starting or attaching to Codex."""

import os
from pathlib import Path
import re

from windvane.paths import worktree_main

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None


_LIMIT = "model_auto_compact_token_limit"


def _settings(folder: Path) -> dict:
    try:
        with (folder / "config.toml").open("rb") as stream:
            if tomllib is not None:
                return tomllib.load(stream)
            # Before 3.11 there is no TOML reader in the standard library.
            # Recognize only a simple root integer before any table or
            # multiline value. Never infer project trust from partial TOML.
            for raw in stream:
                line = raw.decode("utf-8").strip()
                if line.startswith("[") or '"""' in line or "'''" in line:
                    break
                if match := re.fullmatch(_LIMIT + r"\s*=\s*([0-9](?:_?[0-9])*)\s*(?:#.*)?", line):
                    return {_LIMIT: int(match[1])}
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _root(cwd: Path, markers: list) -> Path:
    for folder in (cwd, *cwd.parents):
        for name in markers:
            if not isinstance(name, str) or not name or Path(name).name != name:
                continue
            marker = folder / name
            if name == ".git":
                if marker.is_file() or (marker / "HEAD").is_file():
                    return folder
            elif marker.exists():
                return folder
    return cwd


def _project_limit(home: Path, settings: dict, cwd: str):
    """Use only base-file trust decisions, from most to least specific.

    A project must never grant trust to itself or another config layer.
    """
    limit = settings.get(_LIMIT)
    projects = settings.get("projects")
    markers = settings.get("project_root_markers", [".git"])
    if not isinstance(projects, dict) or not isinstance(markers, list) or not Path(cwd).is_absolute():
        return limit

    def decision(folder: Path):
        entry = projects.get(str(folder))
        if entry is None and os.name == "nt":
            key = str(folder).lower()
            entry = next((projects[k] for k in sorted(projects) if k.lower() == key), None)
        return entry.get("trust_level") if isinstance(entry, dict) else None

    here = Path(cwd).resolve()
    root = _root(here, markers)
    inherited = decision(root)
    if inherited is None and (main := worktree_main(str(root))):
        inherited = decision(Path(main))
    # Search from the closest directory. This is a single scalar setting.
    for folder in (here, *here.parents):
        config_dir = folder / ".codex"
        if (decision(folder) or inherited) == "trusted" and config_dir.resolve() != home.resolve():
            layer = _settings(config_dir)
            if _LIMIT in layer:
                return layer[_LIMIT]
        if folder == root:
            break
    return limit


def effective_limit(window: int, cwd: str = "") -> int:
    """Total scope caps a configured limit at 90% of the raw context.

    The runtime reports the usable window, normally 95% of the raw one.
    Infer the cap from that observation even if the model changes.
    """
    native = max(1, window * 90 // 95)
    location = os.environ.get("CODEX_HOME", "").strip()
    home = Path(location).expanduser() if location else Path.home() / ".codex"
    settings = _settings(home)
    try:
        limit = _project_limit(home, settings, cwd)
    except (OSError, RuntimeError, ValueError):
        limit = settings.get(_LIMIT)
    return min(limit, native) if type(limit) is int and limit > 0 else native
