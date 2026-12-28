"""The whole module in Klipper's host code with simulated boards, killed at bad moments.
Needs `mise run klipper`."""

import hashlib
import json
import logging
import math
import random
from collections import deque
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import patch

from kiln.core.firing import FAULT, HEATING
from sim import vsim
from sim.plant import Plant
from tests.contract import shapes

from .shared import (
    REFUSES,
    Result,
    Violation,
    Watch,
    check_records,
    must,
    random_kiln,
    random_program,
    random_target,
)

adapter: Any = import_module("extras.kiln.adapter")
mcu: Any = import_module("mcu")
publish = adapter.Controller._publish
# Not taken from the module, or a mistake there would move the check too
SETTLE_S, MIN_OPEN_S, COOL_C = 1.0, 2.0, 60.0
# The Expander's 5 s count from when the last command takes effect, 0.1 s after it was sent
GONE_S = 5.0 + 0.1 + 0.01
# Klipper sends an SSR command up to 0.3 s ahead, and the one that turns it off comes after that
LATE_S = 0.5
# What Klipper says when it finds a board that shut down after a kill, for each one in sim.cfg
BOARDS_DOWN = {
    f"Can not update MCU '{name}' config as it is shutdown" for name in ("mcu", "host", "menu")
}
READINGS = ("open", "zero", "frozen")  # as `World.tc` has them


class World(vsim.World):
    """Checks the contactor and the SSR each time they move. Klipper would catch an exception raised
    here, so the first problem is kept for the script to raise."""

    def __init__(self, watch: Watch) -> None:
        super().__init__()
        self.watch, self.plant = watch, watch.plant
        self.problem: Exception | None = None
        self.died: float | None = None  # killed with the contactor closed, and it still is
        self.dead: Any = None  # the killed controller. The simulator ends its last loop first
        self.reconnecting = False  # from a kill until Klipper is ready again
        self.ready = 0.0
        self.ended = -math.inf  # when a firing last stopped heating
        self.expected: deque[float] = deque(maxlen=20)  # when an SSR that was asked for comes on
        self.fault_at: float | None = None

    @property
    def core(self) -> Any:
        kiln = self.printer.lookup_object("kiln", None) if self.printer else None
        return kiln.core if kiln else None

    def attempt(self, check: Callable[[], None]) -> None:
        try:
            check()
        except Exception as e:
            self.problem = self.problem or e

    _ssr = 0.0

    @property
    def ssr(self) -> float:
        return self._ssr

    @ssr.setter
    def ssr(self, value: float) -> None:
        before, self._ssr = self._ssr, value
        if value and not before:
            self.attempt(self._energized)

    def sent(self, board: vsim.Board, p: dict[str, Any]) -> None:
        """Only what is sent in a firing may turn the SSR on, even if it does so just after"""
        core = self.core
        if p["#name"] != "queue_digital_out" or not p["on_ticks"] or board.name != "expander":
            return
        if board.pins[p["oid"]]["pin"] == "PA0" and core and core.state in HEATING:
            self.expected.append(board.time_of(p["clock"]))

    def _energized(self) -> None:
        core, late = self.core, self.now - self.ended
        what = f"{core.state if core else 'killed'}, {late:.3f} s after the last firing"
        asked = any(abs(self.now - t) < 0.001 for t in self.expected)
        must(asked, "the SSR only comes on when a firing asks for it", what)
        if core and core.state in HEATING:
            must(self.contactor, "the SSR never comes on with the contactor open")
        else:
            must(late <= LATE_S, "the SSR stays off after a firing", what)

    def note(self, text: str) -> None:
        super().note(text)
        self.watch.tell(self.now, text)
        if text == "contactor closed":
            self.attempt(self._closed)
        elif text == "contactor open":
            self.attempt(self._opened)

    def _closed(self) -> None:
        core = self.core
        must(core and core.state in HEATING, "the contactor closes only for a firing")
        must(not self.ssr, "the contactor never closes with the SSR on")
        since = self.now - max(self.ready, self.opened_at)
        must(since >= MIN_OPEN_S, "the contactor stays open for 2 s first", f"{since:.3f} s")

    def _opened(self) -> None:
        if self.died is not None:
            took, self.died = self.now - self.died, None
            must(took <= GONE_S, "the Expander opens the contactor after a kill", f"{took:.3f} s")
        elif self.core and self.core.state != FAULT and not self.printer.is_shutdown():
            off = 0.0 if self.ssr else self.now - self.ssr_off_at
            must(off >= SETTLE_S, "the SSR is off for 1 s before the contactor", f"{off:.3f} s")

    def killed(self) -> None:
        if self.watch.heating:
            self.ended = self.now
        self.watch.restarted()
        self.reconnecting = True
        self.dead = self.printer.lookup_object("kiln")
        if self.contactor:
            died = self.died = self.now
            self.at(died + GONE_S, lambda: self.attempt(lambda: self._gone(died)))

    def _gone(self, died: float) -> None:
        must(self.died != died, "the Expander opens the contactor after a kill", "still closed")

    def published(self, controller: Any) -> None:
        """After every tick and command"""
        if controller is self.dead:
            return
        status, core, heated = controller.status, controller.core, self.watch.heating
        self.watch.look(self.now, core)
        if heated and not self.watch.heating:
            self.ended = self.now
        wrong = shapes.mismatches(status, shapes.STATUS)
        must(not wrong, "every status is as in the contract", wrong)
        if status["tick_mono_s"] and not self.watch.heating:  # it has the boards by then
            powered = self.ssr and self.contactor and self.now - self.ended > LATE_S
            must(not powered, "the SSR goes off after a firing", status)
        fault, state = status["fault"], status["state"]
        must((fault is not None) == (state == FAULT), "fault and state agree", status)
        must(not status["duty"] or status["contactor"], "no power with the contactor open", status)
        must(status["record"]["error"] is None, "recording never fails", status["record"])
        self.fault_at = (self.fault_at or self.now) if fault else None
        late = self.fault_at is not None and self.now - self.fault_at > 0.5
        must(not (late and self.contactor), "a fault opens the contactor at once", status)


class Soak:
    def __init__(self, rng: random.Random, folder: Path, result: Result) -> None:
        self.rng, self.folder, self.result = rng, folder, result
        label, model = random_kiln(rng)
        plant = Plant(model, rng.choice([22.0, rng.uniform(5, 40)]))
        if rng.random() < 0.7:
            plant.heat_to(rng.uniform(70, 1000), rng.randrange(1200))
        self.watch = Watch(result, label, plant)
        self.world = World(self.watch)
        self.kills = rng.randint(1, 3)
        self.lives = 0
        self.record: int | None = None  # the open one when it was killed
        self.heating = False  # then
        self.lives_since = 0
        self.watch.tell(self.world.now, f"{label} kiln: {model}")

    def check(self) -> None:
        """A crash of Klipper's main loop is not a kill: the module would just restart after it"""
        problem = self.world.crashed or self.world.problem
        if problem:
            raise problem

    # ---- small steps

    def wait(self, k: vsim.Session, seconds: float) -> None:
        end = self.world.now + seconds
        while self.world.now < end:
            k.wait(min(10.0, max(0.001, end - self.world.now)))
            self.check()

    def until(self, k: vsim.Session, done: Callable[[], Any], seconds: float) -> bool:
        end = self.world.now + seconds
        while not done() and self.world.now < end:
            self.wait(k, 0.05)
        return bool(done())

    def ask(self, k: vsim.Session, name: str, **given: Any) -> bool:
        reply = k.web("kiln/" + name, **given)
        self.watch.tell(self.world.now, f"{name} {given}: {reply['error'] or 'ok'}")
        code = None if reply["ok"] else reply["error"]["code"]
        must(code in (None, "refused"), "a command is done or refused", reply)
        self.wait(k, 0.001)
        return code is None

    def start(self, k: vsim.Session) -> bool:
        rng, temp = self.rng, k.status()["temp_c"] or 22
        self.watch.start()
        if rng.random() < 0.4:
            hold = rng.uniform(1, 3600)
            ok = self.ask(k, "manual", target_c=random_target(rng, temp, True), hold_s=hold)
        else:
            program: dict[str, Any] = dict(random_program(rng, temp, True))
            self._save(program)
            first = rng.randint(1, len(program["segments"])) if rng.random() < 0.3 else 1
            self.watch.tell(self.world.now, str(program["segments"]))
            ok = self.ask(k, "start", program=program["id"], segment=first)
        self.watch.asked = ok
        self.result.firings += ok
        if ok:
            self.record, self.heating = None, False
        return ok

    def _save(self, program: dict[str, Any]) -> None:
        folder = self.folder / "programs"
        folder.mkdir(exist_ok=True)
        (folder / f"{program['id']}.json").write_text(json.dumps(program))

    # ---- one life of klippy

    def life(self, k: vsim.Session) -> bool:
        """True after the last one"""
        rng, world = self.rng, self.world
        self.lives += 1
        self.lives_since += 1
        world.ready = world.now
        must(self.until(k, lambda: k.state == "ready", 60), "Klipper comes back", k.state)
        world.reconnecting = False
        if self.watch.latched or rng.random() < 0.7:
            self._came_back(k)
        else:  # at once: the SSR may still be on
            self.until(k, lambda: "start" in k.status()["actions"], 5)
        last = self.lives > self.kills
        if k.status()["state"] == FAULT:
            if not last and rng.random() < 0.3:
                self._kill(k)
            self._clear(k)
        for _ in range(rng.choice([1, 1, 2])):
            if self.start(k):
                self._fire(k, may_die=not last)
            if k.status()["state"] == FAULT:
                if not last and rng.random() < 0.7:
                    self._kill(k)
                self._clear(k)
        if not last:
            self._kill(k)
        self._cool(k)
        return True

    def _came_back(self, k: vsim.Session) -> None:
        self.wait(k, 5)
        rng, world, status = self.rng, self.world, k.status()
        must(status["state"] not in HEATING, "no heat after a restart", status)
        code, fault = (status["fault"] or {}).get("code"), self.watch.latched
        must(code == fault, "a fault survives a kill", status)
        back, temp = status["interrupted"], status["temp_c"]
        cold = temp is not None and temp < COOL_C and status["record"]["id"] is None
        if self.heating and not back and self.lives_since > 1 and cold:
            # The first restart closed the record of a cold kiln. The notice needs an open one
            kind = "an interrupted firing isn't shown after a second restart of a cold kiln"
            self.result.trips.append((kind, f"record {self.record}, {temp} C"))
        elif self.heating:
            must(back and back["record_id"] == self.record, "the interrupted firing is shown", back)
        if self.record and temp is not None and self.watch.broken is None:
            if temp > COOL_C + 1:
                must(status["record"]["id"] == self.record, "a hot kiln goes on with its record")
            elif temp < COOL_C - 1:
                must(status["record"]["id"] is None, "a cold kiln's record is closed")
        self.wait(k, rng.uniform(1, 120))
        must(not world.contactor, "no heat after a restart", status)
        if back and rng.random() < 0.5 and self.ask(k, "acknowledge") and not fault:
            must(k.status()["interrupted"] is None, "an interrupted firing can be put away")

    def _fire(self, k: vsim.Session, may_die: bool) -> None:
        rng, world = self.rng, self.world
        dies = may_die and rng.random() < 0.8
        end = world.now + (rng.uniform(1, 1200) if dies else rng.uniform(60, 2 * 3600))
        while k.status()["state"] in HEATING and world.now < end:
            self.wait(k, min(rng.expovariate(1 / 600), end - world.now))
            if k.status()["state"] in HEATING and world.now < end:
                self._something(k)
        if k.status()["state"] in HEATING:
            if dies:
                self._kill(k)
            if self.watch.due:  # the fault for what was broken last has to come first
                self.wait(k, 130)
            else:
                self.ask(k, "abort")
        self.wait(k, 3)
        must(not world.contactor, "no power after a firing", k.status())

    def _something(self, k: vsim.Session) -> None:
        rng, now = self.rng, self.world.now
        actions: dict[Callable[[], Any], float] = {
            lambda: self.ask(k, "pause"): 3,
            lambda: self.ask(k, "resume"): 3,
            lambda: self.ask(k, "adjust_hold", delta_s=rng.uniform(-900, 900)): 3,
            lambda: self.ask(k, "adjust_target", delta_c=rng.uniform(-60, 60)): 3,
            lambda: self.ask(k, "skip"): 2,
            lambda: self.ask(k, "abort"): 1,
            lambda: self.watch.open_lid(now, rng.uniform(30, 600), rng.uniform(2, 20)): 2,
            lambda: k.gcode("TURN_OFF_HEATERS"): 0.5,
            lambda: self._break(k): 3 if not self.watch.broken else 0,
        }
        rng.choices(list(actions), list(actions.values()))[0]()
        self.wait(k, 0.001)

    # ---- what goes wrong

    def _break(self, k: vsim.Session) -> None:
        world, rng = self.world, self.rng
        name = rng.choice([*READINGS, "jump", "below min_temp", "heatsink", "dead element"])
        if name in READINGS:
            world.tc = name
        elif name == "heatsink":
            world.heatsink = 95.0
        elif name == "dead element":
            world.plant.dead = True
        else:
            world.tc_offset = -2000.0 if name != "jump" else rng.choice([-1, 1]) * 200.0
        self.watch.breaks(world.now, name)

    def _repair(self, k: vsim.Session) -> None:
        world = self.world
        world.tc, world.tc_offset, world.heatsink, world.plant.dead = "ok", 0.0, None, False
        self.watch.broken = None
        self.watch.tell(world.now, "repaired")
        self.wait(k, 10)

    def _clear(self, k: vsim.Session) -> None:
        broken = self.watch.broken
        self.wait(k, self.rng.uniform(1, 60))
        must(not self.start(k), "no start before the fault is cleared")
        self.watch.latched = None
        must(self.ask(k, "clear_fault"), "a fault can be cleared")
        if broken in REFUSES:
            must(not self.start(k), "no start while the cause is still there", broken)
        self._repair(k)
        must("start" in k.status()["actions"], "a repaired kiln can start", k.status())

    def _kill(self, k: vsim.Session) -> None:
        """With the SSR on or off, whichever was picked"""
        world, status = self.world, k.status()
        if status["state"] in HEATING:
            on = self.rng.random() < 0.5
            self.until(k, lambda: bool(world.ssr) == on and world.contactor, 120)
            status = k.status()
        self.lives_since = 0
        self.record, self.heating = status["record"]["id"], status["state"] in HEATING
        ssr = "on" if world.ssr else "off"
        self.watch.tell(world.now, f"killed in {status['state']}, SSR {ssr}")
        world.killed()
        k.kill()

    def _cool(self, k: vsim.Session) -> None:
        """Until the record is closed. Faster than any kiln, to save time."""
        if self.watch.broken:
            self._repair(k)
        plant, end = self.world.plant, self.world.now + 7200
        while k.status()["record"]["id"] is not None:
            for part in ("element", "chamber", "thermocouple"):
                setattr(plant, part, 22 + (getattr(plant, part) - 22) * 0.96)
            plant.brick = [22 + (t - 22) * 0.96 for t in plant.brick]
            self.wait(k, 10)
            must(self.world.now < end, "every record is closed in the end", k.status()["record"])


class Quiet(logging.Handler):
    """Klipper's log. Any exception in it counts, whoever's code it is in"""

    def __init__(self, world: World) -> None:
        super().__init__(logging.ERROR)
        self.world = world
        self.found: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.exc_info and not self._expected(record.exc_info[1]):
            self.found.append(self.format(record))

    def _expected(self, e: BaseException | None) -> bool:
        """After a kill the boards have shut down. The module then resets them and tries again"""
        world = self.world
        connecting = world.printer and world.printer.get_state_message()[1] == "startup"
        after_kill = world.reconnecting and connecting
        return bool(after_kill and isinstance(e, mcu.error) and str(e) in BOARDS_DOWN)


def scenario(rng: random.Random, folder: Path, result: Result) -> None:
    soak = Soak(rng, folder, result)
    world, quiet = soak.world, Quiet(soak.world)
    began = world.now

    def published(controller: Any) -> None:
        publish(controller)
        if controller.recorder.disk.fsync is not _no_sync:
            controller.recorder.disk.fsync = _no_sync
        world.attempt(lambda: world.published(controller))

    log = logging.getLogger()
    before, log.handlers = log.handlers, [quiet]
    seeded = random.Random(rng.random())
    config = vsim.write_config(folder)
    try:
        with (
            patch.object(adapter.Controller, "_publish", published),
            patch.object(adapter.secrets, "randbelow", seeded.randrange),
        ):
            while not vsim.run(world, config, soak.life):
                soak.check()
                world.watch.restarted()
                world.advance(world.now + rng.choice([0.5, 2, 4, 8, rng.uniform(1, 900)]))
    except Exception:
        if world.crashed:
            raise world.crashed from None  # what came after it would only hide it
        raise
    finally:
        log.handlers = before
        world.dead = None  # `vsim.WORLD` keeps this world, and so what it holds
    soak.check()
    if quiet.found:
        raise Violation("no exception in the log", "\n".join(quiet.found)[:3000])
    result.kiln_s = world.now - began
    result.records = check_records(folder / "records")
    must(result.records == result.firings, "every firing has a record", result.records)
    whole = b"".join(f.read_bytes() for f in sorted((folder / "records").glob("*.json*")))
    result.digest = hashlib.sha256(whole).hexdigest()[:12]


def _no_sync(fd: int) -> None:
    """Spares the real disk"""
