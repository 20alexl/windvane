"""Protocol tests use synthetic messages and a fresh home for every session."""

from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys

import pytest

from windvane.codex import mcp
from windvane.tools import OPERATIONS, TOOLS


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        for key in ("WINDVANE_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "HOME", "USERPROFILE"):
            patch.setenv(key, str(tmp_path / key))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.delenv("WINDVANE_RESULT_BUDGET", raising=False)
        root = tmp_path / "sample project"
        root.mkdir()
        (root / "pyproject.toml").write_bytes(b"[project]\n")
        patch.chdir(root)
        yield root


def rpc(method, params=None, ident=0):
    msg = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if ident is not None:
        msg["id"] = ident
    return msg


def handshake():
    return [
        rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                           "clientInfo": {"name": "test", "version": "1"}}),
        rpc("notifications/initialized", ident=None),
    ]


def call(name, args, thread="root"):
    return rpc("tools/call", {"name": name, "arguments": args, "_meta": {"threadId": thread}}, name)


def encode(messages):
    return b"".join(json.dumps(msg).encode() + b"\n" for msg in messages)


def test_discovery_before_initialize_allows_the_standard_handshake():
    # Codex probes discovery before falling back to initialize.
    probe = rpc("server/discover", {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}, "probe")
    source = BytesIO(encode([probe, *handshake(), rpc("tools/list", ident="list")]))
    sink = BytesIO()
    mcp.serve(source, sink)
    discovery, initialized, catalog = map(json.loads, sink.getvalue().splitlines())
    assert discovery["id"] == "probe" and discovery["error"]["code"] == -32601
    assert initialized["result"]["protocolVersion"] == "2025-11-25"
    assert len(catalog["result"]["tools"]) == 6


def test_catalog_and_framing(monkeypatch):
    def unexpected(_):
        pytest.fail("Catalog or notification dispatched a tool")

    monkeypatch.setattr(mcp, "dispatch", unexpected)
    source = BytesIO(b"{\n\xff\n" + encode([
        [], rpc("tools/list"), *handshake(), rpc("ping", ident="check"),
        rpc("notifications/cancelled", ident=None), rpc("tools/call", {"name": "compact_now"}, None),
        rpc("tools/list", ident=4), rpc("unknown"), call("unknown", {}), call("log", 1),
    ]))
    sink = BytesIO()
    mcp.serve(source, sink)
    replies = [json.loads(line) for line in sink.getvalue().splitlines()]
    assert [r["error"]["code"] for r in replies[:4]] == [-32700, -32700, -32600, -32002]
    assert replies[4]["result"]["capabilities"] == {"tools": {}}
    assert replies[4]["result"]["protocolVersion"] == "2025-11-25"
    assert replies[5] == {"jsonrpc": "2.0", "id": "check", "result": {}}
    catalog = replies[6]["result"]["tools"]
    assert replies[6]["id"] == 4
    assert [spec["name"] for spec in catalog] == list(TOOLS)
    for spec in catalog:
        name, schema = spec["name"], spec["inputSchema"]
        assert schema["type"] == "object" and not schema["additionalProperties"]
        assert "project_path" in schema["properties"]
        operations = schema["properties"].get("operation", {}).get("enum", [])
        assert operations == list(OPERATIONS[name])
        assert schema.get("required", []) == ([] if name in ("checkpoint", "compact_now") else ["operation"])
    assert [r["error"]["code"] for r in replies[7:]] == [-32601, -32602, -32602]


def test_bad_input_and_tool_errors_do_not_run_another_call(monkeypatch):
    server = mcp.Server()
    for msg in handshake():
        server.handle(msg)
    calls = []

    def failed(request):
        calls.append(request)
        return {"text": "Save failed. token=" + "x" * 32, "isError": True}

    monkeypatch.setattr(mcp, "dispatch", failed)
    for msg in (call("checkpoint", {"index": False}), call("checkpoint", {"pending_steps": [1]}),
                call("checkpoint", {"task_id": "../other"}), call("memory", {}),
                call("memory", {"operation": "forget", "env": {}}), call("log", {"operation": "other"}),
                call("checkpoint", {"session_id": "other"}), call("compact_now", {}, None)):
        assert server.handle(msg)["result"]["isError"]
    assert calls == []
    result = server.handle(call("compact_now", {}))["result"]
    assert result["isError"] and len(calls) == 1
    assert result["content"] == [{"type": "text", "text": "Save failed. token=[redacted]"}]


def test_output_redacted_before_budget(monkeypatch):
    monkeypatch.setenv("WINDVANE_RESULT_BUDGET", "40")
    result = mcp._result("secret=" + "x" * 90 + " " * 90 + "end")
    text = result["content"][0]["text"]
    assert text.startswith("secret=[redacted]") and text.endswith("end")
    assert "trimmed" in text and "xxx" not in text


def test_real_stdio_fallback_all_six_tools(project, monkeypatch):
    # The server runs outside the engine directory, just as a CLI project does.
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    (project / "sample.py").write_bytes(b"def example():\n    pass\n")
    messages = [
        *handshake(), call("memory", {"operation": "remember", "content": "Use the local cache for café data."}),
        call("memory", {"operation": "recall"}),
        call("log", {"operation": "decision", "decision": "Keep the cache", "reason": "Avoid extra reads"}),
        call("checkpoint", {"task_description": "Check the cache", "pending_steps": ["Measure"]}),
        call("checkpoint", {"operation": "restore"}),
        call("compact_now", {}), call("mine", {"operation": "status"}),
        call("deps", {"operation": "map", "file_path": "sample.py"}),
    ]
    proc = subprocess.run([sys.executable, "-m", "windvane.codex.mcp"], input=encode(messages),
                          capture_output=True, check=True, timeout=60)
    responses = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [r["id"] for r in responses] == [0, "memory", "memory", "log", "checkpoint",
                                             "checkpoint", "compact_now", "mine", "deps"]
    results = [r["result"] for r in responses[1:]]
    assert not any(r["isError"] for r in results), results
    texts = [r["content"][0]["text"] for r in results]
    assert "café" in texts[1] and "Keep the cache" in texts[2]
    assert "task_id: task_" in texts[3] and "Check the cache" in texts[4]
    assert "Banked" in texts[5] and "/compact" in texts[5] and "scheduled" not in texts[5]
    assert "Miner:" in texts[6] and "sample.py" in texts[7]
