"""Protocol tests use synthetic messages and a fresh home for every session."""

from datetime import datetime, timezone
from io import BytesIO
import json
import os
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
        if name == "compact_now":
            description = spec["description"]
            assert "automatically at its limit" in description and "/compact" in description
            assert "afterwards" not in description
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
    assert "Codex compacts automatically at its limit as work continues" in texts[5]
    assert "immediately" in texts[5] and "tokens away" not in texts[5]
    assert "/compact" not in texts[3]
    assert "Miner:" in texts[6] and "sample.py" in texts[7]


@pytest.mark.parametrize("window, used, expected", [
    (475_000, 362_500, "87,500 tokens"),
    (570_000, 362_500, "87,500 tokens"),  # The configured limit still wins when the native cap is higher.
    (475_000, 451_000, "0 tokens"),
    (475_000, 449_999, "1 token"),
])
def test_compact_now_reports_distance_to_the_native_limit_from_its_own_rollout(project, window, used, expected):
    from windvane.codex import hooks

    home = Path(os.environ["CODEX_HOME"])
    home.mkdir()
    (home / "config.toml").write_bytes(b"model_auto_compact_token_limit = 450000\n")
    rollout = project / "rollout.jsonl"
    now = datetime.now(timezone.utc).isoformat()
    usage = {"input_tokens": used - 100, "output_tokens": 100, "total_tokens": used}
    records = [
        {"type": "session_meta", "payload": {"id": "root", "cwd": str(project)}},
        {"type": "token_usage_record", "payload": {"thread_id": "root", "turn_id": "turn",
                                                   "model": "alpha", "usage": usage}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": usage, "model_context_window": window}}},
    ]
    rollout.write_bytes(b"".join(json.dumps(dict(row, timestamp=now)).encode() + b"\n" for row in records))
    hooks.handle(dict(hook_event_name="SessionStart", source="startup", session_id="root",
                      cwd=str(project), transcript_path=str(rollout), model="alpha"))
    server = mcp.Server()
    for packet in handshake():
        server.handle(packet)
    reply = server.handle(call("compact_now", {}))["result"]
    assert not reply["isError"]
    text = reply["content"][0]["text"]
    assert text.startswith("Banked the drafted checkpoint")
    assert f"about {expected} away" in text and text.count("/compact") == 1
    from windvane.codex.session import request_for
    from windvane.codex.transport import dispatch

    direct = dispatch(request_for("compact_now", {}, {"threadId": "root"}))
    assert not direct["isError"]
    assert direct["text"].endswith("To compact immediately, type /compact in Codex.")
    assert direct["text"] == text
    assert "at the end of the turn" not in text and "scheduled" not in text
    stale = "2020-01-01T00:00:00Z"
    rollout.write_bytes(b"".join(json.dumps(dict(row, timestamp=stale)).encode() + b"\n" for row in records))
    old = server.handle(call("compact_now", {}))["result"]
    assert not old["isError"]
    answer = old["content"][0]["text"]
    assert "Codex compacts automatically" in answer and "/compact" in answer and "away" not in answer
