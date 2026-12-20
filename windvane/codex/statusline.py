"""Optional MCP status line for the Codex terminal."""

import json
from pathlib import Path
import sys

from windvane import __version__
from windvane.codex.limits import effective_limit
from windvane.codex.usage import pressure_band
from windvane.tools import _repo_root

_URI = "ui://windvane/meter"
_MARKS = {
    "clear": ("", "status-usage"),
    "early": (" · early mark", "accent"),
    "headsup": (" · heads-up", "yellow"),
    "checkpoint": (" · last call", "red"),
}
_TOOL = {
    "name": "meter",
    "description": "Show the windvane context meter in the Codex terminal.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "_meta": {"openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": _URI}]}},
}


def _object(parent: dict, key: str) -> dict:
    value = parent.get(key)
    return value if isinstance(value, dict) else {}


def _line(label: str, color: str) -> dict:
    return {"type": "row", "props": {"gap": 1, "rowGap": 0, "wrap": "wrap"},
            "children": [{"type": "text", "props": {"color": color}, "children": [label]}]}


def _cwd(thread: dict) -> str:
    # The provider can serve several threads. Its launch directory can be
    # the plugin itself, so take the workspace only from the host snapshot.
    cwd = _object(thread, "workspace").get("cwd")
    if not isinstance(cwd, str) or "\0" in cwd or cwd.replace("\\", "/").startswith("//"):
        return ""
    path = Path(cwd)
    return cwd if path.is_absolute() and path.is_dir() else ""


def _meter(thread: dict) -> dict:
    from windvane.codex.status import meter_details

    cwd = _cwd(thread)
    project = _repo_root(cwd) if cwd else ""
    extra = meter_details(thread, project)
    suffix = f" · {extra}" if extra else ""
    # Codex supplies i64 counts. Totals span earlier turns, and the host's
    # percentage discounts an initial allowance that windvane counts.
    context = _object(_object(thread, "usage"), "context")
    used, window = context.get("used_tokens"), context.get("context_window_size")
    if type(used) is not int or type(window) is not int or not 0 < used <= window < 2**63:
        return _line("windvane · context unknown" + suffix, "status-metadata")
    blocks = 10 * used // window
    bar = "█" * blocks + "░" * (10 - blocks)
    label = f"windvane {bar} {used / window:.1%} · {used:,} / {window:,}"
    mark, color = _MARKS[pressure_band(used, window, project, limit=effective_limit(window, cwd))]
    return _line(label + mark + suffix, color)


def _error(code: int, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


def _request(method: str, params: dict) -> dict:
    if method == "initialize":
        result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}, "resources": {}},
                  "serverInfo": {"name": "windvane-status", "version": __version__}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [_TOOL]}
    elif method == "tools/call":
        if params.get("name") != "meter" or params.get("arguments", {}) != {}:
            return _error(-32602, "Expected meter with no arguments")
        result = {"content": [{"type": "text", "text": f"The terminal meter is available at {_URI}."}]}
    elif method == "resources/list":
        result = {"resources": [{"name": "meter", "uri": _URI, "mimeType": "application/json"}]}
    elif method == "resources/templates/list":
        result = {"resourceTemplates": []}
    elif method == "resources/read":
        if params.get("uri") != _URI:
            return _error(-32002, "Resource not found")
        state = _object(_object(params, "_meta"), "com.openai/codex-statusline-state")
        result = {"contents": [{"uri": _URI, "mimeType": "application/json",
                                "text": json.dumps(_meter(_object(state, "thread")))}]}
    else:
        return _error(-32601, "Method not found")
    return {"result": result}


def _response(line: bytes) -> dict | None:
    reply = {"jsonrpc": "2.0", "id": None}
    try:
        request = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return reply | _error(-32700, "Parse error")
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)):
        return reply | _error(-32600, "Invalid request")
    if "id" not in request:
        return None
    if type(request["id"]) not in (str, int):
        return reply | _error(-32600, "Invalid request ID")
    reply["id"] = request["id"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return reply | _error(-32602, "Expected object parameters")
    try:
        return reply | _request(request["method"], params)
    except Exception:
        # A provider snapshot can include private account details.
        return reply | _error(-32603, "Internal error")


def serve(source, sink) -> None:
    for line in source:
        reply = _response(line)
        if reply is not None:
            sink.write(json.dumps(reply).encode("ascii") + b"\n")
            sink.flush()


if __name__ == "__main__":
    serve(sys.stdin.buffer, sys.stdout.buffer)
