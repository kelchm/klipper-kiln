"""Klipper's own host code in simulated time, with simulated boards and the simulated kiln.

Everything in klippy/ is unmodified: reactor, config, g-code, heaters, MCU protocol, webhooks. Two
things are replaced from outside. The reactor's clock jumps to the next event instead of sleeping,
and `SerialReader` talks to `Board` below instead of a serial port. So the C serial queue and the
real firmware are not covered here. tests/process covers those.

Needs `mise run klipper`.
"""

import heapq
import importlib
import json
import logging
import math
import os
import random
import socket
import sys
import time
import warnings
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

from sim.plant import KILNS, Plant

HERE = Path(__file__).parent
ROOT = HERE.parent
KLIPPER = Path(os.environ.get("KLIPPER_DIR", ROOT / ".cache/klipper"))
CONFIG = HERE / "sim.cfg"
MOST_LIVES = 12
LATENCY_S = 0.002  # of a message that had to wait
POWERED_UP = bytes([0, 0x03, 0xFF] + [0] * 13)  # a MAX31856's registers
KILN_CS = "gpio8"  # its chip select in sim.cfg
EPOCH = 1_798_800_000.0  # the wall clock when simulated time is 0

if not (KLIPPER / "klippy/extras/kiln/__init__.py").is_file():
    raise ImportError(f"No Klipper with the kiln module in {KLIPPER}: run `mise run klipper`")
sys.path.insert(0, str(KLIPPER / "klippy"))
with warnings.catch_warnings():  # old escapes in Klipper's strings
    warnings.simplefilter("ignore")
    klippy: Any = importlib.import_module("klippy")
    reactor: Any = importlib.import_module("reactor")
    serialhdl: Any = importlib.import_module("serialhdl")
    records: Any = importlib.import_module("extras.kiln.records")

DICTIONARY = {name: (HERE / f"{name}.dict").read_bytes() for name in ("f042", "host")}
CLOCK_HZ: dict[str, int] = {
    name: json.loads(raw)["config"]["CLOCK_FREQ"] for name, raw in DICTIONARY.items()
}


class World:
    """What outlives Klipper: time, the kiln, the boards, and what is wrong with them"""

    def __init__(self, temp: float = 22.0, model: str = "strong") -> None:
        self.now = 1000.0
        self.plant = Plant(KILNS[model], temp)
        self.boards: dict[str, Board] = {}
        self.reactor: Any = None
        self.printer: Any = None
        self.crashed: Exception | None = None  # the first one that got out of Klipper's main loop
        self.boot = "boot-1"  # the Pi's boot id
        self.clock_src = "ntp"
        self.epoch = EPOCH
        self.wait_for_card = True  # hold simulated time while the real disk is busy
        # Thermocouple: ok, open, zero (loose data wire), frozen or silent
        self.tc = "ok"
        self.tc_offset = 0.0
        self.tc_last: float = temp
        self.heatsink: float | None = None  # instead of the plant's
        self.ssr = 0.0
        self.contactor = False
        self.ssr_off_at = self.opened_at = 0.0
        self.log: list[tuple[float, str]] = []
        self._events: list[tuple[float, int, Callable[[], None]]] = []
        self._serial = 0
        self._second, self._on_s, self._was_closed = self.now, 0.0, False
        self._random = random.Random(1)

    def note(self, text: str) -> None:
        self.log.append((self.now, text))

    def sent(self, board: "Board", p: dict[str, Any]) -> None:
        """Klipper has just sent this. It takes effect later. For whoever wants to know"""

    def times(self, text: str) -> list[float]:
        return [t for t, line in self.log if text in line]

    def at(self, t: float, do: Callable[[], None]) -> None:
        self._serial += 1
        heapq.heappush(self._events, (t, self._serial, do))

    @property
    def next_event(self) -> float:
        return self._events[0][0] if self._events else math.inf

    def advance(self, until: float) -> None:
        """Up to `until`, or to the first thing that Klipper's main thread has to look at"""
        while self._events and self._events[0][0] <= until:
            t, _, do = heapq.heappop(self._events)
            self._go(t)
            do()
            if self.reactor and not self.reactor._async_queue.empty():
                return
        self._go(until)

    def _go(self, t: float) -> None:
        """The kiln moves on in whole seconds, with the heat it got in each"""
        while t >= self._second + 1:
            self._heat(self._second + 1)
            self.plant.step(self._on_s, self._was_closed)
            self._second += 1
            self._on_s, self._was_closed = 0.0, self.contactor
        self._heat(max(t, self.now))

    def _heat(self, t: float) -> None:
        if self.contactor:
            self._on_s += (t - self.now) * self.ssr
            self._was_closed = True
        self.now = t

    def thermocouple(self) -> float:
        if self.tc != "frozen":
            noise = self._random.gauss(0, 0.04)
            self.tc_last = float(self.plant.thermocouple + self.tc_offset + noise)
        return self.tc_last

    def heatsink_adc(self) -> float:
        """0 to 1, as the thermistor and its 4.7 k pull-up give it"""
        temp = self.plant.heatsink if self.heatsink is None else self.heatsink
        ohm = 100_000 * math.exp(3950 * (1 / (temp + 273.15) - 1 / 298.15))
        return ohm / (ohm + 4700)


class Panel:
    """The Mini12864: LCD, LEDs, buzzer, knob and front button, from what is on its pins"""

    # A turn pulls both knob pins low, one just before the other. These name the first
    PINS: ClassVar = {"cw": "PA0", "ccw": "PA1", "knob": "PB1", "front": "PF0"}

    def __init__(self) -> None:
        self.pages = [bytearray(128) for _ in range(8)]
        self.page = self.column = 0
        self.data = False  # the A0 pin
        self.leds = bytearray(9)
        self.notes: deque[tuple[float, int]] = deque(maxlen=50)  # time, Hz or 0
        self.levels = dict.fromkeys(self.PINS.values(), 1)  # pulled up

    def spi(self, raw: bytes) -> None:
        for b in raw:
            if self.data:
                if self.column < 128:
                    self.pages[self.page][self.column] = b
                self.column += 1
            elif b & 0xF0 == 0xB0:
                self.page = b & 7
            elif b & 0xF0 == 0x10:
                self.column = (self.column & 0x0F) | (b & 0x0F) << 4
            elif b & 0xF0 == 0:
                self.column = (self.column & 0xF0) | b


class Board:
    """Behaves as basecmd.c, gpiocmds.c, thermocouple.c, adccmds.c, buttons.c and neopixel.c do.
    A command that isn't modelled is an error, unless it is in IGNORED."""

    IGNORED: ClassVar = {
        "allocate_oids",
        "buttons_ack",
        "config_analog_in",
        "config_buttons",
        "config_neopixel",
        "config_spi_without_cs",
        "spi_set_bus",
    }
    IN_SHUTDOWN: ClassVar = {
        "clear_shutdown",
        "config_reset",
        "emergency_stop",
        "get_clock",
        "get_config",
        "get_uptime",
        "identify",
        "reset",
    }

    def __init__(self, world: World, name: str) -> None:
        self.world, self.name = world, name
        self.hz = CLOCK_HZ["host" if name == "host" else "f042"]
        self.serial: Any = None
        self.registers = bytearray(POWERED_UP)  # the kiln's MAX31856
        self.others: dict[str, bytearray] = {}  # by chip select pin. These always read 25 °C
        self.panel = Panel()
        self.life = 0
        self.reset()

    def reset(self) -> None:
        self.life += 1  # drops everything that was scheduled
        self.started = self.world.now
        self.configured, self.crc = 0, 0
        self.stopped: str | None = None
        self.pins: dict[int, dict[str, Any]] = {}
        self.spi_pins: dict[int, str] = {}  # oid: chip select
        self.spi_of: dict[int, int] = {}  # a thermocouple's oid: its SPI oid
        self.thermocouples: dict[int, dict[str, Any]] = {}  # oid: the last query
        self.buttons: dict[int, str] = {}  # position: pin
        self.button_oid: int | None = None
        self.button_state = self.reports = 0
        self.sending: dict[Any, float] = {}  # when each command queue is free again
        self._outputs_off()

    def _outputs_off(self) -> None:
        for pin in self.pins.values():
            pin["queue"].clear()
            pin["ends"] = None
            self._write(pin, pin["default"])

    # ---- time and messages

    def clock(self) -> int:
        return int((self.world.now - self.started) * self.hz)

    def clock32(self, t: float) -> int:
        return int((t - self.started) * self.hz) & 0xFFFFFFFF

    def time_of(self, clock32: int) -> float:
        ahead = (clock32 - self.clock()) & 0xFFFFFFFF
        return self.world.now + (ahead - ((ahead & 0x80000000) << 1)) / self.hz

    def later(self, t: float, do: Callable[[], None]) -> None:
        life = self.life
        self.world.at(t, lambda: do() if life == self.life and not self.stopped else None)

    def respond(self, name: str, **params: Any) -> None:
        if self.serial is not None:
            self.serial.deliver(name, params)

    def receive(self, p: dict[str, Any], minclock: int, queue: Any) -> None:
        """Klipper's serial queue sends nothing before its `minclock`, and keeps each command
        queue in order. Then the message takes a while."""
        self.world.sent(self, p)
        now = self.world.now
        t = max(self.started + minclock / self.hz, self.sending.get(queue, 0.0))
        if t <= now:
            return self.command(p["#name"], p)
        self.sending[queue] = t
        self.later(t + LATENCY_S, lambda: self.command(p["#name"], p))
        return None

    def command(self, name: str, p: dict[str, Any]) -> None:
        if self.stopped and name not in self.IN_SHUTDOWN:
            self.respond("is_shutdown", static_string_id=self.stopped)
        elif name not in self.IGNORED:
            getattr(self, "do_" + name)(p)

    def shutdown(self, why: str) -> None:
        if self.stopped is None:
            self.stopped = why
            self.world.note(f"{self.name}: shutdown: {why}")
        self._outputs_off()
        self.respond("shutdown", clock=self.clock() & 0xFFFFFFFF, static_string_id=self.stopped)

    # ---- basecmd.c

    def do_get_config(self, p: dict[str, Any]) -> None:
        self.respond(
            "config",
            is_config=self.configured,
            crc=self.crc,
            is_shutdown=self.stopped is not None,
            move_count=512,
        )

    def do_finalize_config(self, p: dict[str, Any]) -> None:
        self.configured, self.crc = 1, p["crc"]

    def do_get_clock(self, p: dict[str, Any]) -> None:
        self.respond("clock", clock=self.clock() & 0xFFFFFFFF)

    def do_get_uptime(self, p: dict[str, Any]) -> None:
        clock = self.clock()
        self.respond("uptime", high=clock >> 32, clock=clock & 0xFFFFFFFF)

    def do_emergency_stop(self, p: dict[str, Any]) -> None:
        self.shutdown("Command request")

    def do_config_reset(self, p: dict[str, Any]) -> None:
        if self.stopped:
            self.do_reset(p)

    def do_reset(self, p: dict[str, Any]) -> None:
        self.world.note(f"{self.name}: reset")
        self._outputs_off()
        self.reset()

    # ---- gpiocmds.c

    def _write(self, pin: dict[str, Any], ticks: int) -> None:
        on = min(1.0, ticks / pin["cycle"] if pin["cycle"] else float(ticks))
        name, world = pin["pin"], self.world
        if self.name == "expander" and name == "PA0":
            if world.ssr and not on:
                world.ssr_off_at = world.now
            world.ssr = on
        elif self.name == "expander" and name == "PA1" and bool(on) != world.contactor:
            world.contactor = bool(on)
            if not on:
                world.opened_at = world.now
            world.note("contactor closed" if on else "contactor open")
        elif self.name == "menu" and name == "PF1":
            self.panel.notes.append((world.now, round(self.hz / pin["cycle"]) if on else 0))
        elif self.name == "menu" and name == "PA2":
            self.panel.data = bool(on)

    def do_config_digital_out(self, p: dict[str, Any]) -> None:
        self.pins[p["oid"]] = {
            "pin": p["pin"],
            "default": p["default_value"],
            "most": p["max_duration"] / self.hz,
            "cycle": 0,
            "queue": deque(),
            "ends": None,
        }

    def do_set_digital_out(self, p: dict[str, Any]) -> None:
        pass  # chip select and reset pins, before the config

    def do_set_digital_out_pwm_cycle(self, p: dict[str, Any]) -> None:
        pin = self.pins[p["oid"]]
        if pin["queue"]:
            return self.shutdown("Can not set soft pwm cycle ticks while updates pending")
        pin["cycle"] = p["cycle_ticks"]
        return None

    def do_queue_digital_out(self, p: dict[str, Any]) -> None:
        pin, t = self.pins[p["oid"]], self.time_of(p["clock"])
        if t < self.world.now:
            return self.shutdown("Timer too close")
        if pin["ends"] is not None and not pin["queue"] and t > pin["ends"]:
            return self.shutdown("Scheduled digital out event will exceed max_duration")
        pin["queue"].append((t, p["on_ticks"]))
        self.later(t, lambda: self._load(pin))
        return None

    def do_update_digital_out(self, p: dict[str, Any]) -> None:
        pin = self.pins[p["oid"]]
        if pin["queue"]:
            return self.shutdown("update_digital_out not valid with active queue")
        self._write(pin, p["value"])
        pin["ends"] = None
        return None

    def _load(self, pin: dict[str, Any]) -> None:
        if not pin["queue"]:
            return
        t, ticks = pin["queue"].popleft()
        self._write(pin, ticks)
        pin["ends"] = ends = t + pin["most"] if pin["most"] and ticks != pin["default"] else None
        if ends is not None:
            why = "Missed scheduling of next digital out event"
            self.later(ends, lambda: self.shutdown(why) if pin["ends"] == ends else None)

    # ---- spicmds.c, with a MAX31856 or an LCD at the other end

    def do_config_spi(self, p: dict[str, Any]) -> None:
        self.spi_pins[p["oid"]] = p["pin"]

    def _chip(self, spi_oid: int) -> bytearray:
        pin = self.spi_pins.get(spi_oid, KILN_CS)
        if pin == KILN_CS:
            return self.registers
        return self.others.setdefault(pin, bytearray(POWERED_UP))

    def do_spi_send(self, p: dict[str, Any]) -> None:
        raw = bytes(p["data"])
        if self.name == "menu":
            self.panel.spi(raw)
        elif raw[0] & 0x80:
            first = raw[0] & 0x0F
            self._chip(p["oid"])[first : first + len(raw) - 1] = raw[1:]

    def do_spi_transfer(self, p: dict[str, Any]) -> None:
        raw = bytes(p["data"])
        first = raw[0] & 0x0F
        chip = self._chip(p["oid"])
        found = bytes(chip[first : first + len(raw) - 1])
        if self.world.tc == "zero" and chip is self.registers:
            found = bytes(len(found))
        self.respond("spi_transfer_response", oid=p["oid"], response=b"\0" + found)

    def glitch(self) -> None:
        """A dip in its supply puts the thermocouple chip back to its defaults"""
        self.registers[:] = POWERED_UP

    # ---- thermocouple.c

    def do_config_thermocouple(self, p: dict[str, Any]) -> None:
        self.spi_of[p["oid"]] = p["spi_oid"]

    def do_query_thermocouple(self, p: dict[str, Any]) -> None:
        self.thermocouples[p["oid"]] = query = dict(p, bad=0)
        t = self.time_of(p["clock"])
        self.later(t, lambda: self._read(query, t))

    def _read(self, query: dict[str, Any], t: float) -> None:
        if query is not self.thermocouples[query["oid"]]:
            return
        world, soon = self.world, t + query["rest_ticks"] / self.hz
        self.later(soon, lambda: self._read(query, soon))
        chip = self._chip(self.spi_of[query["oid"]])
        tc = world.tc if chip is self.registers else "ok"
        if tc == "silent":
            return
        converting, detecting = chip[0] & 0x80, chip[0] & 0x30
        if converting:
            steps = round((world.thermocouple() if chip is self.registers else 25.0) * 128)
            chip[12:15] = ((steps << 5) & 0xFFFFFF).to_bytes(3)
        chip[15] = 1 if tc == "open" and detecting else 0
        value, fault = int.from_bytes(chip[12:15]), chip[15]
        if tc == "zero":
            value = fault = 0
        self.respond(
            "thermocouple_result",
            oid=query["oid"],
            value=value,
            next_clock=self.clock32(soon),
            fault=fault,
        )
        if fault or not query["min_value"] <= value <= query["max_value"]:
            query["bad"] += 1
            if query["bad"] >= query["max_invalid_count"]:
                self.shutdown("Thermocouple reader fault")
        else:
            query["bad"] = 0

    # ---- adccmds.c

    def do_query_analog_in(self, p: dict[str, Any]) -> None:
        t = self.time_of(p["clock"])
        self.later(t, lambda: self._sample(p, t))

    def _sample(self, p: dict[str, Any], t: float) -> None:
        soon = t + p["rest_ticks"] / self.hz
        self.later(soon, lambda: self._sample(p, soon))
        value = round(self.world.heatsink_adc() * 4095 * p["sample_count"])
        self.respond("analog_in_state", oid=p["oid"], next_clock=self.clock32(soon), value=value)

    # ---- buttons.c

    def do_buttons_add(self, p: dict[str, Any]) -> None:
        self.buttons[p["pos"]] = p["pin"]

    def do_buttons_query(self, p: dict[str, Any]) -> None:
        self.button_oid, self.button_state, self.reports = p["oid"], p["invert"], 0
        self.later(self.time_of(p["clock"]), self._look)

    def _look(self) -> None:
        state = sum(self.panel.levels[pin] << pos for pos, pin in self.buttons.items())
        if self.button_oid is None or state == self.button_state:
            return
        self.button_state = state
        self.respond(
            "buttons_state",
            oid=self.button_oid,
            ack_count=self.reports & 0xFF,
            state=bytes([state]),
        )
        self.reports += 1

    def set_pin(self, pin: str, level: int) -> None:
        self.panel.levels[pin] = level
        if not self.stopped:
            self._look()

    # ---- neopixel.c

    def do_neopixel_update(self, p: dict[str, Any]) -> None:
        raw = bytes(p["data"])
        self.panel.leds[p["pos"] : p["pos"] + len(raw)] = raw

    def do_neopixel_send(self, p: dict[str, Any]) -> None:
        self.respond("neopixel_result", oid=p["oid"], success=1)


# ---- what is replaced in Klipper

WORLD: World  # the one that is running


class Serial(serialhdl.SerialReader):  # type: ignore[misc]
    """A serial port with a `Board` on it"""

    board: Board | None = None
    pipe: tuple[int, ...] = ()

    def connect_uart(self, serialport: str, baud: int, rts: bool = True) -> None:
        world = WORLD
        if serialport not in world.boards:
            world.boards[serialport] = Board(world, serialport)
        self.board = world.boards[serialport]
        dictionary = DICTIONARY["host" if serialport == "host" else "f042"]
        port = open(os.devnull, "r+b", 0)  # noqa: SIM115
        self.connect_file(port, dictionary)
        # `struct serialqueue` begins with a pointer, three numbers and the two ends of its pipe
        skip = self.ffi_main.sizeof("void *") // self.ffi_main.sizeof("int")
        numbers = self.ffi_main.cast("int *", self.serialqueue)[skip : skip + 5]
        assert numbers[0] == port.fileno(), "serialqueue.c has changed"
        self.pipe = numbers[3], numbers[4]
        self.board.serial = self

    def set_clock_est(self, *args: Any) -> None:
        pass

    def deliver(self, name: str, params: dict[str, Any]) -> None:
        now = WORLD.now
        params = {**params, "#name": name, "#sent_time": now, "#receive_time": now}
        handler = self.handlers.get((name, params.get("oid")), self.handle_default)
        try:
            handler(params)
        except Exception:  # Klipper's serial thread survives these too
            logging.exception("A handler for %s failed", name)

    def raw_send(self, cmd: bytes, minclock: int, reqclock: int, cmd_queue: Any) -> None:
        params = self.msgparser.parse(bytearray([0, 0, *cmd, 0, 0, 0]))
        assert self.board
        self.board.receive(params, minclock, cmd_queue)

    def raw_send_wait_ack(
        self, cmd: bytes, minclock: int, reqclock: int, cmd_queue: Any
    ) -> dict[str, float]:
        self.raw_send(cmd, 0, reqclock, None)
        return {"#sent_time": WORLD.now, "#receive_time": WORLD.now}

    def disconnect(self) -> None:
        if self.serialqueue is not None and self.board:
            self.board.serial = None
        super().disconnect()
        for fd in self.pipe:  # Klipper's C code never does
            os.close(fd)
        self.pipe = ()


serialhdl.SerialReader = Serial


class Clock:
    """The Pi's clock, for the recorder"""

    def __call__(self, mono: float) -> tuple[float, str]:
        return WORLD.epoch + mono, WORLD.clock_src

    def look(self) -> None:
        pass


records.SystemClock = Clock
records.system_boot = lambda: WORLD.boot


def card_is_busy(printer: Any) -> bool:
    kiln = printer.lookup_object("kiln", None) if printer else None
    if kiln is None:
        return False
    disk = kiln.recorder.disk
    writing = disk.appends or disk.jobs or disk.busy_since is not None
    return bool(kiln.worker.busy or (writing and not disk.gone.is_set()))


def wait_for_card(world: World) -> None:
    """The real disk is not quicker because time is simulated"""
    if world.wait_for_card and card_is_busy(world.printer):
        give_up = time.monotonic() + 5
        while card_is_busy(world.printer) and time.monotonic() < give_up:
            time.sleep(0.0001)


class Poll:
    """Stands in for select.poll(). Instead of sleeping it moves simulated time on. The only file
    it has to look at is the pipe that wakes the main thread."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.register, self.unregister = real.register, real.unregister
        self.modify = real.modify

    def poll(self, ms: float) -> Any:
        world = WORLD
        wait_for_card(world)
        if world.reactor._async_queue.empty():
            # Never stand still: rounding can make a timer ask to be woken "now" for ever
            world.advance(world.now + max(ms * 0.001, 1e-5))
        return self.real.poll(0) if world.reactor._async_queue.qsize() else []


class Reactor(reactor.PollReactor):  # type: ignore[misc]
    poll_class: type[Poll] = Poll

    def __init__(self) -> None:
        super().__init__(gc_checking=True)
        self.monotonic = lambda: WORLD.now
        self._poll: Any = self.poll_class(self._poll)

    def run(self) -> None:
        """Klipper catches what comes out of here and shuts down. The kiln module restarts it"""
        try:
            super().run()
        except Exception as e:
            WORLD.crashed = WORLD.crashed or e
            raise


# ---- running it


class Killed(Exception):
    """`kill -9`"""


def crash(world: World) -> None:
    """The process is gone: no handler runs, nothing is sent, and nothing more is written"""
    printer = world.printer
    printer.event_handlers.clear()
    for board in world.boards.values():
        if board.serial is not None:
            board.serial.disconnect()  # only lets go of the port
    printer.lookup_object("webhooks").sconn._handle_disconnect()  # closes its sockets
    stats = printer.lookup_object("system_stats", None)
    if stats:
        stats._disconnect()  # closes /proc/meminfo
    kiln = printer.lookup_object("kiln", None)
    if kiln:
        kiln.recorder.disk.closing = kiln.recorder.disk.abandoned = True
        kiln.recorder.disk.kick()
        kiln.recorder.disk.gone.wait(5)
        kiln.worker.close(5)


def write_config(folder: Path, panel: bool = False, extra: str = "", **options: Any) -> Path:
    """`options` go in the [kiln] section"""
    text = CONFIG.read_text(encoding="utf-8")
    if not panel:
        text = text[: text.index("# PANEL")]
        text = text.replace("[mcu menu]\nserial: menu\n", "")
    for name in ("programs", "records", "fault"):
        text = text.replace(f"@{name.upper()}@", str(options.pop(name, folder / name)))
    more = "".join(f"{key}: {value}\n" for key, value in options.items())
    text = text.replace("[kiln]\n", "[kiln]\n" + more) + "\n" + extra
    path = folder / "printer.cfg"
    path.write_text(text, encoding="utf-8")
    return path


class Session:
    """One life of klippy, driven by a test"""

    def __init__(self, world: World, printer: Any) -> None:
        self.world, self.printer = world, printer
        self.reactor = printer.get_reactor()
        self.output: list[str] = []
        printer.lookup_object("gcode").register_output_handler(self.output.append)

    @property
    def kiln(self) -> Any:
        return self.printer.lookup_object("kiln")

    @property
    def state(self) -> str:
        """Klipper's own"""
        return str(self.printer.get_state_message()[1])

    def status(self, name: str = "kiln") -> dict[str, Any]:
        found: dict[str, Any] = self.printer.lookup_object(name).get_status(self.world.now)
        return found

    def wait(self, seconds: float) -> None:
        self.reactor.pause(self.reactor.monotonic() + seconds)

    def until(self, done: Callable[[], Any], limit_s: float, step: float = 1.0) -> None:
        end = self.world.now + limit_s
        while not done():
            if self.world.now >= end:
                raise AssertionError(f"still waiting after {limit_s} s: {self.status()}")
            self.wait(step)

    def until_state(self, state: str, limit_s: float, step: float = 1.0) -> None:
        self.until(lambda: self.status()["state"] == state, limit_s, step)

    def gcode(self, script: str) -> None:
        self.printer.lookup_object("gcode").run_script(script)

    def web(self, name: str, **params: Any) -> dict[str, Any]:
        """Calls an endpoint as Klipper's webhooks do, except that errors come out"""
        request = Request(params)
        self.printer.lookup_object("webhooks").get_callback(name)(request)
        return request.reply

    def ok(self, name: str, **params: Any) -> dict[str, Any]:
        reply = self.web("kiln/" + name, **params)
        assert reply["ok"], reply
        return reply

    def restart(self, kind: str = "firmware_restart") -> None:
        """Klipper's commands of those names. The script ends here."""
        self.gcode(kind.upper())

    def kill(self) -> None:
        raise Killed


class Request:
    def __init__(self, params: dict[str, Any]) -> None:
        self.params = params
        self.reply: dict[str, Any] = {}

    def send(self, reply: dict[str, Any]) -> None:
        self.reply = json.loads(json.dumps(reply, allow_nan=False))


def start_args(config: Path, **more: Any) -> dict[str, Any]:
    """These last from one restart to the next, as in klippy's main()"""
    return {
        "config_file": str(config),
        "apiserver": None,
        "start_reason": "startup",
        "software_version": "sim",
        "cpu_info": "sim",
        **more,
    }


def life(
    world: World,
    args: dict[str, Any],
    script: Callable[[Session], Any],
    reactor_class: type[Reactor] = Reactor,
) -> tuple[str | None, list[Any]]:
    """One round of the loop in klippy's main(). Gives why it ended ("killed" if it was), and what
    the script returned, if it got that far."""
    global WORLD
    WORLD = world
    ours, klippers = socket.socketpair()
    klippers.setblocking(False)
    args["gcode_fd"] = klippers.fileno()
    main: Any = reactor_class()
    world.reactor = main
    world.printer = printer = klippy.Printer(main, None, args)
    returned: list[Any] = []
    raised: list[Exception] = []
    killed = False

    def body(eventtime: float) -> None:
        nonlocal killed
        while printer.get_state_message()[1] == "startup" and printer.run_result is None:
            main.pause(main.monotonic() + 0.1)
        if printer.run_result is not None:
            return
        try:
            returned.append(script(Session(world, printer)))
        except Killed:
            killed = True
            crash(world)
        except Exception as e:
            raised.append(e)
        if printer.run_result is None:
            printer.request_exit("exit")

    main.register_callback(body)
    try:
        why = printer.run()
    finally:
        world.reactor = world.printer = None
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            main.finalize()
        ours.close()
        klippers.close()
    if raised:
        raise raised[0]
    return "killed" if killed and why != "error_exit" else why, returned


def run(
    world: World,
    config: Path,
    script: Callable[[Session], Any],
    args: dict[str, Any] | None = None,
) -> Any:
    """Runs klippy, with any restarts it asks for, until the script has returned. None after a
    `k.kill()`. Anything else that ends klippy is an error."""
    args = args if args is not None else start_args(config)
    for _ in range(MOST_LIVES):
        why, returned = life(world, args, script)
        if why == "error_exit" or (why == "exit" and not returned):
            raise RuntimeError(f"klippy ended by itself: {why}") from world.crashed
        if returned or why == "killed":
            return returned[0] if returned else None
        args["start_reason"] = why
        world.advance(world.now + 1.0)
    raise AssertionError(f"Klipper keeps restarting: {world.log[-5:]}")
