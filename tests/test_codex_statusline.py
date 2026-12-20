"""Exercise the optional terminal provider through its stdio entry point."""

import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.fixture
def exchange(tmp_path, monkeypatch):
    def run(*requests):
        messages = [
            {"jsonrpc": "2.0", "method": "server/discover", "id": "probe"},
            {"jsonrpc": "2.0", "method": "initialize", "id": "init",
             "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ]
        data = b"".join(json.dumps(m).encode() + b"\n" for m in messages)
        ids = ["probe", "init"]
        for i, request in enumerate(requests):
            if isinstance(request, bytes):
                ids.append(None)
                data += request + b"\n"
            else:
                method, params = request
                ids.append(i)
                msg = {"jsonrpc": "2.0", "id": i, "method": method, "params": params}
                data += json.dumps(msg).encode() + b"\n"
        proc = subprocess.run([sys.executable, "-m", "windvane.codex.statusline"], input=data,
                              capture_output=True, check=True, timeout=15, cwd=tmp_path)
        assert proc.stderr == b""
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        assert [reply["id"] for reply in replies] == ids
        assert replies[0]["error"]["code"] == -32601
        assert replies[1]["result"]["capabilities"] == {"tools": {}, "resources": {}}
        return replies[2:]

    with monkeypatch.context() as patch:
        for key in ("HOME", "USERPROFILE", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "WINDVANE_DIR"):
            patch.setenv(key, str(tmp_path / key))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
        for key in ("EARLY_COMPACTION", "HEADSUP_PERCENT", "LAST_CALL_PERCENT", "OUTPUT_RESERVE"):
            patch.delenv("WINDVANE_" + key, raising=False)
        yield run


def test_codex_discovers_a_single_meter_resource(exchange):
    catalog, resources = exchange(("tools/list", {}), ("resources/list", {}))
    tool, = catalog["result"]["tools"]
    assert tool["name"] == "meter"
    assert tool["inputSchema"]["properties"] == {}
    entry, = tool["_meta"]["openai/ui"]["entrypoints"]
    assert entry == {"type": "statusline", "resourceUri": "ui://windvane/meter"}
    resource, = resources["result"]["resources"]
    assert resource["uri"] == entry["resourceUri"]
    assert resource["mimeType"] == "application/json"


def read(used, window=95_000, cwd=None):
    context = {"context_window_size": window, "used_tokens": used, "used_percentage": 34}
    thread = {"usage": {"context": context, "total": {"total_input_tokens": 999_999}},
              "workspace": {"cwd": cwd}, "name": "private title"}
    state = {"thread": thread, "account": {"workspace": {"headline": "private account"}}}
    return "resources/read", {"uri": "ui://windvane/meter",
                              "_meta": {"com.openai/codex-statusline-state": state}}


def rendered(reply):
    content, = reply["result"]["contents"]
    assert content["mimeType"] == "application/json"
    assert content["uri"] == "ui://windvane/meter"
    tree = json.loads(content["text"])
    assert tree["type"] == "row" and "props" in tree
    return " ".join(node["children"][0] for node in tree["children"])


def test_meter_tracks_each_context_pair_without_disclosing_account_or_cumulative_totals(exchange):
    replies = exchange(read(40_000), read(23_000))
    assert "private" not in json.dumps(replies) and "999" not in json.dumps(replies)
    first, second = map(rendered, replies)
    assert "42.1%" in first and "40,000 / 95,000" in first and "████░░░░░░" in first
    assert "24.2%" in second and "23,000 / 95,000" in second


def test_reset_invalid_context_and_missing_metadata_clear_the_meter_until_a_good_pair(exchange):
    plain = {"uri": "ui://windvane/meter"}
    replies = exchange(read(40_000), read(None), read(5, 0), read(95_001), read(True),
                       read("100"), read(-1), read(1, 10**70),
                       ("resources/read", plain), ("resources/read", {**plain, "_meta": []}),
                       read(20_000, 100_000))
    first, *missing, last = map(rendered, replies)
    assert "42.1%" in first
    assert set(missing) == {"windvane · context unknown"}
    assert "20.0%" in last


def test_meter_matches_project_marks_and_drops_them_when_the_workspace_changes(tmp_path, exchange):
    root = tmp_path / "sample"
    settings = root / ".windvane"
    settings.mkdir(parents=True)
    (settings / "config.json").write_bytes(b'{"early_compaction":"40%"}')
    (root / "pyproject.toml").write_bytes(b"[project]\n")
    sub = root / "src"
    sub.mkdir()
    # A 95K effective window implies a 90K limit. The 32K reserve
    # and 10K margin leave 48K for the last call.
    samples = [read(n, cwd=str(sub)) for n in (35_999, 36_000, 43_250, 48_000)]
    before, early, headsup, last, fresh = map(rendered, exchange(*samples, read(38_000)))
    assert "early mark" not in before
    assert early.endswith("early mark")
    assert headsup.endswith("heads-up")
    assert last.endswith("last call")
    assert "early mark" not in fresh


def test_meter_uses_the_effective_limit_for_marks_and_the_reported_window_for_fill(tmp_path, exchange):
    home = tmp_path / "CODEX_HOME"
    home.mkdir(exist_ok=True)
    (home / "config.toml").write_bytes(b"model_auto_compact_token_limit = 450000\n")
    first, last = map(rendered, exchange(read(374_250, 475_000), read(398_000, 475_000)))
    assert "78.8%" in first and first.endswith("heads-up")
    assert "83.8%" in last and last.endswith("last call")
    (home / "config.toml").write_bytes(b"model_auto_compact_token_limit = 400000\n")
    assert rendered(exchange(read(374_250, 475_000))[0]).endswith("last call")


def test_provider_supports_read_only_discovery_and_rejects_other_tools_and_resources(exchange):
    ping, templates, info, action, unknown = exchange(
        ("ping", {}), ("resources/templates/list", {}),
        ("tools/call", {"name": "meter", "arguments": {}}),
        ("tools/call", {"name": "compact_now"}),
        ("resources/read", {"uri": "ui://windvane/other"}),
    )
    assert ping["result"] == {}
    assert templates["result"]["resourceTemplates"] == []
    assert "ui://windvane/meter" in info["result"]["content"][0]["text"]
    assert action["error"]["code"] == -32602
    assert unknown["error"]["code"] == -32002


def test_invalid_frames_cannot_leak_request_data_or_break_the_next_read(exchange):
    replies = exchange(b"{", b"\xff", b"[]",
                       b'{"jsonrpc":"2.0","id":{"private":"invalid"},"method":"ping"}',
                       ("resources/read", 7), read(40_000))
    assert [r["error"]["code"] for r in replies[:-1]] == [-32700, -32700, -32600, -32600, -32602]
    assert "private" not in json.dumps(replies)
    assert "42.1%" in rendered(replies[-1])
