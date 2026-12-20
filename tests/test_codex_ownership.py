"""The owner probe reports only what the selected Codex server can confirm."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from windvane.codex.ownership import check


THREAD = "00000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        for key in ("HOME", "USERPROFILE", "WINDVANE_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            patch.setenv(key, str(tmp_path / key))
        patch.setenv("WINDVANE_NO_DAEMON", "1")
        patch.setenv("PATH", str(tmp_path / "bin"))
        yield tmp_path


def test_cli_without_a_proxy_reports_unknown_without_diagnostics():
    run = subprocess.run(
        [sys.executable, "-m", "windvane.codex.ownership", THREAD],
        capture_output=True, timeout=10, cwd=Path(__file__).resolve().parents[1],
    )
    assert run.stdout.strip() == b'{"status":"unknown"}'
    assert not run.stderr and run.returncode == 1


# An external peer so the real pipes, random mask and handshake stay in play.
_PROXY = r"""
import base64, hashlib, json, pathlib, sys

source, sink = sys.stdin.buffer, sys.stdout.buffer
log = pathlib.Path(sys.argv[1])
replies = iter(json.loads(sys.argv[2]))
headers = {}
assert source.readline() == b"GET / HTTP/1.1\r\n"
while (line := source.readline().strip()):
    key, value = line.split(b":", 1)
    headers[key.lower()] = value.strip()
nonce = headers[b"sec-websocket-key"]
digest = hashlib.sha1(nonce + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11", usedforsecurity=False)
sink.write(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
           b"Sec-WebSocket-Accept: " + base64.b64encode(digest.digest()) + b"\r\n\r\n")
sink.flush()
while (header := source.read(2)):
    code, length = header
    assert code == 129 and length >= 128
    size = length & 127
    if size == 126:
        size = int.from_bytes(source.read(2), 'big')
    mask = source.read(4)
    req = json.loads(bytes(c ^ mask[i % 4] for i, c in enumerate(source.read(size))))
    with log.open("ab") as out:
        out.write(json.dumps(req).encode() + b"\n")
    if "id" in req:
        result = next(replies)
        raw = json.dumps({"id": req["id"], "result": result}).encode()
        if result.pop("fragment", False):
            sink.write(b"\x01\x02" + raw[:2] + b"\x89\x01!" + b"\x80" + bytes([len(raw)-2]) + raw[2:])
            sink.flush()
            source.read(7)  # Wait for the masked pong before closing the pipe.
            break
        size = bytes([len(raw)]) if len(raw) < 126 else b"\x7e" + len(raw).to_bytes(2, 'big')
        sink.write(b"\x81" + size + raw)
        sink.flush()
"""


@pytest.fixture
def probe(home, monkeypatch):
    bin_dir = home / "bin"
    bin_dir.mkdir()
    exe = bin_dir / ("codex.exe" if os.name == "nt" else "codex")
    exe.touch(mode=0o755)
    launch = subprocess.Popen
    log = home / "requests"

    def run(*pages, npm=False, thread=THREAD):
        selected = exe
        if npm:
            selected = (bin_dir / "node_modules/@openai/codex/node_modules/@openai"
                        / "codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe")
            selected.parent.mkdir(parents=True)
            exe.rename(bin_dir / "codex.cmd")
            selected.touch()

        def start(command, **options):
            assert list(map(str, command)) == [str(selected), "app-server", "proxy", "--sock", str(home / "a socket")]
            return launch([sys.executable, "-I", "-S", "-c", _PROXY, str(log), json.dumps([{}, *pages])], **options)

        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", start)
            result = check(thread, str(home / "a socket"))
        calls = [json.loads(row) for row in log.read_bytes().splitlines()] if log.exists() else []
        return result, calls

    return run


def test_unloaded_thread_never_reads_history_or_attaches(probe):
    result, calls = probe({"data": ["another"], "nextCursor": None})
    assert result == "notLoaded"
    assert [call["method"] for call in calls] == ["initialize", "initialized", "thread/loaded/list"]


@pytest.mark.parametrize("state", ["idle", "active"])
def test_reads_only_matching_loaded_thread_metadata_on_later_pages(probe, state):
    result, calls = probe(
        {"data": ["another"], "nextCursor": "more"},
        {"data": [THREAD], "nextCursor": None},
        {"thread": {"id": THREAD, "status": {"type": state}, "preview": "private " * 60}},
    )
    assert result == state
    assert [call["method"] for call in calls] == [
        "initialize", "initialized", "thread/loaded/list", "thread/loaded/list", "thread/read",
    ]
    assert calls[3]["params"]["cursor"] == "more"
    assert calls[4]["params"] == {"threadId": THREAD, "includeTurns": False}


@pytest.mark.skipif(os.name != "nt", reason="Windows npm executable layout")
def test_windows_npm_uses_the_binary_without_a_shell_wrapper(probe):
    assert probe({"data": [], "nextCursor": None}, npm=True)[0] == "notLoaded"


def test_fragmented_reply_with_an_interleaved_ping(probe):
    assert probe({"data": [], "nextCursor": None, "fragment": True})[0] == "notLoaded"


@pytest.mark.parametrize("thread", ["", "x" * 70000], ids=["empty", "oversize"])
def test_invalid_thread_never_opens_a_proxy(probe, thread):
    assert probe({"data": [], "nextCursor": None}, thread=thread) == ("unknown", [])


@pytest.mark.parametrize("metadata", [
    {"id": "other", "status": {"type": "idle"}},
    {"id": THREAD, "status": {"type": "notLoaded"}},
    {"id": THREAD, "status": {"type": "systemError"}},
    {"id": THREAD, "status": "idle"},
])
def test_unconfirmed_owner_never_reports_idle(probe, metadata):
    result, _ = probe({"data": [THREAD], "nextCursor": None}, {"thread": metadata})
    assert result == "unknown"


def test_repeated_page_never_reports_absence(probe):
    repeated = {"data": [], "nextCursor": "cycle"}
    result, calls = probe(repeated, repeated)
    assert result == "unknown"
    assert len(calls) == 4
