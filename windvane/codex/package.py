"""Build a local Codex marketplace without writing to the user's configuration."""

import argparse
import json
import os
from pathlib import Path
import shlex
import sys

from windvane import __version__


ROOT = Path(__file__).resolve().parents[2]


def _server():
    config = json.loads((ROOT / "codex/mcp.json").read_bytes())
    server = config["mcpServers"]["windvane"]
    # The standalone package and printed config target the current platform.
    server["command"] = "python" if os.name == "nt" else "python3"
    server["args"] = ["-m", "windvane.codex.mcp"]
    return server


def _write(path: Path, data: dict):
    path.write_bytes((json.dumps(data, indent=2) + "\n").encode("utf-8"))


def build(destination: Path) -> None:
    """Copy only the engine, license and Codex declarations to a new directory."""
    if destination.is_relative_to(ROOT / "windvane"):
        raise ValueError("Choose a destination outside the Python package.")
    destination.mkdir(parents=True, exist_ok=False)
    market = destination / ".agents/plugins"
    market.mkdir(parents=True)
    plugin = destination / "plugins/windvane"
    (plugin / ".codex-plugin").mkdir(parents=True)
    (plugin / "codex").mkdir()
    manifest = json.loads((ROOT / ".codex-plugin/plugin.json").read_bytes())
    manifest["version"] = __version__
    _write(plugin / ".codex-plugin/plugin.json", manifest)
    _write(plugin / manifest["mcpServers"], {"mcpServers": {"windvane": _server()}})
    reference = ROOT / manifest["skills"] / "reference" / "SKILL.md"
    for source in [ROOT / "LICENSE", ROOT / manifest["hooks"], reference, *(ROOT / "windvane").rglob("*.py")]:
        if source.resolve() != source:
            raise ValueError(f"Unexpected link in package: {source.name}")
        target = plugin / source.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    # Only advertise a complete package.
    (market / "marketplace.json").write_bytes((ROOT / "codex/marketplace.json").read_bytes())


def manual_config() -> str:
    """Print an appendable config.toml fragment for a checkout that stays in place."""
    server = _server()
    server["cwd"] = ROOT.as_posix()
    script = (ROOT / "codex/run_hook.py").as_posix()
    quoted = "'" + script.replace("'", "''") + "'" if os.name == "nt" else shlex.quote(script)
    command = f"{server['command']} -I -S {quoted}"
    lines = ["# BEGIN windvane", "[mcp_servers.windvane]"]
    for key in ("command", "args", "cwd", "env_vars", "default_tools_approval_mode"):
        lines.append(f"{key} = {json.dumps(server[key], ensure_ascii=False)}")
    hooks = json.loads((ROOT / "codex/hooks.json").read_bytes())["hooks"]
    for event, groups in hooks.items():
        [group] = groups
        [action] = group["hooks"]
        lines.extend([
            "", f"[[hooks.{event}]]", f"[[hooks.{event}.hooks]]",
            'type = "command"', f"command = {json.dumps(command, ensure_ascii=False)}",
            f"timeout = {action['timeout']}",
        ])
    return "\n".join([*lines, "# END windvane", ""])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("destination", nargs="?", type=Path, help="new local marketplace directory")
    mode.add_argument("--manual", action="store_true", help="print manual config.toml settings")
    args = parser.parse_args()
    try:
        if args.manual:
            sys.stdout.buffer.write(manual_config().encode("utf-8"))
        else:
            build(args.destination.expanduser().resolve())
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
