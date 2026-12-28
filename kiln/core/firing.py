"""Decides what the kiln does. No Klipper, clock, files or threads.

The caller passes in the time and the readings once a second (`tick`), then applies `outputs()`.
Behaviour is in docs/design.md, names and texts in docs/contract.md. Seconds, C and C/h.
"""

import copy
import math
from dataclasses import dataclass
from typing import Any, TypedDict

IDLE, RAMP, HOLD, COOLING, COMPLETE, FAULT = (
    "idle",
    "ramp",
    "hold",
    "cooling",
    "complete",
    "fault",
)
HEATING = (RAMP, HOLD)  # the only states in which power may be on

FAULTS = {
    "no_reading": "No thermocouple reading",
    "jumped": "The thermocouple reading jumped",
    "frozen": "The thermocouple reading is stuck",
    "too_hot": "The kiln is over its temperature limit",
    "over_setpoint": "The kiln is hotter than it should be",
    "not_heating": "The kiln is not heating",
    "not_cooling": "The kiln is not cooling with the heat off",
    "heatsink": "The SSR heatsink got too hot",
    "run_time": "The firing ran far longer than planned",
    "internal": "Something went wrong inside the controller",
}

Event = dict[str, Any]


class Refused(Exception):
    """A command that makes no sense right now. The text is for the operator."""


class Segment(TypedDict):
    rate_c_per_h: float | None  # always positive. None: as fast as it will go
    target_c: float
    hold_s: int
    label: str


class Program(TypedDict):
    """A program file with every field filled in. A manual hold has no id or rev."""

    format: int
    id: str | None
    rev: int | None
    name: str
    cone: str | None
    notes: str
    cool_to_c: float | None
    segments: list[Segment]


@dataclass(frozen=True)
class Limits:
    # What a program or command may ask for
    min_target_c: float = 20.0
    max_target_c: float = 1230.0
    nudge_c: float = 50.0  # largest total change to a program's target
    min_rate_c_per_h: float = 1.0
    max_rate_c_per_h: float = 3000.0
    max_segments: int = 20
    max_hold_s: int = 24 * 3600
    max_program_s: int = 72 * 3600
    manual_hold_s: int = 4 * 3600
    pause_max_s: int = 2 * 3600
    # Following the program
    holdback_c: float = 15.0  # a ramp's setpoint never leads the kiln by more
    arrive_c: float = 5.0  # "at temperature"
    cool_to_c: float = 100.0
    max_step_s: float = 5.0  # after a stall, carry on from here instead of catching up
    # Thermocouple
    valid_s: float = 3.0  # older than this is not a live reading, so no start
    missing_s: float = 5.0
    jump_c: float = 50.0
    frozen_s: float = 120.0
    # Faults
    max_c: float = 1250.0
    over_c: float = 30.0
    over_s: float = 60.0
    trend_min: int = 20  # minutes behind the two trend checks
    level_c_per_h: float = 10.0  # flat out and gaining less: levelled off
    proven_c: float = 870.0  # known reachable, so levelling off below it is a fault
    falling_c: float = 40.0  # flat out and losing this much in 15 min: element dead
    cooling_check_c: float = 300.0  # above this a kiln with no heat must be cooling
    heatsink_warn_c: float = 80.0
    heatsink_max_c: float = 90.0

    def shown(self) -> dict[str, float]:
        """`limits` in the status"""
        return {
            "min_target_c": self.min_target_c,
            "max_target_c": self.max_target_c,
            "nudge_c": self.nudge_c,
            "min_rate_c_per_h": self.min_rate_c_per_h,
            "max_rate_c_per_h": self.max_rate_c_per_h,
            "max_segments": self.max_segments,
            "max_hold_s": self.max_hold_s,
            "max_program_s": self.max_program_s,
            "manual_hold_s": self.manual_hold_s,
            "pause_max_s": self.pause_max_s,
            "holdback_c": self.holdback_c,
            "arrive_c": self.arrive_c,
            "heatsink_warn_c": self.heatsink_warn_c,
            "heatsink_max_c": self.heatsink_max_c,
        }


@dataclass(frozen=True)
class Outputs:
    target_c: float  # 0: heater off
    contactor: bool


def fahrenheit(c: float) -> int:
    return round(c * 9 / 5 + 32)


def cools(segments: list[Segment], i: int) -> bool:
    """Is segment i (from 0) meant as a cool? The program decides, never how hot the kiln is."""
    return i > 0 and segments[i]["target_c"] < segments[i - 1]["target_c"]


def nominal_s(segments: list[Segment], start_segment: int = 1, start_c: float = 20.0) -> float:
    """How long the heating takes if the kiln keeps up. Full speed is counted as 200 C/h. Goes
    through the segments as `_enter` does."""
    total, at = 0.0, start_c
    for i in range(start_segment - 1, len(segments)):
        s, cooling = segments[i], cools(segments, i)
        target, rate = s["target_c"], s["rate_c_per_h"] or 200.0
        past = target >= at if cooling else target <= at
        if past and not s["hold_s"]:
            continue  # nothing to do
        if past and not cooling:
            rate = 200.0  # too hot for a heating segment: it just cools
        total += abs(target - at) / rate * 3600 + s["hold_s"]
        at = target
    return total


class Kiln:
    def __init__(
        self,
        limits: Limits | None = None,
        change: int = 0,
        fault: tuple[str, str] | None = None,
    ) -> None:
        """`fault`: a (code, text) that was never cleared before a restart"""
        self.limits = limits or Limits()
        self.state = IDLE
        self.change = change
        self.now: float | None = None
        self.temp: float | None = None  # last good reading
        self.good_t = 0.0  # and when it came
        self.jumped = False  # a reading since then was thrown away as a jump
        # Kept from one firing to the next, or clearing a fault would hide a cause still there
        self.same_since = 0.0  # when the reading last changed
        self.frozen = fault is not None and fault[0] == "frozen"  # until it changes
        self.heatsink: float | None = None  # last reading
        self._events: list[Event] = []
        self._fault: tuple[str, str] | None = None
        self._clear()
        if fault:
            self.state, self._fault = FAULT, fault
            self._stop("fault")

    def _clear(self) -> None:
        """Forget the last firing"""
        self.program: Program | None = None  # as started; the recorder wants it too
        self.plan: list[Segment] = []  # with this firing's changes
        self.saved: list[Segment] = []  # the plan as the program file has it
        self.longest: list[int] = []  # each segment's longest hold so far
        self.rev: int | None = None
        self.i = 0  # current segment, from 0. Everything outside counts from 1
        self.start_segment: int | None = None
        self.start_c: float | None = None
        self.started_change: int | None = None  # the `started` event's, so it names this firing
        self.segment_start_c: float | None = None
        self.peak: float | None = None
        self.outcome: str | None = None  # finished, aborted or fault: the first one
        self.setpoint = 0.0  # means nothing unless heating
        self.falling = self.waiting = self.paused = False
        self.level: float | None = None  # where it levelled off
        self.levelled = False  # in this segment
        self.short: dict[int, tuple[float, float]] = {}  # segment: reached, wanted
        self.elapsed = self.held = self.paused_s = self.unused_s = 0.0
        self.limit_s = 0
        # Checks
        self.cool_allow = 0.0
        self.over_since: float | None = None
        self.trend: list[float] = []
        self.trend_dir, self.trend_t = 0, 0.0
        self.heatsink_warned = False

    # ---- the one place power is decided

    def outputs(self) -> Outputs:
        if self.state in HEATING:
            return Outputs(self.setpoint, True)
        return Outputs(0.0, False)

    # ---- once a second

    def tick(self, now: float, temp_c: float | None, heatsink_c: float | None = None) -> None:
        """`temp_c` is None unless a good reading came since the last tick"""
        try:
            self._tick(now, temp_c, heatsink_c)
        except Exception:
            self.fault("internal", FAULTS["internal"])  # heat off, whatever the caller does next
            raise

    def _tick(self, now: float, temp_c: float | None, heatsink_c: float | None) -> None:
        if not math.isfinite(now) or (self.now is not None and now < self.now):
            raise ValueError(f"time went from {self.now} to {now}")
        dt = 0.0 if self.now is None else now - self.now
        self.now = now
        before = self.temp
        temp = self._believe(now, temp_c)
        if heatsink_c is not None and not math.isnan(heatsink_c):
            self.heatsink = heatsink_c
        if temp is None:
            pass
        elif temp != before:
            self.same_since = now
            self.frozen = self.frozen and before is None  # the first reading is not a change
        elif now - self.same_since >= self.limits.frozen_s:
            self.frozen = True
        if temp is not None and self.peak is not None:
            self.peak = max(self.peak, temp)
        if self.state in HEATING:
            self.elapsed += dt
            self.unused_s += dt  # ticks without a reading are made up at the next one
            step = min(self.unused_s, self.limits.max_step_s)
            code = self._check(now, step, temp, heatsink_c)
            if code:
                self.fault(code, FAULTS[code])
            elif temp is not None:
                self.unused_s = 0.0
                self._advance(step, temp)
        elif temp is None:
            pass
        elif self.state == COOLING and temp <= self._cool_to():
            self._emit("cool_enough")
            self.state = COMPLETE if self.outcome == "finished" else IDLE
        elif self.state == IDLE and before is None and temp > self._cool_to():
            self.state = COOLING  # restarted with a hot kiln

    def _believe(self, now: float, temp_c: float | None) -> float | None:
        """The reading, or None if it can't be true. Exactly 0 is what a dead data line gives. No
        kiln jumps, so one wild reading is ignored; if they last, that is a fault."""
        if temp_c is None or temp_c == 0 or not math.isfinite(temp_c):
            return None
        jump = self.temp is not None and abs(temp_c - self.temp) > self.limits.jump_c
        # With no heat on, believe it in the end, or the kiln could never be used again
        if jump and (self.state in HEATING or now - self.good_t <= self.limits.missing_s):
            self.jumped = True
            return None
        self.temp, self.good_t, self.jumped = temp_c, now, False
        return temp_c

    def _valid(self) -> bool:
        """Is the last good reading recent enough to start on?"""
        if self.temp is None or self.now is None:
            return False
        return self.now - self.good_t <= self.limits.valid_s

    def _cool_to(self) -> float:
        own = self.program["cool_to_c"] if self.program else None
        return self.limits.cool_to_c if own is None else own

    # ---- progress through the program

    def _here(self) -> float:
        """The kiln's temperature as a setpoint: never 0 or below, which would mean 'off'"""
        assert self.temp is not None
        return min(max(self.temp, 1.0), self.limits.max_target_c)

    def _goal(self) -> float:
        target = self.plan[self.i]["target_c"]
        return target if self.level is None else min(target, self.level)

    def _advance(self, dt: float, temp: float) -> None:
        if self.paused:
            self.paused_s += dt
            if self.paused_s >= self.limits.pause_max_s:
                self._resume(auto=True)
            return
        if self.state == RAMP:
            self._ramp(dt, temp)
        else:
            self.waiting = abs(temp - self._goal()) > self.limits.arrive_c
            if not self.waiting:
                self.held += dt
        if self.state == HOLD and self.held >= self.plan[self.i]["hold_s"]:
            self._next()

    def _ramp(self, dt: float, temp: float) -> None:
        """Move the setpoint at the segment's rate, but never far ahead of the kiln"""
        goal, old = self._goal(), self.setpoint
        lead, near = self.limits.holdback_c, self.limits.arrive_c
        rate = self.plan[self.i]["rate_c_per_h"]
        if self.falling and not cools(self.plan, self.i):
            rate = None  # hotter than a heating segment wants: just let it cool
        step = math.inf if rate is None else rate * dt / 3600
        if self.falling:
            want = max(goal, old - step)
            self.setpoint = max(goal, min(old, max(want, temp - lead)))
            there = temp <= goal + near
        else:
            want = min(goal, old + step)
            self.setpoint = min(goal, max(old, min(want, temp + lead)))
            there = temp >= goal - near
        if self.plan[self.i]["hold_s"]:  # a hold starts at temperature, not somewhere past it
            there = abs(temp - goal) <= near
        arrived = self.setpoint == goal
        self.waiting = abs(self.setpoint - want) > 1e-6 or (arrived and not there)
        if arrived and there:
            self._begin_hold()

    def _begin_hold(self) -> None:
        self.state, self.held, self.waiting = HOLD, 0.0, False
        self.setpoint = self._goal()
        if self.plan[self.i]["hold_s"]:
            self._emit("hold_started")

    def _next(self) -> None:
        if self.i + 1 < len(self.plan):
            self._enter(self.i + 1)
        else:
            self._emit("heating_done")
            self._end("finished")

    def _enter(self, i: int) -> None:
        """Every segment starts from where the kiln is, not from where it should be"""
        s, cooling = self.plan[i], cools(self.plan, i)
        if i == 0 or s["target_c"] > self.plan[i - 1]["target_c"]:
            self.level = None  # a higher target gets its own try
        assert self.temp is not None
        at = self._here()
        if self.state == HOLD and abs(self.setpoint - at) <= self.limits.holdback_c:
            at = self.setpoint
        self.i, self.held, self.waiting, self.levelled = i, 0.0, False, False
        self.state, self.setpoint, self.segment_start_c = RAMP, at, at
        goal = self._goal()
        # `at` can be on the goal with the kiln still above it: 1240 for 1230, or drift in a pause
        self.falling = goal < (self.temp if at == goal else at)
        if s["target_c"] - goal > self.limits.arrive_c:
            self.short[i + 1] = (goal, s["target_c"])
        self._emit("segment_started")
        past = at <= goal if cooling else at >= goal
        if past and not s["hold_s"]:
            self._next()  # nothing to do
        elif past and abs(self.temp - goal) <= self.limits.arrive_c:
            self._begin_hold()

    def _end(self, outcome: str) -> None:
        """Heat off. A finished firing is 'cooling' until the next tick even if already cool, so
        that `cool_enough` is always sent."""
        self.state = COOLING if outcome == "finished" or self._hot() else IDLE
        self._stop(outcome)

    def _stop(self, outcome: str) -> None:
        self.outcome = self.outcome or outcome
        self.paused = self.waiting = self.falling = False
        self.level = None

    def _hot(self) -> bool:
        return self.temp is not None and self.temp > self._cool_to()

    # ---- checks, only while heating. Each returns a fault code or None

    def _check(
        self,
        now: float,
        dt: float,
        temp: float | None,
        heatsink: float | None,
    ) -> str | None:
        lim = self.limits
        if heatsink is not None:
            if heatsink > lim.heatsink_max_c:
                return "heatsink"
            if heatsink > lim.heatsink_warn_c and not self.heatsink_warned:
                self.heatsink_warned = True
                self._emit("warning", code="heatsink", heatsink_c=round(heatsink, 1))
        if temp is None:
            if now - self.good_t >= lim.missing_s:
                return "jumped" if self.jumped else "no_reading"
        elif temp > lim.max_c:
            return "too_hot"
        elif self.frozen:
            return "frozen"
        if round(self.elapsed) >= self.limit_s:
            return "run_time"
        if temp is None:
            return None
        return self._check_over(now, dt, temp) or self._check_trend(now, temp)

    def _check_over(self, now: float, dt: float, temp: float) -> str | None:
        """Hotter than the setpoint, or, while the kiln comes down to it, than a level that follows
        the kiln down with a 15 min lag. Then opening the lid for a moment doesn't look like
        heating afterwards. That level only rises to where the kiln has been while asked to: not
        to a setpoint it never reached, nor after a kiln that heats by itself."""
        if temp < self.cool_allow:
            self.cool_allow += (temp - self.cool_allow) * min(1.0, dt / 900)
        self.cool_allow = max(self.cool_allow, min(temp, self.setpoint))
        if temp <= max(self.setpoint, self.cool_allow) + self.limits.over_c:
            self.over_since = None
        elif self.over_since is None:
            self.over_since = now
        elif now - self.over_since >= self.limits.over_s:
            return "over_setpoint"
        return None

    def _check_trend(self, now: float, temp: float) -> str | None:
        """Flat out for 20 minutes: is it gaining? Heat off for 20 minutes: is it losing? Compares
        the best of the last 5 minutes with the best of the first 5, so that a quick look inside
        doesn't count."""
        lim = self.limits
        lag = self.setpoint - temp
        direction = 1 if lag > lim.arrive_c else -1 if lag < -lim.arrive_c else 0
        if direction != self.trend_dir:
            self.trend, self.trend_dir, self.trend_t = [], direction, now
        if not direction or now < self.trend_t:
            return None
        self.trend_t = now + 60
        self.trend = [*self.trend, temp][-lim.trend_min - 1 :]
        if len(self.trend) <= lim.trend_min:
            return None
        hours = (len(self.trend) - 5) / 60
        gain = max(self.trend[-5:]) - max(self.trend[:5])
        lately = self.trend[-1] - self.trend[-6]
        if direction < 0:
            stuck = gain > -lim.level_c_per_h * hours and temp > lim.cooling_check_c
            return "not_cooling" if stuck else None
        if gain < -lim.falling_c and lately < 0:
            return "not_heating"
        if self.state == RAMP and self.falling and self.setpoint > self._goal():
            return None  # behind a cool that is still going on
        if gain < lim.level_c_per_h * hours and lately < lim.level_c_per_h * 5 / 60:
            if temp <= lim.proven_c:
                return "not_heating"
            if not self.paused:  # a paused kiln isn't trying to get anywhere
                self._level_off(round(max(self.trend[-5:]), 1))
        return None

    def _level_off(self, level: float) -> None:
        target = self.plan[self.i]["target_c"]
        self._emit("levelled_off", target_c=target, reached_c=level, again=self.levelled)
        self.level, self.levelled = level, True
        self.short[self.i + 1] = (level, target)
        if self.state == RAMP:
            self._begin_hold()
        else:
            self.setpoint = self._goal()
        self.trend_dir = 0

    # ---- commands

    def _need_ready(self) -> None:
        if self.state in HEATING:
            raise Refused("A firing is already running")
        if self.state == FAULT:
            raise Refused("Clear the fault first")
        if not self._valid():
            raise Refused("No thermocouple reading")
        assert self.temp is not None
        if self.frozen:
            raise Refused("Thermocouple reading is stuck")
        if self.temp > self.limits.max_c:
            raise Refused("Kiln over its limit")
        if self.heatsink is not None and self.heatsink > self.limits.heatsink_max_c:
            raise Refused("SSR heatsink too hot")

    def _need_firing(self) -> None:
        if self.state not in HEATING:
            raise Refused("No firing is running")

    def start(self, program: Program, segment: int = 1) -> None:
        """`program` has passed programs.check and has every field"""
        self._need_ready()
        if not 1 <= segment <= len(program["segments"]):
            raise Refused(f"No segment {segment}")
        assert self.temp is not None
        self._clear()
        self.program = copy.deepcopy(program)
        self.plan = copy.deepcopy(program["segments"])
        self.saved = copy.deepcopy(program["segments"])
        self.longest = [s["hold_s"] for s in self.plan]
        self.rev = program["rev"]
        self.i, self.start_segment = segment - 1, segment
        self.start_c, self.peak = round(self.temp, 1), self.temp
        self.limit_s = round(3 * 3600 + 1.5 * nominal_s(self.plan, segment, self.start_c))
        self.state, self.setpoint = RAMP, self._here()
        self.cool_allow = self.temp
        self._emit("started", program=program["id"], name=program["name"], rev=self.rev)
        self.started_change = self.change
        self._enter(self.i)

    def manual(self, target_c: float, hold_s: float | None = None) -> None:
        """Go to a temperature and stay there: an ordinary program of one segment"""
        self._need_ready()
        lim = self.limits
        lo, hi = lim.min_target_c, lim.max_target_c
        if not lo <= target_c <= hi:
            raise Refused(f"Target must be {fahrenheit(lo)} to {fahrenheit(hi)}°F")
        hold = lim.manual_hold_s if hold_s is None else hold_s
        if not 1 <= hold <= lim.max_hold_s:
            raise Refused(f"Hold must be 1 second to {lim.max_hold_s // 3600} hours")
        segment = Segment(
            rate_c_per_h=None, target_c=round(target_c, 2), hold_s=round(hold), label=""
        )
        self.start(
            Program(
                format=1,
                id=None,
                rev=None,
                name="Manual",
                cone=None,
                notes="",
                cool_to_c=None,
                segments=[segment],
            )
        )

    def abort(self, reason: str) -> None:
        if self.state in HEATING:
            self._emit("aborted", reason=reason)
            self._end("aborted")

    def pause(self) -> None:
        self._need_firing()
        if self.paused:
            return
        self.paused, self.paused_s, self.waiting = True, 0.0, False
        here, goal = self._here(), self._goal()
        if self.state == RAMP:  # stay at this temperature, but don't pass the end of the ramp
            self.setpoint = max(here, goal) if self.falling else min(here, goal)
        elif abs(here - self.setpoint) > self.limits.arrive_c:
            self.setpoint = here
        self.trend_dir = 0
        self._emit("paused")

    def resume(self) -> None:
        self._need_firing()
        if self.paused:
            self._resume(auto=False)

    def _resume(self, auto: bool) -> None:
        self.paused = False
        if self.state == HOLD:
            self.setpoint = self._goal()
        self.trend_dir = 0
        self._emit("resumed", auto=auto)

    def skip(self) -> None:
        """Leave this segment now. The next one starts from the present temperature."""
        self._need_firing()
        self.paused = False
        self._emit("skipped")
        self._next()

    def adjust_hold(self, delta_s: float) -> None:
        """Lengthen or shorten this segment's hold, before or during it"""
        self._need_firing()
        if not math.isfinite(delta_s):
            raise Refused("delta_s must be a number")
        s = self.plan[self.i]
        old, served = s["hold_s"], int(self.held)
        new = max(served, round(min(self.limits.max_hold_s, old + delta_s)))
        if new == old:
            return
        s["hold_s"] = new
        # Only a new longest hold extends the limit, or a firing could be kept going for ever
        self.limit_s += max(0, new - self.longest[self.i])
        self.longest[self.i] = max(self.longest[self.i], new)
        self._emit("adjusted", what="hold_s", old=old, new=new, plan=self._plan())
        if self.state == HOLD and self.held >= new:  # over now, even if paused
            self.paused = False
            self._next()

    def adjust_target(self, delta_c: float) -> None:
        self._need_firing()
        s = self.plan[self.i]
        lo, hi = self._target_range()
        old, new = s["target_c"], round(s["target_c"] + delta_c, 2)
        if not lo <= new <= hi:
            raise Refused(f"Target must stay between {fahrenheit(lo)} and {fahrenheit(hi)}°F")
        if new == old:
            return
        s["target_c"] = new
        self.level, self.trend_dir = None, 0  # asked again, so try again
        if self.state == RAMP:
            if abs(new - self.setpoint) > 0.01:
                self.falling = new < self.setpoint
        elif not self.paused:
            self.setpoint = new
        self._emit("adjusted", what="target_c", old=old, new=new, plan=self._plan())

    def _target_range(self) -> tuple[float, float]:
        assert self.program is not None
        lo, hi = self.limits.min_target_c, self.limits.max_target_c
        if self.program["id"] is None:
            return lo, hi  # a manual hold can go anywhere
        started = self.program["segments"][self.i]["target_c"]
        lo, hi = max(lo, started - self.limits.nudge_c), min(hi, started + self.limits.nudge_c)
        if self.state == RAMP:  # a ramp can't be turned round
            if self.falling:
                hi = min(hi, self.setpoint)
            else:
                lo = max(lo, self.setpoint)
        if lo > hi:  # cooling to a level far below the target: no other target is possible
            lo = hi = self.plan[self.i]["target_c"]
        return round(lo, 2), round(hi, 2)

    def mark_saved(
        self,
        new_rev: int,
        segments: list[Segment] | None = None,
        started_change: int | None = None,
    ) -> None:
        """The plan is now in the program file. If anything could have happened since the save
        began, pass the segments that were written, and `started_change` as it was then: a save
        that belongs to an earlier firing is ignored, and a manual hold has no file."""
        if self.program is None or self.program["id"] is None:
            return
        if started_change not in (None, self.started_change):
            return
        self.rev = new_rev
        self.saved = self._plan() if segments is None else copy.deepcopy(segments)

    def fault(self, code: str, text: str) -> None:
        """Also for the layer's own faults. The first cause is kept."""
        if self.state == FAULT:
            return
        setpoint = round(self.setpoint, 2) if self.state in HEATING else None
        self.state, self._fault = FAULT, (code, text)  # heat off before anything can go wrong
        self._stop("fault")
        self._emit("faulted", code=code, text=text, setpoint_c=setpoint)

    @property
    def fault_code(self) -> str | None:
        return self._fault[0] if self._fault else None

    @property
    def fault_text(self) -> str | None:
        return self._fault[1] if self._fault else None

    def clear_fault(self) -> None:
        if self.state != FAULT:
            raise Refused("There is no fault")
        self.state, self._fault = COOLING if self._hot() else IDLE, None
        self._emit("fault_cleared")

    def acknowledge(self, interrupted: bool = False) -> None:
        """`interrupted`: the layer is showing a firing that a restart ended, which this puts away
        too. The layer clears it; the event has to come from here."""
        if self.state == COMPLETE:
            self.state = IDLE
        elif not interrupted or self.state == FAULT:
            return
        self._emit("acknowledged")

    # ---- reporting

    def drain_events(self) -> list[Event]:
        """Everything since the last call, oldest first"""
        events, self._events = self._events, []
        return events

    def _emit(self, name: str, /, **detail: Any) -> None:
        self.change += 1  # with every event, never with a reading
        event = {
            "event": name,
            "change": self.change,
            "elapsed_s": round(self.elapsed),
            "temp_c": _round(self.temp, 2),
            "setpoint_c": round(self.setpoint, 2) if self.state in HEATING else None,
            "segment": self.i + 1 if self.program else None,
        }
        self._events.append({**event, **detail})

    def _plan(self) -> list[Segment]:
        return [s.copy() for s in self.plan]

    def changed(self) -> bool:
        return self.plan != self.saved

    def _actions(self) -> list[str]:
        if self.state in HEATING:
            pause = "resume" if self.paused else "pause"
            actions = ["abort", "skip", "adjust_hold", "adjust_target", pause]
        elif self.state == FAULT:
            actions = ["clear_fault"]
        else:
            actions = ["acknowledge"] if self.state == COMPLETE else []
            actions += ["start", "manual"] if self._valid() else []
        if self.changed() and self.program and self.program["id"] is not None:
            actions.append("save_changes")
        return actions

    def status(self) -> dict[str, Any]:
        """The keys under "The firing" in docs/contract.md. A new object every time."""
        heating, p = self.state in HEATING, self.program
        hold_left = pause_left = 0
        if heating:
            hold_left = max(0, round(self.plan[self.i]["hold_s"] - self.held))
        if self.paused:
            pause_left = max(1, math.ceil(self.limits.pause_max_s - self.paused_s))
        level = self.level
        if level is not None and level >= self.plan[self.i]["target_c"]:
            level = None  # this segment doesn't ask for more than the kiln can give
        return {
            "state": self.state,
            "waiting": self.waiting,
            "paused": self.paused,
            "change": self.change,
            "actions": self._actions(),
            "target_range_c": list(self._target_range()) if heating else None,
            "pause_left_s": pause_left,
            "levelled_off_c": level,
            "outcome": self.outcome,
            "program": p["id"] if p else None,
            "name": p["name"] if p else None,
            "cone": p["cone"] if p else None,
            "rev": self.rev,
            "start_segment": self.start_segment,
            "start_c": self.start_c,
            "segment": self.i + 1 if p else None,
            "plan": self._plan(),
            "short": [
                {"segment": n, "reached_c": reached, "wanted_c": wanted}
                for n, (reached, wanted) in sorted(self.short.items())
            ],
            "changed": self.changed(),
            "cooling_ramp": self.state == RAMP and self.falling,
            "segment_start_c": _round(self.segment_start_c, 2),
            "setpoint_c": round(self.setpoint, 2) if heating else None,
            "temp_c": _round(self.temp, 2),
            "peak_c": _round(self.peak, 1),
            "elapsed_s": round(self.elapsed),
            "hold_left_s": hold_left,
            "limit_s": self.limit_s,
            "cool_to_c": self._cool_to(),
            "fault": {"code": self._fault[0], "text": self._fault[1]} if self._fault else None,
        }


def _round(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)
