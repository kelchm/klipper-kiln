import json
import shutil
import socket
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from urllib.request import urlopen

import pytest

from sim.moonraker import WebSocket
from tests.web.mock_server import ROOT, Server

HERE = Path(__file__).parent


@pytest.fixture
def mock() -> Iterator[Server]:
    with Server() as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def test_static_and_rpc(mock: Server) -> None:
    base = f"http://127.0.0.1:{mock.server_port}"
    with urlopen(base + "/kiln/?state=idle") as reply:
        assert reply.read() == (ROOT / "web/index.html").read_bytes()
    with urlopen(base + "/kiln/records/index.json") as reply:
        assert json.load(reply)["records"][0]["id"] == 4
    with urlopen(base + "/kiln/records/0042.notes.json") as reply:
        assert reply.status == 204
        assert "Content-Length" not in reply.headers
    subprocess.run(["node", str(HERE / "rpc.mjs"), base], check=True, timeout=15)


def masked(first: int, payload: bytes) -> bytes:
    """A short frame, as a browser sends it"""
    mask = b"\x11\x22\x33\x44"
    body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes([first, 0x80 | len(payload)]) + mask + body


@pytest.mark.parametrize("split", [0, 7])
def test_ping_between_fragments(split: int) -> None:
    text = b'{"id": 1, "method": "server.info"}'
    ping, pong = masked(0x89, b"hi"), b"\x8a\x02hi"
    ours, browser = socket.socketpair()
    with ours, browser:
        ours.settimeout(5)
        browser.settimeout(5)
        server = WebSocket(ours)
        browser.sendall(masked(0x01, text[:split]) + ping + masked(0x80, text[split:]))
        assert server.receive() == json.loads(text)
        assert browser.recv(100) == pong
        browser.sendall(ping)
        assert server.receive() is None
        assert browser.recv(100) == pong


def test_modules() -> None:
    subprocess.run(
        ["node", "--test", *map(str, sorted(HERE.glob("*.test.mjs")))], check=True, timeout=30
    )


def test_browser(mock: Server, tmp_path: Path) -> None:
    chrome = next(
        (
            path
            for binary in [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "google-chrome",
                "chromium",
                "chromium-browser",
            ]
            if (path := shutil.which(binary))
        ),
        None,
    )
    if not chrome:
        pytest.skip("No local Chrome")
    subprocess.run(
        [
            "node",
            str(HERE / "smoke.mjs"),
            chrome,
            str(tmp_path),
            f"http://127.0.0.1:{mock.server_port}",
        ],
        check=True,
        timeout=75,
    )
    calls = mock.demo.calls
    starts = [req["params"] for req in calls if req["method"] == "printer.kiln.start"]
    assert starts == [
        dict(
            program="glaze_6_slow_cool",
            segment=2,
            rev=3,
            digest="e50d2ecf6f293395",
            expect_change=52000,
        )
    ]
    assert [req["params"] for req in calls if req["method"] == "printer.kiln.abort"] == [{}]
    assert any(req["method"] == "printer.kiln.set_clock" for req in calls)

    holds = [
        req["params"]["delta_s"] for req in calls if req["method"] == "printer.kiln.adjust_hold"
    ]
    assert holds == [300, 600]  # the second reply was dropped
    assert [r["params"] for r in calls if r["method"] == "printer.kiln.manual"] == [
        {"target_c": 93.33, "hold_s": 14400, "expect_change": 52000}
    ]
