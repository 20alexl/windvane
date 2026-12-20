"""The repository is itself a Codex marketplace. No installed profile is used."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from windvane import __version__
from windvane.codex.ownership import _executable
from windvane.tools import TOOLS

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ".codex-plugin/plugin.json"
MARKET = ".agents/plugins/marketplace.json"


def test_direct_marketplace_version_and_commands():
    plugin = json.loads((ROOT / MANIFEST).read_bytes())
    assert plugin["version"] == __version__
    catalog = json.loads((ROOT / MARKET).read_bytes())
    [row] = catalog["plugins"]
    assert catalog["name"] == plugin["name"] == row["name"] == "windvane"
    assert row["source"] == {"source": "local", "path": "./"}
    assert row["category"] == "Productivity"
    assert row["policy"] == {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}
    for name in ("README.md", "docs/codex.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "codex plugin marketplace add ./windvane\ncodex plugin add windvane@windvane\n" in text


def _env(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CODEX_", "OPENAI_", "ANTHROPIC_"))}
    env.pop("PYTHONPATH", None)
    for key in ("HOME", "USERPROFILE", "WINDVANE_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        directory = tmp_path / key
        directory.mkdir()
        env[key] = str(directory)
    env.update(WINDVANE_NO_DAEMON="1", WINDVANE_LIVE_MINE="0", WINDVANE_SEMANTIC="0",
               PYTHONDONTWRITEBYTECODE="1")
    return env


def test_launcher_serves_the_six_tools(tmp_path):
    spec = json.loads((ROOT / "codex/mcp.json").read_bytes())["mcpServers"]["windvane"]
    assert spec["command"] == "./codex/run_mcp" and not spec.get("args") and spec["cwd"] == "."
    # As in Claude Code, the tools run without an approval prompt, so unattended runs can use them.
    assert spec["default_tools_approval_mode"] == "approve"
    runner = ROOT / spec["command"]
    if os.name == "nt":
        command = ["cmd.exe", "/d", "/c", str(runner.with_suffix(".cmd"))]
    else:
        # The remote runner packs a Windows tree without Git's execute bits.
        command = [str(runner)] if os.access(runner, os.X_OK) else ["sh", str(runner)]
    def rpc(method, ident, **params):
        return json.dumps(dict(jsonrpc="2.0", method=method, id=ident, params=params)) + "\n"
    data = rpc("initialize", 1, protocolVersion="2025-11-25", capabilities={}, clientInfo=dict(name="test", version="1"))
    data += '{"jsonrpc":"2.0","method":"notifications/initialized"}\n' + rpc("tools/list", 2)
    done = subprocess.run(command, cwd=ROOT, env=_env(tmp_path), check=True, timeout=15, input=data.encode(),
                          capture_output=True)
    answer = json.loads(done.stdout.splitlines()[-1])
    assert {t["name"] for t in answer["result"]["tools"]} == set(TOOLS)


def test_local_cli_install_and_update_a_private_copy(tmp_path):
    try:
        exe = _executable()
    except FileNotFoundError:
        pytest.skip("Codex CLI unavailable")
    env = _env(tmp_path)
    copy = tmp_path / "windvane"
    # Never copy a developer's working files, credentials or private notes.
    for name in (MARKET, MANIFEST, "codex/hooks.json", "codex/mcp.json", "codex/run_mcp", "codex/run_mcp.cmd",
                 "codex/skills/reference/SKILL.md", "LICENSE"):
        target = copy / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    shutil.copytree(ROOT / "windvane", copy / "windvane", ignore=shutil.ignore_patterns("__pycache__"))
    def cli(*args):
        return subprocess.run([exe, *args], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, check=True,
                              capture_output=True, timeout=15).stdout
    cli("plugin", "marketplace", "add", "./windvane")
    for version in (__version__, "99.0.0"):
        manifest = json.loads((copy / MANIFEST).read_bytes())
        manifest["version"] = version
        (copy / MANIFEST).write_bytes(json.dumps(manifest).encode())
        cli("plugin", "add", "windvane@windvane")
        servers = json.loads(cli("mcp", "list", "--json"))
        transport = next(s["transport"] for s in servers if s["name"] == "windvane")
        assert transport["command"] == "./codex/run_mcp"
        assert Path(transport["cwd"]).name == version
    cli("plugin", "remove", "windvane@windvane")
    cli("plugin", "marketplace", "remove", "windvane")
    assert not any(s["name"] == "windvane" for s in json.loads(cli("mcp", "list", "--json")))
