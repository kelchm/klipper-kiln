"""The desktop simulator as a program, over HTTP. Its clock follows real time here."""

import json
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

import pytest

from .conftest import ROOT, Rig

HERE = Path(__file__).parent


class Simulator:
    def __init__(self, folder: Path) -> None:
        args = ["--port", "0", "--speed", "100", "--data", str(folder), "--temp", "70"]
        self.process = subprocess.Popen(
            [sys.executable, "-m", "sim.kilnsim", *args],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        assert self.process.stdout
        found = re.search(r"http://\S+(?=/ )", self.process.stdout.readline())
        assert found, self.process.stdout.read()
        self.base = found[0]
        self.until(lambda s: s["klipper"] == "ready" and s["status"]["actions"])

    def get(self, path: str) -> bytes:
        with urlopen(self.base + path, timeout=5) as reply:
            return bytes(reply.read())

    def post(self, what: str, **body: Any) -> Any:
        request = Request(f"{self.base}/sim/api/{what}", json.dumps(body).encode())
        with urlopen(request, timeout=8) as reply:
            return json.load(reply)

    def state(self) -> dict[str, Any]:
        found: dict[str, Any] = json.loads(self.get("/sim/api/state"))
        return found

    def until(self, done: Callable[[dict[str, Any]], Any], limit_s: float = 15) -> dict[str, Any]:
        end = time.monotonic() + limit_s
        while True:
            state = self.state()
            if done(state):
                return state
            assert time.monotonic() < end, state
            time.sleep(0.02)


@pytest.fixture
def simulator(rig: Rig, tmp_path: Path) -> Iterator[Simulator]:
    """`rig` is only here to skip this without Klipper"""
    simulator = Simulator(tmp_path / "sim")
    try:
        yield simulator
    finally:
        simulator.process.send_signal(signal.SIGTERM)
        try:
            code = simulator.process.wait(10)
        finally:
            simulator.process.kill()
            simulator.process.wait()
            assert simulator.process.stdout
            simulator.process.stdout.close()
    assert code == 0


def test_the_web_pages_own_code(simulator: Simulator) -> None:
    script = [str(HERE / "link.mjs"), simulator.base]
    subprocess.run(["node", *script], check=True, timeout=60)
    assert simulator.get("/kiln/") == (ROOT / "web/index.html").read_bytes()
    assert b"/kiln/" in simulator.get("/")
    with urlopen(simulator.base + "/kiln/records/0001.notes.json") as reply:
        assert reply.status == 204 and reply.headers.get("Content-Length") is None
        assert reply.headers["Cache-Control"] == "no-cache"


def test_every_shutdown_reaches_the_page(simulator: Simulator) -> None:
    """At 100 times real speed klippy is back in a tenth of a second"""
    script = [str(HERE / "shutdown.mjs"), simulator.base]
    subprocess.run(["node", *script], check=True, timeout=60)


def test_knob_faults_and_lcd(simulator: Simulator) -> None:
    before = simulator.get("/sim/api/lcd.png")
    simulator.post("key", key="knob")
    state = simulator.state()
    assert state["speed"] == 1 and state["wanted_speed"] == 100 and state["normal_for_s"] > 8
    time.sleep(1.2)
    simulator.post("key", key="knob")  # the first program
    time.sleep(1.2)
    simulator.post("key", key="hold")
    state = simulator.until(lambda s: s["status"]["state"] == "ramp" and s["contactor"], 5)
    assert simulator.get("/sim/api/lcd.png") != before
    assert state["leds"][0] > state["leds"][2]

    simulator.post("break", thermocouple="open")
    state = simulator.until(lambda s: s["status"]["fault"], 25)
    assert state["status"]["fault"]["code"] == "no_reading"
    simulator.until(lambda s: not s["contactor"], 2)
    simulator.post("break", thermocouple="ok", element=0.5)
    simulator.until(lambda s: s["status"]["sensor"]["valid"])
    assert simulator.post("command", name="clear_fault")["ok"]
    assert simulator.post("command", name="manual", params={"target_c": 200})["ok"]
    simulator.post("key", key="front")
    state = simulator.until(lambda s: s["status"]["ended_by"] == "panel", 3)
    assert state["element"] == 0.5
    simulator.until(lambda s: s["speed"] == 100, 12)  # after 10 s without a key
