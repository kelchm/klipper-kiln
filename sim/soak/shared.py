"""What both phases share: random kilns and programs, what must hold, and the check of records."""

import contextlib
import gc
import json
import math
import os
import random
import signal
import stat
import subprocess
import tempfile
import time
import traceback
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from importlib import import_module
from pathlib import Path
from typing import Any

from kiln.core.firing import HEATING, Kiln, Program, Segment, cools
from kiln.core.programs import check, fill
from sim.plant import KILNS, Model, Plant
from tests.contract import shapes
from tests.records.firing import checked

ROOT = Path(__file__).parents[2]
# Full speed from cold to below LOW_C can overshoot by 30 C: the element has more heat stored than
# the cold chamber takes. MOST_OVER_C is far more than that can give by the time of the fault
LOW_C, MOST_OVER_C = 200.0, 45.0
LID_S = 3600.0  # how long an open lid can explain what the kiln does
HANGS_S = 300.0  # of real time. The longest scenarios take a few seconds
# What can break: the faults it may cause, and the seconds in which one of them must come
BREAKS: dict[str, tuple[set[str], float | None]] = {
    "open": ({"no_reading"}, 8),
    "zero": ({"no_reading"}, 8),
    "below min_temp": ({"no_reading"}, 8),
    "jump": ({"jumped", "no_reading"}, 8),
    "frozen": ({"frozen"}, 125),
    "heatsink": ({"heatsink"}, 3),
    "drift": ({"over_setpoint", "not_cooling", "not_heating", "too_hot", "run_time"}, None),
    "dead element": ({"not_heating", "run_time"}, None),
    "welded SSR": ({"over_setpoint", "not_cooling", "too_hot", "run_time"}, None),
}
REFUSES = {"open", "zero", "below min_temp", "frozen", "heatsink"}  # to start while it lasts
READER = """
import { readFileSync } from "node:fs";
const [, reader, ...files] = process.argv;
const { digest } = await import(reader);
console.log(JSON.stringify(files.map((file) => digest(readFileSync(file, "utf8")))));
"""


class Violation(Exception):
    def __init__(self, invariant: str, detail: str = "") -> None:
        super().__init__(f"{invariant}\n{detail}")
        self.invariant, self.detail = invariant, detail


def must(ok: Any, invariant: str, detail: Any = "") -> None:
    if not ok:
        raise Violation(invariant, str(detail))


@dataclass
class Result:
    phase: str
    seed: int
    firings: int = 0
    records: int = 0
    kiln_s: float = 0.0
    real_s: float = 0.0
    faults: Counter[str] = field(default_factory=Counter)  # each with something broken
    trips: list[tuple[str, str]] = field(
        default_factory=list
    )  # known, with nothing broken: kind, detail
    story: list[str] = field(default_factory=list)
    failure: tuple[str, str] | None = None  # the invariant, and what happened
    digest: str = ""  # of the records: the same every time for one seed


def replay(phase: str, seed: int) -> str:
    return f"mise run soak -- --phase {phase} --seed {seed}"


# ---- what to fire, and in what


def random_kiln(rng: random.Random) -> tuple[str, Model]:
    name = rng.choice(list(KILNS))
    model = KILNS[name]
    if rng.random() < 0.7:
        return name, model
    model = replace(
        model,
        brick_k=model.brick_k * rng.uniform(0.25, 0.7),
        brick_j=model.brick_j * rng.uniform(1.0, 2.0),
        outside_w=model.outside_w * rng.uniform(0.3, 1.0),
    )
    return f"slow-cooling {name}", model


def random_program(rng: random.Random, temp: float, quick: bool = False) -> Program:
    """`quick`: stays near the kiln's temperature, for the slower phase"""
    while True:
        segments: list[Segment] = []
        at = temp
        for n in range(rng.randint(1, 6)):
            up = rng.random() < (0.9 if n == 0 else 0.6)
            if quick:
                target = at + rng.uniform(5, 120) * (1 if up else -1)
            else:
                target = rng.uniform(at, 1230) if up else rng.uniform(at * 0.4, at)
            at = min(max(target, 40.0), 1230.0)
            fast = rng.random() < 0.3
            rate = math.exp(rng.uniform(math.log(40), math.log(900))) * (5 if quick else 1)
            most = 900 if quick else 4 * 3600
            hold = 0 if rng.random() < 0.4 else round(rng.uniform(1, most))
            segments.append(
                Segment(
                    rate_c_per_h=None if fast else min(round(rate, 2), 3000.0),
                    target_c=round(at, 2),
                    hold_s=hold,
                    label="",
                )
            )
        program = {
            "format": 1,
            "id": f"soak_{rng.randrange(3)}",
            "name": "Soak",
            "cool_to_c": rng.choice([None, round(rng.uniform(40, 300), 1)]),
            "segments": segments,
        }
        if not check(program):  # it can be longer than allowed
            return fill(program)


def random_target(rng: random.Random, temp: float, quick: bool = False) -> float:
    """For a manual hold: sometimes 200 °F, where pots are dried"""
    if rng.random() < 0.3:
        return 93.33
    low, high = (temp - 100, temp + 200) if quick else (40, 1230)
    return round(rng.uniform(max(low, 30), min(high, 1230)), 2)


# ---- what must hold


class Watch:
    """Looks at the core after every tick and command. Knows what was asked for and what was
    broken, so it can tell a fault that had to come from one that had no reason to."""

    def __init__(self, result: Result, label: str, plant: Plant) -> None:
        self.result, self.label, self.plant = result, label, plant
        self.asked = self.heating = False
        self.latched: str | None = None
        self.broken: str | None = None
        self.due: float | None = None  # when the fault for it must have come
        self.lid_at = -math.inf  # when it was last open
        self.lid_until: float | None = None
        self.on_s = plant.on_s  # of heat, a leaking SSR's too, before it was over the setpoint

    def tell(self, now: float, text: str) -> None:
        self.result.story.append(f"{now:10.1f}  {self.plant.thermocouple:7.1f} C  {text}")

    def start(self) -> None:
        """Called just before one is asked for"""
        self.asked = True

    def restarted(self) -> None:
        self.asked = self.heating = False
        self.due = None

    def breaks(self, now: float, what: str) -> None:
        within = BREAKS[what][1]
        self.broken, self.due = what, None if within is None else now + within
        self.tell(now, f"breaks: {what}")

    def open_lid(self, now: float, seconds: float, watts: float) -> None:
        self.plant.lid_w, self.lid_at, self.lid_until = watts, now, now + seconds
        self.tell(now, f"lid open for {seconds:.0f} s, {watts:.0f} W/K")

    def look(self, now: float, core: Kiln) -> None:
        if self.lid_until is not None:
            self.lid_at = now
            if now >= self.lid_until:
                self.plant.lid_w, self.lid_until = 0.0, None
                self.tell(now, "lid closed")
        if core.over_since is None:
            self.on_s = self.plant.on_s
        out, heating, code = core.outputs(), core.state in HEATING, core.fault_code
        must(out.contactor == heating == (out.target_c > 0), "power only in ramp and hold", out)
        must(not self.latched or code == self.latched, "a fault stays until it is cleared", code)
        if heating:
            must(self.heating or self.asked, "no heat without a start", core.status())
            must(core.elapsed <= core.limit_s + 1, "every firing ends", core.status())
            late = self.due is not None and now > self.due
            must(not late, "a broken part is noticed in time", f"{self.broken}: {core.status()}")
        else:
            self.due = None
            self.asked = self.asked and not self.heating
        self.heating = heating
        if code and not self.latched:
            self.latched = code
            self._explain(now, core, code)

    def _explain(self, now: float, core: Kiln, code: str) -> None:
        self.tell(now, f"fault: {code}")
        if code == "run_time":  # whatever is broken. The core rounds to whole seconds
            must(core.elapsed >= core.limit_s - 1, "run_time only at the limit", core.status())
        if self.broken and code in BREAKS[self.broken][0]:
            self.result.faults[code] += 1
            return
        over = (core.temp or 0.0) - core.setpoint
        detail = f"{code} at {core.temp} C, {over:+.1f} C from the setpoint"
        if code == "over_setpoint" and core.over_since is not None:
            detail += f", over by 30 C for {now - core.over_since:.0f} s"
        detail += f", {self.label} kiln, lid {self.lid_seen(now)}"
        kind = self._known(now, core, code, over)
        must(kind, "no fault without a cause", f"{detail}: {core.status()}")
        self.result.trips.append((f"{code}: {kind}", detail))

    def lid_seen(self, now: float) -> str:
        ago = now - self.lid_at
        return f"open {ago:.0f} s ago" if ago < LID_S else "closed"

    def _known(self, now: float, core: Kiln, code: str, over: float) -> str | None:
        """Trips with nothing broken that we know of. They are counted, and don't fail a run."""
        lid, slow = now - self.lid_at < LID_S, self.label.startswith("slow")
        if code == "not_cooling" and slow:
            return "slow-cooling kiln" + (" after the lid was open" if lid else "")
        if code == "over_setpoint" and self.plant.on_s == self.on_s:  # no heat since it was over
            climbed = (core.segment_start_c or 0.0) <= core.setpoint <= LOW_C
            if climbed and over < MOST_OVER_C:
                return "full speed to a low temperature"
            if self._cools_after_climb(core):
                return "full speed to a low temperature, then a cooler segment"
        if code in ("not_cooling", "over_setpoint", "not_heating") and lid:
            return "the lid was open"
        return "slower than planned" if code == "run_time" else None

    def _cools_after_climb(self, core: Kiln) -> bool:
        """The same overshoot, but the next segment already takes the setpoint down. So it counts
        from the top of the climb, and the kiln was never hotter than that explains."""
        i, plan = core.i, core.plan
        if not cools(plan, i) or cools(plan, i - 1) or i < (core.start_segment or 1):
            return False  # the climb has to be part of this firing
        top = plan[i - 1]["target_c"]
        cold = (core.start_c or 0.0) <= top <= LOW_C
        return cold and (core.peak or 0.0) < top + MOST_OVER_C


# ---- records


def js_digests(files: list[Path]) -> list[dict[str, Any]]:
    """As the web page reads them"""
    reader = (ROOT / "web/record.js").as_uri()
    node = ["node", "--input-type=module", "--eval", READER, reader, *map(str, files)]
    found = subprocess.run(node, capture_output=True, text=True, timeout=60)
    must(found.returncode == 0, "the web page can read every record", found.stderr[-2000:])
    digests: list[dict[str, Any]] = json.loads(found.stdout)
    return digests


def check_records(folder: Path, expected: dict[int, list[dict[str, Any]]] | None = None) -> int:
    """Every record is closed, as in the contract, and reads the same in Python and in the web
    page. `expected`: the events that each must have. Returns how many there were."""
    files = sorted(folder.glob("*.jsonl"))
    for file, js in zip(files, js_digests(files) if files else [], strict=True):
        name, record = file.name, checked(folder, int(file.stem))
        log = record.log
        must(record.skipped == js["bad"] == 0, "no line is skipped", name)
        must(log.end and js["end"], "every record is closed", name)
        assert log.end
        for key, python in {
            "summary": log.end["summary"],
            "outcome": log.outcome,
            "samples": record.samples,
            "gaps": record.gaps,
            "plan": record.plan,
            "clock": record.clock,
            "shifts": [x.shift for x in log.sessions],
        }.items():
            web = js["end"]["summary"] if key == "summary" else js[key]
            same = web == python if key != "shifts" else _close(web, python)
            must(same, f"both readers agree on the {key}", f"{name}: {web} / {python}"[:2000])
        events = [{k: v for k, v in e.items() if k != "atLeast"} for e in js["events"]]
        must(events == record.events, "both readers agree on the events", name)
        unsure = [e.get("atLeast", False) for e in js["events"] if e["e"] == "restarted"]
        python = [not session.gap_known for session in log.sessions[1:]]
        must(unsure == python, "both readers agree on which gaps are known", name)
        must(_close([js["started"]], [record.started]), "both readers agree on the start", name)
        if expected is not None:
            kept = [
                {"event" if k == "e" else k: v for k, v in e.items() if k != "t"}
                for e in record.events
                if e["e"] in shapes.EVENT_FIELDS
            ]
            wanted = expected[int(file.stem)]
            must(kept == wanted, "a record has every event", f"{name}: {kept} / {wanted}")
    return len(files)


def _close(a: list[Any], b: list[Any]) -> bool:
    """The web page doesn't round these"""
    return len(a) == len(b) and all(abs(x - y) < 0.06 for x, y in zip(a, b, strict=True))


# ---- running one


def open_files() -> dict[int, str]:
    """Each with its kind and mode"""
    found = {}
    for fd in map(int, os.listdir("/dev/fd")):
        with contextlib.suppress(OSError):  # it was the listing itself, closed by now
            found[fd] = stat.filemode(os.fstat(fd).st_mode)
    return found


def left_open(before: dict[int, str]) -> list[str]:
    """What a scenario forgot to close"""
    return [f"{fd}: {mode}" for fd, mode in open_files().items() if fd not in before]


@contextlib.contextmanager
def alarm(seconds: float) -> Iterator[None]:
    def ring(*args: Any) -> None:
        raise Violation("a scenario never hangs", f"still running after {seconds:.0f} s")

    before = signal.signal(signal.SIGALRM, ring)
    signal.setitimer(signal.ITIMER_REAL, seconds, 5)  # again, if something caught the first
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def _why(e: Exception) -> tuple[str, str]:
    if isinstance(e, Violation):
        return e.invariant, e.detail
    frame = traceback.extract_tb(e.__traceback__)[-1]
    where = f"{Path(frame.filename).name}:{frame.lineno}: {frame.line}"
    return where, "".join(traceback.format_exception(e)[-6:])


def run_one(phase: str, seed: int, scratch: str | None = None) -> Result:
    """Never raises. Leaves no file, and no open one, behind."""
    result, began = Result(phase, seed), time.monotonic()
    before = None
    try:
        with alarm(HANGS_S):
            scenario = import_module(f"sim.soak.{phase}").scenario
            gc.collect()
            before = open_files()
            with tempfile.TemporaryDirectory(prefix=f"{phase}-{seed}-", dir=scratch) as folder:
                scenario(random.Random(f"{phase} {seed}"), Path(folder), result)
    except Exception as e:
        result.failure = _why(e)
    gc.collect()
    left = [] if before is None else left_open(before)
    if left and result.failure is None:
        result.failure = "every file is closed", ", ".join(left)
    result.real_s = time.monotonic() - began
    return result
