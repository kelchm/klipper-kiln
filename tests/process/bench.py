"""klippy.py as its own process, and two boards: Klipper's compiled microcontroller code, joined by
a small, quick kiln that they share. Time is real. Talks to klippy over its API socket, as
Moonraker does."""

import json
import mmap
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parents[2]
KLIPPER = Path(os.environ.get("KLIPPER_DIR", ROOT / ".cache/klipper"))
BOARD = ROOT / ".cache/sil/klipper_sil"

# sim/sil/kiln_plant.h
WHOLE = ["ssr", "coil", "ssr_changes", "coil_changes", "tc_mode", "ssr_welded", "heatsink_adc"]
REAL = ["temp", "ambient", "power", "mass", "loss", "tc_last", "tc_noise", "tc_bias"]
REAL += ["t_last", "mains_on_s", "ssr_off_at", "coil_open_at"]
SIZE = 32 + 8 * len(REAL)
FIELDS = {name: ("i", 4 * i) for i, name in enumerate(WHOLE)}
FIELDS |= {name: ("d", 32 + 8 * i) for i, name in enumerate(REAL)}
OK, OPEN, RESET, WIRE = 0, 2, 3, 4


class Bench:
    def __init__(self) -> None:
        # Klipper takes a serial port with this name for a pseudo-terminal
        self.folder = Path(tempfile.mkdtemp(prefix="klipper_host_", dir="/tmp"))
        shutil.copytree(ROOT / "programs", self.folder / "programs")
        shared = self.folder / "plant"
        shared.write_bytes(bytes(SIZE))
        with shared.open("r+b") as f:
            self.shared = mmap.mmap(f.fileno(), SIZE)
        start = {"heatsink_adc": 3911, "temp": 25.0, "ambient": 25.0, "power": 3550.0}
        for name, value in {**start, "mass": 400.0, "loss": 12.0, "tc_noise": 0.06}.items():
            self[name] = value
        self.boards = {name: self.board(name) for name in ("expander", "host")}
        self.klippy: subprocess.Popen[bytes] | None = None
        self.socket: socket.socket | None = None
        self.received = b""
        self._write_config()

    def board(self, name: str) -> "subprocess.Popen[bytes]":
        owns_kiln = "1" if name == "expander" else "0"
        args: list[Path | str] = [BOARD, self.folder / name, self.folder / "plant", owns_kiln]
        return subprocess.Popen(args, stderr=subprocess.DEVNULL)

    def _write_config(self) -> None:
        text = (ROOT / "sim/sim.cfg").read_text()
        text = text[: text.index("# PANEL")].replace("[mcu menu]\nserial: menu\n", "")
        for name in self.boards:
            text = text.replace(f"serial: {name}\n", f"serial: {self.folder / name}\n")
        for name in ("programs", "records", "fault"):
            text = text.replace(f"@{name.upper()}@", str(self.folder / name))
        text = text.replace("[kiln]\n", "[kiln]\nrecover_delay: 5\n")
        (self.folder / "printer.cfg").write_text(text)

    # ---- the kiln

    def __getitem__(self, name: str) -> Any:
        kind, at = FIELDS[name]
        return struct.unpack_from(kind, self.shared, at)[0]

    def __setitem__(self, name: str, value: float) -> None:
        kind, at = FIELDS[name]
        struct.pack_into(kind, self.shared, at, value)

    # ---- klippy

    def start(self, wait: bool = True) -> None:
        args: list[Path | str] = [KLIPPER / "klippy/klippy.py", self.folder / "printer.cfg"]
        args += ["-I", self.folder / "tty", "-a", self.folder / "sock"]
        self.klippy = subprocess.Popen(
            [sys.executable, *args, "-l", self.folder / "klippy.log"], stderr=subprocess.DEVNULL
        )
        if wait:
            self.until(lambda: self.state == "ready" and self.status()["sensor"]["valid"], 30)

    def kill(self) -> None:
        assert self.klippy
        self.klippy.send_signal(signal.SIGKILL)
        self.klippy.wait()
        self._hang_up()

    def _hang_up(self) -> None:
        if self.socket:
            self.socket.close()
        self.socket, self.received = None, b""

    def request(self, method: str, **params: Any) -> Any:
        for last_try in (False, True):
            try:
                return self._request(method, params)
            except OSError:
                self._hang_up()
                if last_try:
                    raise
        return None

    def _request(self, method: str, params: dict[str, Any]) -> Any:
        if self.socket is None:
            self.socket = socket.socket(socket.AF_UNIX)
            self.socket.settimeout(5)
            self.socket.connect(str(self.folder / "sock"))
        request = {"id": 1, "method": method, "params": params}
        self.socket.sendall(json.dumps(request).encode() + b"\x03")
        while b"\x03" not in self.received:
            block = self.socket.recv(65536)
            if not block:
                raise OSError("klippy closed the connection")
            self.received += block
        raw, self.received = self.received.split(b"\x03", 1)
        reply = json.loads(raw)
        if "error" in reply:
            raise RuntimeError(reply["error"]["message"])
        return reply["result"]

    def send(self, method: str, **params: Any) -> socket.socket:
        """On a connection of its own, without waiting for the reply"""
        other = socket.socket(socket.AF_UNIX)
        other.connect(str(self.folder / "sock"))
        other.sendall(json.dumps({"id": 2, "method": method, "params": params}).encode() + b"\x03")
        return other

    @property
    def state(self) -> str:
        """Klipper's own"""
        try:
            return str(self.request("info")["state"])
        except OSError:
            return "offline"

    def status(self, name: str = "kiln") -> dict[str, Any]:
        found: dict[str, Any] = self.request("objects/query", objects={name: None})["status"][name]
        return found

    def ok(self, name: str, **params: Any) -> None:
        reply = self.request("kiln/" + name, **params)
        assert reply["ok"], reply

    def gcode(self, script: str) -> None:
        self.request("gcode/script", script=script)

    # ---- waiting

    def until(self, done: Callable[[], Any], limit_s: float) -> float:
        """How long it took"""
        began = time.monotonic()
        while not done():
            if time.monotonic() - began > limit_s:
                raise AssertionError(f"still waiting after {limit_s} s. {self.why()}")
            time.sleep(0.02)
        return time.monotonic() - began

    def why(self) -> str:
        try:
            status = {k: self.status()[k] for k in ("state", "fault", "sensor", "interrupted")}
        except (OSError, RuntimeError, KeyError) as e:
            status = {"status": repr(e)}
        kiln = {k: self[k] for k in ("temp", "ssr", "coil", "tc_mode")}
        return f"klippy {self.state}, {status}, {kiln}"

    def opens(self, limit_s: float) -> float:
        return self.until(lambda: not self["coil"], limit_s)

    @property
    def lead(self) -> float:
        """How long the heat had been off when the contactor opened, by the board's own clock"""
        return float(self["coil_open_at"] - self["ssr_off_at"])

    def heat(self, to: float = 60.0, target: float = 300.0) -> None:
        self.ok("manual", target_c=target)
        self.until(lambda: self["temp"] >= to and self["ssr"] and self["coil"], 40)

    def record(self, rid: int = 1) -> list[Any]:
        lines = (self.folder / f"records/{rid:04d}.jsonl").read_text().splitlines()
        return [json.loads(line) for line in lines]

    def close(self) -> None:
        self._hang_up()
        for process in (self.klippy, *self.boards.values()):
            if process and process.poll() is None:
                process.kill()
                process.wait()
        self.shared.close()
        shutil.rmtree(self.folder)
