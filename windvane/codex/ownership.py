"""Inspect one thread on a running local Codex server without attaching to it."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading


def _executable() -> Path:
    # An implicit Windows current-directory search could run a project file.
    cwd = Path.cwd().resolve()
    for entry in os.get_exec_path():
        directory = Path(entry)
        if not directory.is_absolute() or directory.resolve() == cwd:
            continue
        exe = directory / ("codex.exe" if os.name == "nt" else "codex")
        if exe.is_file() and os.access(exe, os.X_OK):
            return exe
        if os.name == "nt" and (directory / "codex.cmd").is_file():
            # Use npm's native binary so the socket path never goes through cmd.
            scope = directory / "node_modules/@openai"
            package = scope / "codex"
            for arch, target in (("x64", "x86_64"), ("arm64", "aarch64")):
                name = f"codex-win32-{arch}"
                for root in (package / "node_modules/@openai" / name, scope / name, package):
                    exe = root / "vendor" / f"{target}-pc-windows-msvc" / "bin/codex.exe"
                    if exe.is_file():
                        return exe
    raise FileNotFoundError


def _upgrade(reader, writer) -> None:
    # The proxy forwards a WebSocket handshake over its standard streams.
    nonce = base64.b64encode(os.urandom(16))
    writer.write(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\n"
                 b"Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
                 b"Sec-WebSocket-Key: " + nonce + b"\r\n\r\n")
    writer.flush()
    if reader.readline(1024).split()[:2] != [b"HTTP/1.1", b"101"]:
        raise ValueError
    headers = {}
    for _ in range(32):
        line = reader.readline(4096)
        if line == b"\r\n":
            break
        key, value = line.split(b":", 1)
        headers[key.lower()] = value.strip()
    else:
        raise ValueError
    digest = hashlib.sha1(nonce + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11", usedforsecurity=False)
    if headers.get(b"sec-websocket-accept") != base64.b64encode(digest.digest()):
        raise ValueError


def _send(writer, payload: bytes, opcode: int = 1) -> None:
    size = len(payload)
    if size > 65535:
        raise ValueError
    header = bytes([128 + size]) if size < 126 else b"\xfe" + size.to_bytes(2, "big")
    mask = os.urandom(4)
    writer.write(bytes([128 + opcode]) + header + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(payload)))
    writer.flush()


def _receive(reader, writer) -> dict:
    raw = bytearray()
    expected = 1  # Text first, then zero or more continuation frames.
    while True:
        header, size = reader.read(2)
        if size >= 128:
            raise ValueError
        if header in (137, 138) and size <= 125:
            payload = reader.read(size)
            if header == 137:
                _send(writer, payload, opcode=10)
            continue
        if header & 127 != expected:
            raise ValueError
        if size >= 126:
            size = int.from_bytes(reader.read(2 if size == 126 else 8), "big")
        if len(raw) + size > 1 << 20:
            raise ValueError
        part = reader.read(size)
        if len(part) != size:
            raise ValueError
        raw.extend(part)
        if header & 128:
            break
        expected = 0
    reply = json.loads(raw)
    if not isinstance(reply, dict):
        raise ValueError
    return reply


def _inspect(reader, writer, thread_id: str) -> str:
    _upgrade(reader, writer)

    def request(ident, method, params):
        _send(writer, json.dumps({"id": ident, "method": method, "params": params}).encode())
        while True:
            reply = _receive(reader, writer)
            if "method" in reply:
                continue
            if reply.get("id") != ident or "error" in reply or not isinstance(reply.get("result"), dict):
                raise ValueError
            return reply["result"]

    request(1, "initialize", {"clientInfo": {"name": "windvane", "version": "1"}})
    _send(writer, b'{"method":"initialized"}')
    cursor = None
    seen = set()
    for ident in range(2, 130):
        page = request(ident, "thread/loaded/list", {"limit": 100, "cursor": cursor})
        ids = page.get("data")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            break
        if thread_id in ids:
            result = request(ident + 1, "thread/read", {"threadId": thread_id, "includeTurns": False})
            thread = result.get("thread")
            if not isinstance(thread, dict) or thread.get("id") != thread_id:
                break
            status = thread.get("status")
            if isinstance(status, dict) and status.get("type") in ("idle", "active"):
                return status["type"]
            break
        cursor = page.get("nextCursor")
        if cursor is None:
            return "notLoaded"
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024 or cursor in seen:
            break
        seen.add(cursor)
    return "unknown"


def check(thread_id: str, sock: str | None = None) -> str:
    """Report a snapshot on this server only. The observation reserves no turn."""
    if not isinstance(thread_id, str) or not 1 <= len(thread_id) <= 256 or not thread_id.strip():
        return "unknown"
    try:
        command = [_executable(), "app-server", "proxy"]
        if sock is not None:
            command.extend(["--sock", sock])
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ) as proxy:
            # Bound the full exchange, including stalled reads and shutdown.
            deadline = threading.Timer(4, proxy.kill)
            deadline.start()
            try:
                try:
                    return _inspect(proxy.stdout, proxy.stdin, thread_id)
                finally:
                    proxy.stdin.close()
                    proxy.wait()
            finally:
                deadline.cancel()
    except (OSError, ValueError, RuntimeError):
        pass
    return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("thread_id")
    parser.add_argument("--sock", help="Local Codex control socket")
    args = parser.parse_args()
    status = check(args.thread_id, args.sock)
    print(json.dumps({"status": status}, separators=(",", ":")))
    return 1 if status == "unknown" else 0


if __name__ == "__main__":
    raise SystemExit(main())
