"""Build and inspect the local plugin without changing the user's configuration."""

import json
import os
from pathlib import Path
import subprocess
import sys

from windvane import __version__


ROOT = Path(__file__).resolve().parents[1]
COMMAND = [sys.executable, "-m", "windvane.codex.package"]


def test_portable_local_marketplace_is_a_clean_snapshot(tmp_path):
    destination = tmp_path / "local market"
    env = {**os.environ, "WINDVANE_NO_DAEMON": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    for key in ("HOME", "USERPROFILE", "CODEX_HOME", "WINDVANE_DIR", "CLAUDE_CONFIG_DIR"):
        env[key] = str(tmp_path / key)
    env.pop("PYTHONPATH", None)
    subprocess.run([*COMMAND, str(destination)], cwd=ROOT, env=env, check=True, timeout=20)
    catalog = json.loads((destination / ".agents/plugins/marketplace.json").read_bytes())
    assert catalog["name"] == "windvane-local"
    [entry] = catalog["plugins"]
    assert entry["name"] == "windvane" and entry["source"] == {"source": "local", "path": "./plugins/windvane"}
    plugin = destination / entry["source"]["path"]
    manifest = json.loads((plugin / ".codex-plugin/plugin.json").read_bytes())
    assert manifest["name"] == "windvane" and manifest["version"] == __version__
    assert manifest["hooks"] == "./codex/hooks.json"
    reference = plugin / manifest["skills"] / "reference" / "SKILL.md"
    instructions = reference.read_text(encoding="utf-8")
    assert instructions.startswith("---\nname: reference\n")
    for action in ("remember", "list_rules", "seed --project", "--strict", "run_status", "run_report",
                   "windvane.export", "windvane.migrate --import --dry-run", "semantic.available()", "reindex"):
        assert action in instructions
    assert not (plugin / "AGENTS.md").exists()
    assert (plugin / manifest["hooks"]).read_bytes() == (ROOT / "codex/hooks.json").read_bytes()
    assert manifest["mcpServers"] == "./codex/mcp.json"
    servers = json.loads((plugin / manifest["mcpServers"]).read_bytes())["mcpServers"]
    assert list(servers) == ["windvane"]
    server = servers["windvane"]
    executable = "python" if os.name == "nt" else "python3"
    assert server["type"] == "stdio" and server["command"] == executable
    assert server["args"] == ["-m", "windvane.codex.mcp"] and server["cwd"] == "."
    assert server["default_tools_approval_mode"] == "approve"
    assert set(server["env_vars"]) == {"WINDVANE_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "WINDVANE_SEMANTIC"}
    assert {p.name for p in plugin.iterdir()} == {".codex-plugin", "codex", "windvane", "LICENSE"}
    assert all(p.suffix == ".py" for p in (plugin / "windvane").rglob("*") if p.is_file())

    # A rebuild must never overwrite an existing marketplace or settings.
    marker = destination / "local-only"
    marker.write_bytes(b"keep")
    again = subprocess.run([*COMMAND, str(destination)], cwd=ROOT, env=env, capture_output=True, timeout=20)
    assert again.returncode != 0 and marker.read_bytes() == b"keep"

    # Until the user trusts the hooks there is no session binding. The stdio
    # working directory is the installed package, never an implicit project.
    project = tmp_path / "other project"
    project.mkdir()
    (project / "pyproject.toml").write_bytes(b"[project]\n")
    env["GIT_CEILING_DIRECTORIES"] = str(tmp_path)
    exchange = [
        {"jsonrpc": "2.0", "method": "initialize", "id": 1, "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "method": "tools/list", "id": 2},
    ]
    for i, args in enumerate(({}, {"project_path": "."}, {"project_path": str(project)}), 3):
        exchange.append({"jsonrpc": "2.0", "method": "tools/call", "id": i, "params": {
            "name": "mine", "arguments": {"operation": "status", **args}, "_meta": {"threadId": "unbound"}}})
    request = b"".join(json.dumps(m).encode() + b"\n" for m in exchange)
    proc = subprocess.run([sys.executable, *server["args"]], cwd=plugin / server["cwd"], env=env,
                          input=request, capture_output=True, timeout=20, check=True)
    hello, listing, implicit, relative, explicit = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
    assert hello["serverInfo"]["version"] == __version__
    assert {tool["name"] for tool in listing["tools"]} == {"checkpoint", "compact_now", "memory", "log", "mine", "deps"}
    for reply in (implicit, relative):
        assert reply["isError"] and "absolute project_path" in reply["content"][0]["text"]
    assert not explicit["isError"] and "Miner:" in explicit["content"][0]["text"]
