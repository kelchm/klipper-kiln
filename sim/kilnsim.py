"""The kiln on this computer: `mise run sim`, then open http://127.0.0.1:7190/

Klipper's real host code runs the real module, panel and recorder with a simulated kiln, up to 100
times as fast as real time. If the computer can't keep up, simulated time slows down. It never
skips. Any use of the knob or the front button drops it to normal speed for 10 s.

/            the front panel, with the web page beside it and buttons to break things
/kiln/       the web page, unmodified, with live records under /kiln/records/
/websocket   what the web page needs of Moonraker
/sim/api/    the same for scripts: see `Handler`
"""

import argparse
import gc
import json
import logging
import mimetypes
import re
import shutil
import signal
import struct
import tempfile
import threading
import time
import zlib
from collections import deque
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sim import vsim
from sim.moonraker import Bridge, Gone, Klippy, WebSocket, tell_of_shutdown
from sim.plant import KILNS

webhooks: Any = import_module("webhooks")

HERE, ROOT = Path(__file__).parent, Path(__file__).parents[1]
NORMAL_S = 10.0  # at normal speed after a key
DOWN_S = 8.0  # from a crash until systemd has started klippy again
CLICK_S, HOLD_S = 0.12, 1.2
MOST_SPEED = 1000.0
UPDATE_S = 0.25  # how often klippy sends the status, in real time
THERMOCOUPLE = ("ok", "open", "zero", "frozen", "silent")


class Clock:
    """Simulated time as a line through one moment, with the speed as its slope"""

    def __init__(self, world: vsim.World, speed: float) -> None:
        self.world, self.speed = world, speed
        self.anchor()

    def anchor(self) -> None:
        self.line = self.world.now, time.monotonic(), self.speed

    def simulated(self) -> float:
        then, real, speed = self.line
        return then + (time.monotonic() - real) * speed

    def real(self, simulated: float) -> float:
        then, real, speed = self.line
        return real + (simulated - then) / speed


class Simulator:
    def __init__(self, options: argparse.Namespace) -> None:
        self.folder: Path = options.data
        self.records: Path = options.records or self.folder / "records"
        programs: Path = options.programs or self.folder / "programs"
        self.folder.mkdir(parents=True, exist_ok=True)
        if not programs.exists():
            shutil.copytree(ROOT / "programs", programs)
        self.world = vsim.World(options.temp, options.kiln)
        self.world.boot = f"sim-{time.time_ns()}"
        self.world.epoch = time.time() - self.world.now
        self.wanted_speed: float = options.speed
        self.clock = Clock(self.world, options.speed)
        webhooks.SUBSCRIPTION_REFRESH_TIME = UPDATE_S * options.speed
        self.normal_until = 0.0
        self.pressed: set[str] = set()
        self.knob_free = 0.0
        self.kill_when: str | None = None
        self.down_s = DOWN_S
        self.stopping = False
        self.requests: deque[Callable[[], None]] = deque()  # for klippy's thread
        # Short, because the path of a socket has to be
        self.sockets = Path(tempfile.mkdtemp(prefix="kilnsim", dir="/tmp"))
        self.socket = str(self.sockets / "klippy")
        config = vsim.write_config(
            self.folder,
            panel=True,
            programs=programs.resolve(),
            records=self.records.resolve(),
            fault=self.folder.resolve() / "fault.json",
        )
        log = str(self.folder / "klippy.log")
        self.args = vsim.start_args(config, apiserver=self.socket, log_file=log)

    # ---- klippy's thread

    def run(self) -> None:
        """What systemd does"""
        try:
            while not self.stopping:
                self.set_speed()
                why, _ = vsim.life(self.world, self.args, self.attend, Reactor)
                gc.collect()
                if why == "killed":
                    self.world.note("klippy: killed")
                    self.pause(self.down_s)
                    self.args = vsim.start_args(
                        Path(self.args["config_file"]),
                        apiserver=self.socket,
                        log_file=self.args["log_file"],
                    )
                else:
                    self.args["start_reason"] = why
                    self.pause(1.0)
        finally:
            shutil.rmtree(self.sockets, ignore_errors=True)

    def attend(self, k: vsim.Session) -> None:
        tell_of_shutdown(k.printer)
        k.wait(1e12)

    def pause(self, seconds: float) -> None:
        """The kiln and the boards go on without klippy"""
        until = self.world.now + seconds
        while self.world.now < until and not self.stopping:
            self.step()
            time.sleep(0.01)
            self.world.advance(min(until, max(self.world.now, self.clock.simulated())))

    def step(self) -> None:
        """Does what the web server asked for, between two moves of klippy"""
        while self.requests:
            self.requests.popleft()()
        self.set_speed()
        printer = self.world.printer
        if printer is None or printer.run_result is not None:
            return
        if self.stopping:
            printer.request_exit("exit")
        elif self.kill_when in ("any", "on" if self.world.ssr else "off"):
            self.kill_when = None
            vsim.crash(self.world)
            printer.request_exit("killed")

    def set_speed(self) -> None:
        normal = self.pressed or time.monotonic() < self.normal_until
        speed = min(1.0, self.wanted_speed) if normal else self.wanted_speed
        if speed == self.clock.speed:
            return
        self.clock.speed = speed
        self.clock.anchor()
        webhooks.SUBSCRIPTION_REFRESH_TIME = UPDATE_S * speed
        printer = self.world.printer
        if printer:  # or the next update could be 25 s away
            query = printer.lookup_object("webhooks").get_callback("objects/query").__self__
            if query.query_timer:
                self.world.reactor.update_timer(query.query_timer, self.world.reactor.NOW)

    # ---- the panel's knob and button

    def key(self, key: str, down: bool | None = None) -> None:
        """`cw`, `ccw`, `knob` or `front`. `down`: only press, or only let go"""
        self.normal_until = time.monotonic() + NORMAL_S
        self.set_speed()
        board = self.world.boards.get("menu")
        if board is None:
            return
        now, pins = self.world.now, vsim.Panel.PINS
        if key in ("cw", "ccw"):
            first, second = pins[key], pins["ccw" if key == "cw" else "cw"]
            self.knob_free = max(self.knob_free, now)
            for pin, level in ((first, 0), (second, 0), (first, 1), (second, 1)):
                self.knob_free += 0.01
                self._set_pin(self.knob_free, pin, level)
            return
        if down is None:
            self._set_pin(now, pins[key], 0)
            self._set_pin(now + CLICK_S, pins[key], 1)
            return
        (self.pressed.add if down else self.pressed.discard)(key)
        board.set_pin(pins[key], int(not down))

    def hold(self, seconds: float) -> None:
        self.normal_until = time.monotonic() + max(NORMAL_S, seconds)
        self.set_speed()
        pin = vsim.Panel.PINS["knob"]
        self._set_pin(self.world.now, pin, 0)
        self._set_pin(self.world.now + seconds, pin, 1)

    def _set_pin(self, t: float, pin: str, level: int) -> None:
        self.world.at(t, lambda: self.world.boards["menu"].set_pin(pin, level))

    # ---- any thread

    def do(self, request: Callable[[], None]) -> None:
        """In klippy's thread, and waits until it is done"""
        done = threading.Event()

        def run() -> None:
            try:
                request()
            finally:
                done.set()

        self.requests.append(run)
        done.wait(5)

    def state(self) -> dict[str, Any]:
        world = self.world
        printer, menu = world.printer, world.boards.get("menu")
        glass = menu.panel if menu else vsim.Panel()
        kiln = printer.lookup_object("kiln", None) if printer else None
        normal = max(0.0, self.normal_until - time.monotonic())
        return {
            "simulated_s": round(world.now, 2),
            "speed": self.clock.speed,
            "wanted_speed": self.wanted_speed,
            "normal_for_s": round(normal, 1) if self.clock.speed != self.wanted_speed else 0,
            "klipper": printer.get_state_message()[1] if printer else "offline",
            "contactor": world.contactor,
            "ssr": world.ssr,
            "temp_c": round(world.plant.thermocouple, 1),
            "heatsink_c": round(world.plant.heatsink, 1),
            "thermocouple": world.tc,
            "element": world.plant.supply,
            "heatsink_forced_c": world.heatsink,
            "kill_when": self.kill_when,
            "lcd": b"".join(glass.pages).hex(),  # 8 pages of 128 columns, lowest bit on top
            "leds": list(glass.leds),
            "notes": list(glass.notes)[-12:],
            "log": world.log[-12:],
            "status": kiln.status if kiln else None,
        }


class Pace(vsim.Poll):
    """Moves simulated time on no faster than the clock allows, and lets klippy's sockets in"""

    simulator: Simulator

    def poll(self, ms: float) -> Any:
        simulator, world = self.simulator, self.simulator.world
        simulator.step()
        vsim.wait_for_card(world)
        if world.reactor._async_queue.qsize():
            return self.real.poll(0)
        clock = simulator.clock
        want = min(world.now + max(ms * 0.001, 1e-5), max(world.now, world.next_event))
        early = clock.real(want) - time.monotonic()
        if early < -0.25:
            clock.anchor()  # this computer is too slow: carry on from here
        files = self.real.poll(min(early, 0.05) * 1000 if early > 0.0005 else 0)
        if early > 0.0005:
            want = min(want, max(world.now, clock.simulated()))
        world.advance(want)
        return files


class Reactor(vsim.Reactor):
    poll_class = Pace


# ---- the web server


def png(pages: list[bytearray], scale: int = 4) -> bytes:
    """The LCD as it looks: dark on light"""
    rows = bytearray()
    for y in range(64):
        ink = [pages[y >> 3][x] >> (y & 7) & 1 for x in range(128)]
        rows += (b"\0" + bytes(0x18 if dot else 0xD0 for dot in ink for _ in range(scale))) * scale

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    head = struct.pack(">IIBBBBB", 128 * scale, 64 * scale, 8, 0, 0, 0, 0)
    parts = chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + parts


class Handler(BaseHTTPRequestHandler):
    """
    GET  /sim/api/state     everything at once, with the module's own status
    GET  /sim/api/lcd.png   what is on the glass
    POST /sim/api/speed     {"speed": 100}
    POST /sim/api/key       {"key": "cw" | "ccw" | "knob" | "front", "down": true | false}
                            without `down` it is a short press. {"key": "hold"} presses long enough
                            to confirm, or for {"seconds": 3}
    POST /sim/api/break     {"thermocouple": "open" | "ok" | "zero" | "frozen" | "silent",
                             "element": 0.5, "heatsink_c": 95 | null}, any of them
    POST /sim/api/kill      {"ssr": "on" | "off" | "any", "down_s": 8}: kill -9 klippy, as soon as
                            the SSR is as asked. It is started again after `down_s`
    POST /sim/api/command   {"name": "start", "params": {"program": "bisque_06"}}
    """

    simulator: Simulator
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def answer(self, body: bytes, kind: str = "application/json", status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def file(self, folder: Path, name: str) -> None:
        path = folder / name
        if not re.fullmatch(r"[\w-][\w.-]*", name) or not path.is_file():
            if name.endswith(".notes.json"):  # most firings have none, and that is not an error
                self.nothing()
            else:
                self.answer(b'{"error": "not found"}', status=404)
            return
        kind = "application/jsonl" if name.endswith(".jsonl") else mimetypes.guess_type(name)[0]
        self.answer(path.read_bytes(), kind or "application/octet-stream")

    def nothing(self) -> None:
        self.send_response(204)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

    def do_GET(self) -> None:
        path, simulator = urlsplit(self.path).path, self.simulator
        if path == "/websocket":
            self.websocket()
        elif path in ("/", "/panel", "/panel/"):
            self.file(HERE, "panel.html")
        elif path == "/kiln":
            self.send_response(301)
            self.send_header("Location", "/kiln/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path.startswith("/kiln/records/"):
            self.file(simulator.records, path.removeprefix("/kiln/records/"))
        elif path.startswith("/kiln/"):
            self.file(ROOT / "web", path.removeprefix("/kiln/") or "index.html")
        elif path == "/favicon.ico":
            self.nothing()
        elif path == "/sim/api/state":
            self.answer(json.dumps(simulator.state()).encode())
        elif path == "/sim/api/lcd.png":
            menu = simulator.world.boards.get("menu")
            self.answer(png((menu.panel if menu else vsim.Panel()).pages), "image/png")
        else:
            self.answer(b'{"error": "not found"}', status=404)

    def do_POST(self) -> None:
        what = urlsplit(self.path).path.removeprefix("/sim/api/")
        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            given = json.loads(raw or b"{}")
            action = {
                "speed": self.speed,
                "key": self.key,
                "break": self.break_,
                "kill": self.kill,
                "command": self.command_,
            }.get(what)
            if action is None:
                self.answer(b'{"error": "not found"}', status=404)
                return
            reply = action(given)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            self.answer(json.dumps({"error": repr(e)}).encode(), status=400)
        except Gone:
            self.answer(b'{"error": "klippy is not running"}', status=503)
        else:
            self.answer(json.dumps(reply or {"ok": True}).encode())

    def speed(self, given: dict[str, Any]) -> None:
        speed = float(given["speed"])
        if not 0.1 <= speed <= MOST_SPEED:
            raise ValueError(f"speed must be 0.1 to {MOST_SPEED:.0f}")
        self.simulator.wanted_speed = speed

    def key(self, given: dict[str, Any]) -> None:
        simulator, key, down = self.simulator, given["key"], given.get("down")
        if key == "hold":
            seconds = float(given.get("seconds", HOLD_S))
            simulator.do(lambda: simulator.hold(seconds))
        elif key in vsim.Panel.PINS:
            simulator.do(lambda: simulator.key(key, down))
        else:
            raise ValueError("no such key")

    def break_(self, given: dict[str, Any]) -> None:
        world = self.simulator.world
        kind = given.get("thermocouple", world.tc)
        element = float(given.get("element", world.plant.supply))
        heatsink = given.get("heatsink_c", world.heatsink)
        heatsink = None if heatsink is None else float(heatsink)
        if kind not in THERMOCOUPLE or not 0 <= element <= 1:
            raise ValueError("thermocouple or element")

        def change() -> None:
            world.tc, world.plant.supply, world.heatsink = kind, element, heatsink

        self.simulator.do(change)

    def kill(self, given: dict[str, Any]) -> None:
        when, down_s = given.get("ssr", "any"), float(given.get("down_s", DOWN_S))
        if when not in ("on", "off", "any"):
            raise ValueError("ssr must be on, off or any")
        self.simulator.down_s, self.simulator.kill_when = down_s, when

    def command_(self, given: dict[str, Any]) -> dict[str, Any]:
        klippy = Klippy(self.simulator.socket)
        try:
            reply = klippy.call("kiln/" + given["name"], **given.get("params", {}))
        finally:
            klippy.close()
        found: dict[str, Any] = reply.get("result", reply)
        return found

    def websocket(self) -> None:
        self.close_connection = True
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self.answer(b'{"error": "only for a WebSocket"}', status=400)
            return
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", WebSocket.accept(key))
        self.end_headers()
        self.wfile.flush()
        browser = WebSocket(self.connection)
        Bridge(browser, self.simulator.socket, lambda t: self.simulator.clock.real(t)).run()


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, simulator: Simulator) -> None:
        handler = type("Handler", (Handler,), {"simulator": simulator})
        super().__init__(("127.0.0.1", port), handler)


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="mise run sim --", description=__doc__.split("\n")[0])
    parser.add_argument("--port", type=int, default=7190)
    parser.add_argument("--speed", type=float, default=10.0, help="times real time (10)")
    default = ROOT / ".cache/sim"
    parser.add_argument("--data", type=Path, default=default, help="everything it writes")
    parser.add_argument("--programs", type=Path, help="a folder of program files (a copy of ours)")
    parser.add_argument("--records", type=Path, help="the folder for records")
    parser.add_argument("--kiln", choices=KILNS, default="strong")
    parser.add_argument("--temp", type=float, default=22.0, help="how hot it is at first, in °C")
    parser.add_argument("--fresh", action="store_true", help="keep nothing, and start with nothing")
    options = parser.parse_args(argv)
    if not 0.1 <= options.speed <= MOST_SPEED:
        parser.error(f"--speed must be 0.1 to {MOST_SPEED:.0f}")
    return options


def main() -> None:
    options = parse()
    fresh = tempfile.TemporaryDirectory(prefix="kilnsim-data") if options.fresh else None
    if fresh:
        options.data = Path(fresh.name)
    options.data.mkdir(parents=True, exist_ok=True)
    log = logging.FileHandler(options.data / "klippy.log", mode="w")
    log.addFilter(lambda record: not str(record.msg).startswith("Stats "))
    logging.basicConfig(level=logging.INFO, handlers=[log])
    simulator = Simulator(options)
    Pace.simulator = simulator

    def stop(*args: Any) -> None:
        simulator.stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    with Server(options.port, simulator) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(
            f"Kiln simulator: http://127.0.0.1:{server.server_port}/  (Ctrl-C stops it)", flush=True
        )
        print(f"Programs, records and klippy.log are in {options.data}", flush=True)
        simulator.run()
        server.shutdown()
    if fresh:
        fresh.cleanup()


if __name__ == "__main__":
    main()
