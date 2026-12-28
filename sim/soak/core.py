"""The firing core and the recorder with the simulated kiln, a tick a second"""

import hashlib
import random
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kiln.core.firing import FAULT, HEATING, Kiln, Limits, Program, Refused
from kiln.disk import FaultFile
from kiln.records import MAX_COOL_S, Recorder
from sim.plant import Plant, Run, dead_line, frozen_at, off_by, open_circuit
from tests.core.helpers import check_events, check_status

from .shared import (
    REFUSES,
    Result,
    Watch,
    check_records,
    must,
    random_kiln,
    random_program,
    random_target,
)

UNIX = 1_798_800_000.0
INFO = {"release": "soak", "limits": Limits().shown()}


class Bench(Run):
    """The core, the kiln and the recorder, joined as kiln/adapter.py joins them"""

    def __init__(self, rng: random.Random, folder: Path, result: Result) -> None:
        self.rng, self.folder, self.result = rng, folder, result
        self.latch = FaultFile(folder / "fault")
        self.saved: tuple[str, str] | None = None
        self.boot, self.unix, self.source = 1, UNIX, "ntp"  # `unix` is when `now` was 0
        self.hot = False  # the heatsink
        self.kept: dict[int, list[dict[str, Any]]] = defaultdict(list)  # what each record must have
        self.passed_on = 0
        self.moved: Any = None  # state, segment, fault and actions at the last tick
        label, model = random_kiln(rng)
        plant = Plant(model, rng.choice([22.0, 22.0, rng.uniform(5, 40)]))
        if rng.random() < 0.4:
            plant.heat_to(rng.uniform(100, 1000), rng.randrange(7200))
        self.watch = Watch(result, label, plant)
        self.recorder = self._recorder()
        super().__init__(plant, Kiln(change=rng.randrange(10**6)), rng.randrange(10**6))
        self.watch.tell(self.now, f"{label} kiln: {model}")

    def _recorder(self) -> Recorder:
        recorder = Recorder(
            str(self.folder / "records"),
            lambda mono: (self.unix + mono, self.source),
            f"boot-{self.boot}",
            threaded=False,
        )
        recorder.disk.fsync = lambda fd: None  # spares the real disk
        return recorder

    def reading(self) -> float | None:
        """What kiln/sensor.py would pass on"""
        temp = super().reading()
        return None if temp is not None and temp < -50 else temp

    def tick(self) -> None:
        if self.hot:
            self.plant.heatsink = 95.0
        now, kiln = self.now, self.kiln
        super().tick()
        self.result.kiln_s += 1
        self._follow(now)
        believed = kiln.temp if kiln.good_t == now else None
        target, duty = kiln.outputs().target_c or None, float(self.on and self.contactor)
        self.recorder.tick(now, believed, target, duty, self.plant.heatsink)
        self.watch.look(now, kiln)
        moved = kiln.state, kiln.i, kiln.fault_code, kiln._actions()
        if moved != self.moved or now % 60 == 0:  # each second would take twice as long
            self.moved = moved
            self._check()

    def _follow(self, now: float) -> None:
        """Passes on what the core said since the last time"""
        self.events += self.kiln.drain_events()
        new = self.events[self.passed_on :]
        self.passed_on = len(self.events)
        for event in new:
            if self.recorder.active:
                self.kept[self.recorder.active.rid].append(event)
            self.recorder.event(now, event)
            self.watch.tell(now, " ".join(f"{k}={v}" for k, v in event.items() if k != "plan"))
        code, text = self.kiln.fault_code, self.kiln.fault_text
        fault = (code, text) if code and text else None
        if fault != self.saved:
            self.latch.write(fault)
            self.saved = fault
        if new:
            self._check()

    def _check(self) -> None:
        check_status(self.kiln)
        status = self.recorder.status()
        must(status["error"] is None, "recording never fails", status)

    def command(self, name: str, *args: Any) -> bool:
        """False if it was refused. That must change nothing."""
        now, before = self.now - 0.5, self.kiln.status()
        try:
            getattr(self.kiln, name)(*args)
        except Refused as e:
            self.watch.tell(now, f"{name}{args} refused: {e}")
            must(self.kiln.status() == before, "a refused command changes nothing", name)
            return False
        self._follow(now)
        self.watch.look(now, self.kiln)
        return True

    # ---- firings

    def start(self) -> bool:
        rng, kiln, now = self.rng, self.kiln, self.now - 0.5
        self._follow(now)
        self.watch.start()
        try:
            if rng.random() < 0.3:
                target = random_target(rng, kiln.temp or 22)
                kiln.manual(target, rng.choice([None, rng.uniform(1, 6 * 3600)]))
            else:
                program = random_program(rng, kiln.temp or 22)
                first = 1 if rng.random() < 0.7 else rng.randint(1, len(program["segments"]))
                kiln.start(program, first)
        except Refused as e:
            self.watch.asked = False
            self.watch.tell(now, f"start refused: {e}")
            return False
        started: Program | None = kiln.program
        assert started
        self.watch.tell(now, f"start from segment {kiln.start_segment}: {started['segments']}")
        last = self.recorder.interrupted()
        same = last and last["program"] == started["id"]
        self.recorder.begin(
            now,
            dict(started),
            kiln.start_segment or 1,
            INFO,
            last["record_id"] if last and same else None,
        )
        must(self.recorder.active, "every firing is recorded")
        self.result.firings += 1
        self._follow(now)
        self.watch.look(now, kiln)
        return True

    def fire(self) -> None:
        """Until the heating is over, with things happening meanwhile"""
        rng = self.rng
        every = rng.choice([1200, 3600, 4 * 3600])
        soon = self.now + rng.expovariate(1 / every)
        while self.kiln.state in HEATING:
            self.tick()
            if self.now >= soon:
                soon = self.now + rng.expovariate(1 / every)
                self._something()

    def _something(self) -> None:
        rng, watch, now = self.rng, self.watch, self.now - 0.5
        lids = 10 if self.kiln.falling else 1.5  # people look inside a kiln that cools
        actions: dict[Callable[[], Any], float] = {
            lambda: self.command("pause"): 3,
            lambda: self.command("resume"): 3,
            lambda: self.command("adjust_hold", rng.choice([-1, 1]) * rng.uniform(1, 7200)): 3,
            lambda: self.command("adjust_target", rng.uniform(-60, 60)): 3,
            lambda: self.command("skip"): 1,
            lambda: self.command("abort", "panel"): 0.5,
            lambda: watch.open_lid(now, rng.uniform(30, 900), rng.uniform(1, 10)): lids,
            self._move_clock: 2,
            self._break: 1.5 if not watch.broken else 0,
            self.restart: 0.7,
        }
        rng.choices(list(actions), list(actions.values()))[0]()

    def _move_clock(self) -> None:
        rng, now = self.rng, self.now - 0.5
        if rng.random() < 0.3:
            self.recorder.set_clock(now, self.unix + now + rng.uniform(-9999, 9999))
        else:
            self.unix += rng.choice([rng.uniform(-3, 3), rng.uniform(-1e6, 1e6)])
            self.source = rng.choice(["unset", "rtc", "ntp"])
        self.watch.tell(now, f"clock: {self.unix + now:.0f} from {self.source}")

    # ---- what goes wrong

    def _break(self) -> None:
        rng, plant = self.rng, self.plant
        temp, since = self.kiln.temp or 22, self.now
        rate = rng.uniform(-100, 100) / 3600
        jump = rng.choice([-1, 1]) * rng.uniform(80, 500)
        what: dict[str, Callable[[], None]] = {
            "open": lambda: setattr(self, "sensor", open_circuit),
            "zero": lambda: setattr(self, "sensor", dead_line),
            "below min_temp": lambda: setattr(self, "sensor", off_by(-2000)),
            "jump": lambda: setattr(self, "sensor", off_by(jump)),
            "frozen": lambda: setattr(self, "sensor", frozen_at(temp)),
            "drift": lambda: setattr(
                self, "sensor", lambda run, seen: seen + rate * (run.now - since)
            ),
            "heatsink": lambda: setattr(self, "hot", True),
            "dead element": lambda: setattr(plant, "dead", True),
            "welded SSR": lambda: setattr(plant, "leak", 1.0),
        }
        name = rng.choice(list(what))
        what[name]()
        self.watch.breaks(self.now - 1, name)

    def _repair(self) -> None:
        self.sensor, self.hot, self.watch.broken = None, False, None
        self.plant.dead, self.plant.leak, self.plant.heatsink = False, 0.0, 30.0
        self.watch.tell(self.now, "repaired")
        self.wait(10)  # a reading that jumps back is believed after 5 s

    def after_fault(self) -> None:
        """It stays through anything but a clear, and that doesn't help while the cause is there"""
        rng, broken = self.rng, self.watch.broken
        self.wait(rng.uniform(1, 600))
        for _ in range(rng.randrange(3)):
            self.restart()
            self.wait(rng.uniform(1, 60))
        must(self.kiln.state == FAULT, "a fault survives a restart")
        must(not self.start(), "no start before the fault is cleared")
        self.watch.latched = None
        must(self.command("clear_fault"), "a fault can be cleared")
        if broken in REFUSES:
            for _ in range(2):
                must(not self.start(), "no start while the cause is still there", broken)
                self.wait(10)
        self._repair()

    def restart(self) -> None:
        """Killed or stopped, then back after a while, maybe with the power off meanwhile"""
        rng, kiln, watch, now = self.rng, self.kiln, self.watch, self.now - 0.5
        active, heating = self.recorder.active, kiln.state in HEATING
        shown, fault = self.recorder.interrupted(), kiln.fault_code
        killed = rng.random() < 0.7
        if killed:
            disk = self.recorder.disk
            disk.closing = disk.abandoned = True
            disk._finish()  # only lets go of the file
        else:
            self.command("abort", "restart")
            self.recorder.close(now)
        check_events(self.events)
        gap = round(rng.choice([rng.uniform(1, 20), rng.uniform(20, 7200)]))
        for second in range(gap):  # the Expander opens the contactor after 5 s
            self.plant.step(float(self.on), self.contactor and killed and second < 5)
        self.now += gap
        if rng.random() < 0.4:
            self.boot += 1
            self.unix += self.now - 20
            self.now = 20.0
        watch.restarted()
        self.on = self.contactor = False
        watch.tell(self.now, f"{'killed' if killed else 'restarted'}, back after {gap} s")
        self.kiln = Kiln(change=rng.randrange(10**6), fault=self.latch.read())
        self.events, self.passed_on = [], 0
        self.recorder = self._recorder()
        back = self.recorder.interrupted()
        must(self.kiln.fault_code == fault, "a fault survives a restart", self.kiln.status())
        if active and heating:
            must(back and back["record_id"] == active.rid, "the interrupted firing is shown", back)
        elif active:
            must((back is None) == (shown is None), "only an interrupted firing is shown", back)
        self.wait(5)
        must(self.kiln.state not in HEATING, "no heat after a restart", self.kiln.status())
        if active and self.watch.broken is None and self.recorder.pending is None:
            hot = self.plant.thermocouple > 61
            same = self.recorder.active is not None and self.recorder.active.rid == active.rid
            must(same or not hot, "a hot kiln goes on with its record", self.recorder.status())
        if back and rng.random() < 0.5:
            self.kiln.acknowledge(interrupted=True)
            self._follow(self.now - 0.5)
            fine = self.recorder.interrupted() is None or self.kiln.state == FAULT
            must(fine, "an interrupted firing can be put away")

    def cool(self) -> None:
        """Until the record is closed"""
        end = self.now + MAX_COOL_S + 100
        soon = self.now + self.rng.expovariate(1 / (12 * 3600))
        while self.recorder.active or self.recorder.pending:
            must(self.now < end, "every record is closed in the end", self.recorder.status())
            self.tick()
            if self.now >= soon:
                soon = self.now + self.rng.expovariate(1 / (12 * 3600))
                self.restart()
                end = self.now + MAX_COOL_S + 100


def scenario(rng: random.Random, folder: Path, result: Result) -> None:
    bench = Bench(rng, folder, result)
    try:
        for _ in range(rng.choice([1, 1, 2, 3])):
            if bench.start():
                bench.fire()
            if bench.kiln.state == FAULT:
                bench.after_fault()
            elif bench.watch.broken:
                bench._repair()
            bench.wait(rng.choice([1, rng.uniform(1, 4 * 3600)]))
        bench.cool()
        check_events(bench.events)
    finally:
        bench.recorder.close(bench.now)
    records = folder / "records"
    result.records = check_records(records, bench.kept)
    must(result.records == result.firings, "every firing has a record", result.records)
    whole = b"".join(f.read_bytes() for f in sorted(records.glob("*.json*")))
    result.digest = hashlib.sha256(whole).hexdigest()[:12]
