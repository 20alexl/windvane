"""Call the store's daemon first. Replay only a request known not to have run."""

import http.client
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

from windvane import __version__
from windvane.daemon import HOOK_HEADER, TOKEN_HEADER

_TIMEOUT = 60
_ENGINE = Path(__file__).resolve().parents[2]
_UNKNOWN = "The daemon did not confirm the call. It may have run. Check its effect before trying again."


def _answer(raw: bytes) -> dict:
    reply = json.loads(raw)
    if not (isinstance(reply, dict) and isinstance(reply.get("text"), str) and isinstance(reply.get("isError"), bool)):
        raise ValueError("Invalid tool reply.")
    return reply


def _daemon(request: dict) -> dict | None:
    store = Path(request["env"]["WINDVANE_DIR"])
    try:
        port = int((store / "daemon_port").read_text(encoding="ascii"))
        token = (store / "daemon_token").read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return None
    if not 0 < port < 65536 or not token or not token.isprintable():
        return None

    conn = http.client.HTTPConnection(str(IPv4Address(socket.INADDR_LOOPBACK)), port, timeout=_TIMEOUT)
    try:
        try:
            conn.connect()
        except OSError:
            return None
        # Pre-port daemons reject this envelope before dispatch. Their normal
        # tool route would save a checkpoint without its host label.
        wire = {"codex_tool": request["tool"], "env": request["env"], "arguments": request["arguments"]}
        conn.request("POST", "/tool", json.dumps(wire).encode("ascii"), {
            HOOK_HEADER: "1", TOKEN_HEADER: token, "Content-Type": "application/json",
            "X-Windvane-Version": __version__,
        })
        with conn.getresponse() as response:
            # The server also sends 400 for unexpected exceptions. Only
            # the explicit pre-dispatch rejection proves a legacy daemon.
            if response.status == 400 and json.loads(response.read()) == {"error": "body needs tool"}:
                return None
            if 401 <= response.status < 500 or response.status == 501:
                return None
            if response.status == 200:
                return _answer(response.read())
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        conn.close()
    return {"text": _UNKNOWN, "isError": True}


def _process(request: dict) -> dict:
    env = {**os.environ, **request["env"], "PYTHONIOENCODING": "utf-8"}
    try:
        done = subprocess.run(
            [sys.executable, "-m", "windvane.tools"], cwd=_ENGINE, env=env,
            input=json.dumps(request).encode("ascii"), capture_output=True, timeout=_TIMEOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        reply = _answer(done.stdout.strip().splitlines()[-1])
        if done.returncode:
            reply["isError"] = True
        return reply
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return {"text": "No confirmed response from windvane.tools. Check the result before retrying.", "isError": True}


def dispatch(request: dict) -> dict:
    reply = _daemon(request)
    return _process(request) if reply is None else reply
