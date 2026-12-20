"""Serve the six windvane tools over stdio with python -m windvane.codex.mcp."""

import json
import os
import sys

from windvane import __version__
from windvane.codex.schemas import CATALOG, validate
from windvane.codex.session import request_for
from windvane.codex.transport import dispatch
from windvane.privacy import redact

_PROTOCOL = "2025-11-25"
_DEFAULT_BUDGET = 60_000  # hooks/door.ts
_COMPACT = "To compact the conversation, type /compact in Codex."


def _result(text: str, error: bool = False) -> dict:
    text = redact(text)
    try:
        budget = int(os.environ.get("WINDVANE_RESULT_BUDGET", ""))
    except ValueError:
        budget = 0
    if budget <= 0:
        budget = _DEFAULT_BUDGET
    if len(text) > budget:
        head = budget * 3 // 4
        text = f"{text[:head]}\n[windvane trimmed {len(text) - budget} characters]\n{text[head - budget:]}"
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _call(name: str, args: dict, meta: dict) -> dict:
    try:
        validate(name, args)
        request = request_for(name, args, meta)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return _result("Cannot read the session or project. Check the windvane store and working directory.", True)
    except ValueError as exc:
        return _result(str(exc), True)
    reply = dispatch(request)
    result = _result(reply["text"], reply["isError"])
    if name == "compact_now" and not reply["isError"]:
        result["content"][0]["text"] += "\n" + _COMPACT
    return result


def _error(code: int, message: str, id_=None) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


class Server:
    def __init__(self):
        self.ready = False
        self.initialized = False

    def handle(self, msg) -> dict | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return _error(-32600, "Invalid request")
        method = msg["method"]
        params = msg.get("params", {})
        if "id" not in msg:
            if self.initialized and method == "notifications/initialized" and isinstance(params, dict):
                self.ready = True
            return None
        id_ = msg["id"]
        if type(id_) not in (int, str):
            return _error(-32600, "Invalid request ID")
        if not isinstance(params, dict):
            return _error(-32602, "Expected object parameters", id_)

        if method == "ping":
            result = {}
        elif method == "initialize":
            if self.initialized:
                return _error(-32600, "Already initialized", id_)
            if not isinstance(params.get("protocolVersion"), str):
                return _error(-32602, "Missing protocol version", id_)
            self.initialized = True
            result = {
                "protocolVersion": _PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "windvane", "version": __version__},
            }
        # Codex probes server/discover before initialization. Method not
        # found tells it to continue with the standard initialize handshake.
        elif not self.ready and method != "server/discover":
            return _error(-32002, "Initialize the server first", id_)
        elif method == "tools/list":
            result = {"tools": list(CATALOG.values())}
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments", {})
            meta = params.get("_meta", {})
            if not isinstance(name, str) or name not in CATALOG:
                return _error(-32602, "Unknown tool", id_)
            if not isinstance(args, dict) or not isinstance(meta, dict):
                return _error(-32602, "Expected object arguments and metadata", id_)
            result = _call(name, args, meta)
        else:
            return _error(-32601, "Method not found", id_)
        return {"jsonrpc": "2.0", "id": id_, "result": result}


def serve(source, sink) -> None:
    server = Server()
    for line in source:
        try:
            msg = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            reply = _error(-32700, "Parse error")
        else:
            try:
                reply = server.handle(msg)
            except Exception:
                reply = _error(-32603, "Internal error", msg.get("id") if isinstance(msg, dict) else None)
        if reply is not None:
            sink.write(json.dumps(reply).encode("ascii") + b"\n")
            sink.flush()


if __name__ == "__main__":
    serve(sys.stdin.buffer, sys.stdout.buffer)
