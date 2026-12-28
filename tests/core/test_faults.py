"""Everything that must stop a firing, everything that must not, and the failures known from the
macros and the first prototype"""

import itertools
import json
import random
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from kiln.core.firing import FAULTS, HEATING, Kiln, Limits, Outputs, Refused
from sim.plant import KILNS, Plant, Run, dead_line, frozen_at, off_by, open_circuit
from tests.contract import shapes as s

from .helpers import ROOT, at, check_events, check_status, firing, program, seg

FITTED = ["strong", "stronger", "weak"]


def trip(run: Run, code: str, within_s: float) -> float:
    """Wait for this fault, and check that it holds until cleared. Returns the seconds it took."""
    start = run.now
    run.until(lambda k: k.state == "fault", within_s)
    took = run.now - start
    k = check_status(run.kiln)
    assert k["fault"] == {"code": code, "text": FAULTS[code]}
    assert k["outcome"] == "fault"
    assert run.kiln.outputs() == Outputs(0, False)
    event = run.named("faulted")[-1]
    assert event["code"] == code and event["setpoint_c"] is not None
    run.wait(30)
    with pytest.raises(Refused, match="Clear the fault first"):
        run.kiln.manual(100)
    run.kiln.clear_fault()
    k = check_status(run.kiln)
    assert k["state"] in ("cooling", "idle") and k["outcome"] == "fault"
    assert not run.kiln.outputs().contactor
    check_events(run.events + run.kiln.drain_events())
    return took


def test_every_fault_has_a_text() -> None:
    assert set(FAULTS) == s.FAULTS
    assert not [t for t in FAULTS.values() if t.endswith(".") or "\n" in t]


# ---- the thermocouple


@pytest.mark.parametrize("sensor", [open_circuit, dead_line, frozen_at(float("nan"))])
def test_no_reading_for_5_seconds(sensor: Callable[[Run, float], float | None]) -> None:
    run = firing()
    run.wait(60)
    last = run.kiln.temp
    run.sensor = sensor
    run.wait(4)
    assert run.kiln.state == "ramp"
    run.wait(1)
    k = check_status(run.kiln)
    assert k["fault"]["code"] == "no_reading"
    assert k["temp_c"] == pytest.approx(last, abs=0.01)  # the last good one, never 0
    trip(run, "no_reading", 1)


def test_a_glitch_shorter_than_5_seconds_is_ignored() -> None:
    run = firing()
    glitches = [open_circuit, dead_line, off_by(400), off_by(-300)]
    for n in range(200):
        run.sensor = glitches[n % 4]
        run.wait(4)
        run.sensor = None
        run.wait(3)
    assert run.kiln.state == "ramp"


@pytest.mark.parametrize("delta", [-300, 60, 300])
def test_jump(delta: float) -> None:
    run = firing(seg(100, 910, 7200))
    run.wait(60)
    run.sensor = off_by(delta)
    assert trip(run, "jumped", 10) == pytest.approx(5, abs=1)


@pytest.mark.parametrize("step", [1.0, 1.7, 2.4])
def test_a_jump_is_never_believed_while_heating(step: float) -> None:
    """Whatever the ticks' timing"""
    kiln = Kiln()
    kiln.tick(0, 900)
    kiln.start(program(seg(100, 1000)))
    now = 0.0
    while kiln.state in HEATING:
        now += step
        kiln.tick(now, 600)
        assert kiln.temp == 900
    assert kiln.status()["fault"]["code"] == "jumped" and now < 5 + step


def test_a_jump_is_believed_in_the_end_with_no_heat_on() -> None:
    run = at(500)
    run.sensor = off_by(-300)
    run.wait(4)
    assert run.kiln.temp == pytest.approx(500, abs=8)
    assert "start" not in check_status(run.kiln)["actions"]  # over 3 s old by now
    run.wait(4)
    assert run.kiln.temp == pytest.approx(200, abs=8)
    assert "start" in check_status(run.kiln)["actions"]


@pytest.mark.parametrize("bad", [None, 0.0])
def test_no_start_without_a_reading(bad: float | None) -> None:
    kiln = Kiln()

    def start() -> None:
        kiln.start(program(seg(None, 500)))

    def manual() -> None:
        kiln.manual(500)

    for begin in (start, manual):
        with pytest.raises(Refused, match="No thermocouple reading"):
            begin()  # before the first tick
        for t in range(3):
            kiln.tick((kiln.now or 0) + t, bad)
        with pytest.raises(Refused, match="No thermocouple reading"):
            begin()
    assert check_status(kiln)["temp_c"] is None


def test_a_reading_is_good_for_starting_for_3_seconds() -> None:
    kiln = Kiln()
    kiln.tick(0, 21)
    kiln.tick(3, None)
    assert "start" in kiln.status()["actions"]
    kiln.tick(3.1, None)
    assert kiln.status()["actions"] == []
    with pytest.raises(Refused, match="No thermocouple reading"):
        kiln.manual(500)


def test_frozen_reading_in_a_ramp() -> None:
    run = firing()
    run.wait(300)
    run.sensor = frozen_at(run.kiln.temp or 0)
    assert trip(run, "frozen", 200) == pytest.approx(120, abs=3)


def test_frozen_reading_during_a_hold() -> None:
    """Known failure. It looks perfect: exactly at the setpoint, for ever."""
    run = at(1000)
    run.kiln.start(program(seg(None, 1000, 6 * 3600)))
    run.until(lambda k: k.state == "hold").wait(300)
    run.sensor = frozen_at(1000.0)
    assert trip(run, "frozen", 200) == pytest.approx(120, abs=3)


# ---- too much heat


def test_too_hot() -> None:
    run = firing()
    run.kiln.limits = replace(Limits(), max_c=905)
    trip(run, "too_hot", 3600)


@pytest.mark.parametrize("over", [29, 31])
def test_over_setpoint_is_30_degrees_for_a_minute(over: float) -> None:
    kiln = Kiln()
    kiln.tick(0, 600)
    kiln.start(program(seg(None, 600, 3600)))
    for t in range(1, 300):
        kiln.tick(t, 600 + over * min(1, t / 60) + 0.01 * (t % 2))
    code = (kiln.status()["fault"] or {}).get("code")
    assert code == ("over_setpoint" if over > 30 else None)
    assert over < 30 or 110 <= kiln.elapsed <= 125


@pytest.mark.parametrize("kiln", FITTED)
@pytest.mark.parametrize("temp", [100, 600, 1000])
def test_welded_ssr_in_a_hold(kiln: str, temp: float) -> None:
    run = at(temp, kiln)
    run.kiln.start(program(seg(None, temp, 6 * 3600)))
    run.wait(300)
    run.plant.leak = 1.0
    trip(run, "over_setpoint", 3600)
    assert run.plant.thermocouple < temp + 90


@pytest.mark.parametrize("kiln", FITTED)
def test_welded_ssr_in_a_controlled_cool(kiln: str) -> None:
    run = at(1000, kiln)
    run.kiln.start(program(seg(100, 1010, 60), seg(50, 700)))
    run.until(lambda k: k.i == 1).wait(1800)
    run.plant.leak = 1.0
    trip(run, "over_setpoint", 3600)


def test_welded_ssr_after_a_long_cool_is_judged_from_there() -> None:
    """Not from how hot the firing once was"""
    run = at(1000)
    run.kiln.start(program(seg(None, 1000, 60), seg(None, 600, 6 * 3600)))
    run.until(lambda k: k.i == 1 and k.state == "hold").wait(3600)
    run.plant.leak = 1.0
    trip(run, "over_setpoint", 3600)
    assert run.plant.thermocouple < 690


def test_welded_ssr_at_100_degrees_is_caught_fast() -> None:
    """There is no lowest temperature for this check"""
    run = at(100)
    run.kiln.start(program(seg(None, 100, 6 * 3600)))
    run.wait(300)
    run.plant.leak = 1.0
    assert trip(run, "over_setpoint", 3600) < 300


@pytest.mark.parametrize("kiln", KILNS)
def test_flat_out_to_200_fahrenheit_from_cold(kiln: str) -> None:
    """Expected: the two strongest kilns overshoot by over 30 C for more than a minute"""
    run = at(22, kiln)
    run.kiln.manual(93.33)
    if kiln in ("strong", "stronger"):
        trip(run, "over_setpoint", 900)
    else:
        run.heat()
        assert run.kiln.outcome == "finished", run.kiln.status()


@pytest.mark.parametrize(("manual", "up"), [(False, 50), (True, 600)])
def test_welded_ssr_after_a_target_raised_for_a_moment(manual: bool, up: float) -> None:
    """The kiln never got there, so nothing up there is allowed afterwards"""
    run = at(600)
    if manual:
        run.kiln.manual(600, 6 * 3600)
    else:
        run.kiln.start(program(seg(None, 600, 6 * 3600)))
    run.wait(300)
    run.plant.leak = 1.0
    run.kiln.adjust_target(up)
    run.wait(3)
    run.kiln.adjust_target(-up)
    assert run.kiln.cool_allow < 610
    assert trip(run, "over_setpoint", 1800) < 1200
    assert run.plant.thermocouple < 650


def test_target_lowered_from_where_the_kiln_has_been() -> None:
    """Cooling from a temperature really reached is no fault"""
    run = at(600)
    run.kiln.manual(600, 3600)
    run.wait(60)
    run.kiln.adjust_target(200)
    run.until(lambda k: not k.waiting and k.setpoint == 800)
    run.kiln.adjust_target(-200)
    run.heat()
    assert run.kiln.outcome == "finished", run.kiln.status()


def test_kiln_that_will_not_cool() -> None:
    """Known failure: the old runner waited for ever with the contactor closed"""
    run = at(1000, soak_s=3600)
    run.kiln.start(program(seg(60, 1000, 60), seg(200, 760)))
    run.until(lambda k: k.i == 1)
    # An SSR leaking just enough to keep the kiln where it is
    low, high = 0.0, 1.0
    for _ in range(12):
        run.plant.leak = (low + high) / 2
        probe = Plant(run.plant.model, 0)
        probe.__dict__.update({**run.plant.__dict__, "brick": list(run.plant.brick)})
        for _ in range(1500):
            probe.step(0.0)
        if probe.thermocouple > 1000:
            high = run.plant.leak
        else:
            low = run.plant.leak
    took = trip(run, "not_cooling", 3 * 3600)
    assert took > 1100
    assert run.plant.thermocouple < 1010


# ---- too little heat


def test_dead_element_when_hot() -> None:
    run = firing(temp=1000)
    run.wait(300)
    run.plant.dead = True
    trip(run, "not_heating", 2400)


def test_dead_element_from_cold() -> None:
    run = Run(Plant(KILNS["strong"]))
    run.plant.dead = True
    run.kiln.start(program(seg(33.33, 93.33, 21600)))
    trip(run, "not_heating", 5000)


def test_dead_element_at_the_end_of_a_cool() -> None:
    """Too cold for the hold to start, so the cool isn't over, but it isn't going on either"""
    kiln = Kiln()
    kiln.tick(0, 620)
    kiln.start(program(seg(None, 700), seg(100, 600, 3600)), 2)
    for t in range(1, 7200):  # 10 C too cold before the cool ends, losing 4 C/h
        kiln.tick(t, max(590.0, 620 - t / 2) - t / 1000 + 0.01 * (t % 2))
        if kiln.state not in HEATING:
            break
    assert kiln.status()["fault"]["code"] == "not_heating"


def test_dead_element_while_levelled_off() -> None:
    run = at(1100, "weak")
    run.kiln.start(program(seg(60, 1204, 6 * 3600)))
    run.until(lambda k: k.level is not None).wait(600)
    run.plant.dead = True
    trip(run, "not_heating", 2400)


def test_dead_element_far_above_870() -> None:
    """Falling this fast is not levelling off, however hot the kiln still is"""
    kiln = Kiln()
    kiln.tick(0, 1220)
    kiln.start(program(seg(None, 1220, 6 * 3600)))
    for t in range(1, 1500):
        kiln.tick(t, 1220 - 200 * t / 3600 + 0.01 * (t % 2))
    assert kiln.status()["fault"]["code"] == "not_heating"
    assert "levelled_off" not in [e["event"] for e in kiln.drain_events()]


def test_a_kiln_far_too_weak_is_not_levelling_off() -> None:
    run = Run(Plant(replace(KILNS["strong"], power=0.5)))
    run.kiln.start(program(seg(194.44, 1148.89, 900)))
    trip(run, "not_heating", 30 * 3600)
    assert (run.kiln.peak or 0) < 870


# ---- the rest


def test_heatsink_warns_once_then_stops() -> None:
    run = firing(seg(None, 1200, 7200))
    run.plant.heatsink_rise = 80
    run.until(lambda k: k.state == "fault", 7200)
    warnings = run.named("warning")
    assert len(warnings) == 1
    assert warnings[0]["code"] == "heatsink" and 80 <= warnings[0]["heatsink_c"] < 81
    assert run.plant.heatsink == pytest.approx(90, abs=0.2)
    trip(run, "heatsink", 1)


def test_heatsink_is_checked_without_a_kiln_reading() -> None:
    run = firing()
    run.sensor = open_circuit
    run.plant.heatsink = 95
    run.wait(1)
    assert run.kiln.status()["fault"]["code"] == "heatsink"


@pytest.mark.parametrize(("heatsink", "warned", "state"), [(80, 0, "ramp"), (90, 1, "ramp")])
def test_heatsink_limits(heatsink: float, warned: int, state: str) -> None:
    kiln = Kiln()
    kiln.tick(0, 900, heatsink)
    kiln.start(program(seg(100, 1000)))
    kiln.tick(1, 900.1, heatsink)
    kiln.tick(2, 900.2, heatsink)
    assert [e["event"] for e in kiln.drain_events()].count("warning") == warned
    assert kiln.state == state


@pytest.mark.parametrize(
    ("code", "text"),
    [
        ("frozen", "Thermocouple reading is stuck"),
        ("too_hot", "Kiln over its limit"),
        ("heatsink", "SSR heatsink too hot"),
    ],
)
def test_no_heat_after_clearing_a_fault_whose_cause_is_still_there(code: str, text: str) -> None:
    kiln, now = Kiln(), 0.0

    def tick(temp: float | None, heatsink: float | None = 40) -> None:
        nonlocal now
        now += 1
        kiln.tick(now, temp, heatsink)

    def refused() -> None:
        """Straight after the command, with no tick in between"""
        commands: list[Callable[[], None]] = [
            lambda: kiln.start(program(seg(None, 1200))),
            lambda: kiln.manual(1200),
        ]
        for begin in commands:
            with pytest.raises(Refused) as e:
                begin()
            assert str(e.value) == text
            assert kiln.outputs() == Outputs(0.0, False)

    def bad() -> None:
        if code == "heatsink":
            tick(1220 + now % 2, 95)
        else:
            tick(1251 + now % 2 if code == "too_hot" else 1220)

    tick(1220)
    kiln.manual(1220)
    if code == "too_hot":
        tick(1240)
    while kiln.state in HEATING:
        bad()
    assert kiln.status()["fault"]["code"] == code
    kiln.clear_fault()
    refused()
    for _ in range(300):  # nor does waiting help
        bad()
    refused()
    tick(None, None)  # and no news is not good news
    refused()

    tick(1219.5)
    kiln.manual(1200)
    assert kiln.outputs().contactor
    tick(1219.6)
    assert kiln.state in HEATING


def test_a_reading_already_stuck_before_the_start() -> None:
    kiln = Kiln()
    for t in range(121):
        kiln.tick(t, 21.0)
    with pytest.raises(Refused, match="Thermocouple reading is stuck"):
        kiln.manual(500)
    # Not refused yet, but the time before the start counts
    kiln = Kiln()
    for t in range(100):
        kiln.tick(t, 21.0)
    kiln.manual(500)
    while kiln.state in HEATING:
        t += 1
        kiln.tick(t, 21.0)
    assert (kiln.status()["fault"]["code"], t) == ("frozen", 120)


def test_a_stuck_reading_is_remembered_with_its_fault() -> None:
    """After a restart the first reading may be the same stuck one"""
    kiln = Kiln(fault=("frozen", FAULTS["frozen"]))
    kiln.tick(0, 600)
    kiln.tick(1, 600)
    kiln.clear_fault()
    with pytest.raises(Refused, match="Thermocouple reading is stuck"):
        kiln.manual(500)
    kiln.tick(2, 600.1)
    kiln.manual(500)


def test_simulated_heater_repeats_the_last_reading() -> None:
    """As Klipper's does. A missing reading is not a cold kiln."""
    run = at(1000, soak_s=3600)
    run.kiln.start(program(seg(None, 1000), seg(None, 700)), 2)
    run.wait(60)
    assert not run.on
    run.sensor = open_circuit
    for _ in range(4):
        run.tick()
        assert run.kiln.state == "ramp" and not run.on


def test_run_time() -> None:
    run = firing(seg(50, 1100))
    run.kiln.limit_s = 600
    assert trip(run, "run_time", 700) == pytest.approx(600, abs=2)
    assert run.kiln.status()["elapsed_s"] == 600


def test_the_first_fault_is_kept() -> None:
    run = firing()
    run.kiln.fault("no_reading", "The board stopped answering")
    run.kiln.fault("internal", "x")
    assert run.kiln.status()["fault"]["text"] == "The board stopped answering"
    assert len(run.named("faulted")) == 1


def test_a_fault_after_the_heating_keeps_the_outcome() -> None:
    run = at(500)
    run.kiln.start(program(seg(None, 500, 10)))
    run.heat()
    run.kiln.fault("internal", "x")
    k = check_status(run.kiln)
    assert (k["state"], k["outcome"]) == ("fault", "finished")
    assert run.named("faulted")[0]["setpoint_c"] is None
    run.kiln.clear_fault()
    run.until(lambda k: k.state != "cooling")
    assert run.kiln.state == "complete"


# ---- known failures from the macros and the first prototype


def test_exception_in_the_control_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """The heat is off even if the caller does nothing about it"""
    run = firing()
    run.wait(60)

    def broken(*_: Any) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr(run.kiln, "_check_trend", broken)
    with pytest.raises(ZeroDivisionError):  # for the log
        run.tick()
    assert run.kiln.outputs() == Outputs(0, False)
    run.kiln.fault("internal", "the layer's own wording")  # as the layer will; changes nothing
    trip(run, "internal", 1)


@pytest.mark.parametrize("now", [999.0, float("nan")])
def test_a_broken_clock_stops_the_firing(now: float) -> None:
    run = firing()
    with pytest.raises(ValueError):
        run.kiln.tick(now, 900)
    assert run.kiln.status()["fault"]["code"] == "internal"


def test_abort_followed_at_once_by_a_start() -> None:
    """The abort's events belong to the old record, and nothing is carried over"""
    run = firing(seg(100, 1100, 3600), seg(50, 900))
    k = run.kiln
    k.adjust_hold(600)
    run.wait(600)
    k.pause()
    k.drain_events()
    k.abort("panel")
    assert k.outputs() == Outputs(0, False)
    assert check_status(k)["outcome"] == "aborted"
    (aborted,) = k.drain_events()
    assert (aborted["event"], aborted["reason"]) == ("aborted", "panel")
    assert aborted["elapsed_s"] == 600 and aborted["setpoint_c"] is not None
    k.start(program(seg(100, 1050, 60)))
    events = k.drain_events()
    assert [e["event"] for e in events] == ["started", "segment_started"]
    assert events[0]["elapsed_s"] == 0
    status = check_status(k)
    assert (status["outcome"], status["changed"], status["paused"]) == (None, False, False)
    assert status["plan"] == [seg(100, 1050, 60)]
    # Not drained in between: both are still there, in order
    k.abort("web")
    k.manual(900)
    assert [e["event"] for e in k.drain_events()][:2] == ["aborted", "started"]


def test_failed_state_save_followed_by_a_restart() -> None:
    """Whatever the state file says or doesn't, a new core has no firing to go on with"""
    old = firing()
    old.wait(600)
    old.kiln.fault("no_reading", FAULTS["no_reading"])
    new = Run(old.plant)  # the fault was never written
    new.wait(3600)
    k = check_status(new.kiln)
    assert (k["state"], k["name"], k["fault"], k["outcome"]) == ("cooling", None, None, None)
    assert new.contactor_changes == 0 and new.events == []


def test_uncleared_fault_survives_a_restart() -> None:
    fault = ("heatsink", FAULTS["heatsink"])
    run = Run(Plant(KILNS["strong"]).heat_to(870), Kiln(change=1406233870, fault=fault))
    run.wait(60)
    k = check_status(run.kiln)
    assert k["fault"] == {"code": fault[0], "text": fault[1]}
    assert (k["state"], k["outcome"], k["name"], k["plan"]) == ("fault", "fault", None, [])
    assert k["actions"] == ["clear_fault"]
    assert k["change"] == 1406233870 and run.events == []
    with pytest.raises(Refused, match="Clear the fault first"):
        run.kiln.manual(100)
    run.kiln.clear_fault()
    k = check_status(run.kiln)
    assert (k["state"], k["outcome"]) == ("cooling", "fault")
    assert [e["segment"] for e in run.named("fault_cleared")] == [None]


def test_restart_after_a_power_cut_during_cooling() -> None:
    """The old runner took a kiln below its next target for one that needed heating"""
    old = firing(seg(None, 900, 60), seg(100, 500))
    old.until(lambda k: k.i == 1).wait(1800)
    for _ in range(4 * 3600):
        old.plant.step(0.0, contactor=False)
    new = Run(old.plant)
    assert check_status(new.kiln)["state"] == "cooling"
    new.until(lambda k: k.state == "idle")
    assert new.contactor_changes == 0 and new.plant.on_s == old.plant.on_s
    assert [e["event"] for e in new.events] == ["cool_enough"]
    check_events(new.events)
    new.wait(600)
    assert Run(new.plant).kiln.state == "idle"


def test_a_cold_or_late_first_reading_after_a_restart() -> None:
    kiln = Kiln()
    for t in range(10):
        kiln.tick(t, None)
    assert kiln.state == "idle"
    kiln.tick(10, 500)
    assert kiln.state == "cooling"


# ---- what must not stop a firing


@pytest.mark.parametrize("kiln", KILNS)
@pytest.mark.parametrize("target", [120, 150, 600, 1000])
def test_overshoot_flat_out_from_cold(kiln: str, target: float) -> None:
    run = Run(Plant(KILNS[kiln]))
    run.kiln.manual(target, 1800)
    run.heat()
    assert run.kiln.outcome == "finished", run.kiln.status()


@pytest.mark.parametrize("kiln", ["marginal", "weak", "weakest", "loaded"])
def test_drying_from_cold(kiln: str) -> None:
    """Two simulated kilns are left out: flat out to 93 C, an empty "strong" or "stronger" one goes
    32 C past for a few minutes and trips over_setpoint, as the 30 C rule says. No model is fitted
    to real data below 138 C, so only the real kiln can tell."""
    run = Run(Plant(KILNS[kiln]))
    run.kiln.manual(93.33, 1800)
    run.heat()
    assert run.kiln.outcome == "finished", run.kiln.status()


@pytest.mark.parametrize("cooling", [False, True])
@pytest.mark.parametrize("minutes", [1, 4])
def test_a_quick_look_inside(minutes: int, cooling: bool) -> None:
    run = firing(seg(60, 1010, 60), seg(400, 700), temp=1000) if cooling else firing(temp=1000)
    if cooling:
        run.until(lambda k: k.i == 1)
    run.wait(900)
    before = run.plant.thermocouple
    run.plant.lid_w = 8
    run.wait(minutes * 60)
    assert run.plant.thermocouple < before - 10
    run.plant.lid_w = 0
    run.heat()
    assert run.kiln.outcome == "finished", run.kiln.status()


def test_a_look_inside_while_the_kiln_lags_a_fast_cool() -> None:
    """The reading dips 100 C and comes back, with the setpoint far below it all along"""
    run = at(1100, soak_s=7200)
    run.kiln.start(program(seg(60, 1100, 60), seg(2500, 500)))
    run.until(lambda k: k.i == 1).wait(120)
    start = run.now

    def dip(run: Run, temp: float) -> float:
        since = run.now - start
        return temp - 100 * max(0.0, min(1.0, since / 40, (200 - since) / 40))

    run.sensor = dip
    run.heat()
    assert run.kiln.outcome == "finished", run.kiln.status()


@pytest.mark.parametrize("kiln", FITTED)
def test_ten_minutes_without_power_to_the_element(kiln: str) -> None:
    run = firing(temp=1000, kiln=kiln)
    run.wait(300)
    run.plant.dead = True
    run.wait(600)
    run.plant.dead = False
    run.heat()
    assert run.kiln.outcome == "finished", run.kiln.status()


@pytest.mark.parametrize("kiln", KILNS)
def test_natural_cooling_is_cooling(kiln: str) -> None:
    run = at(1040, kiln, soak_s=8 * 3600)
    run.kiln.start(program(seg(60, 1040, 60), seg(None, 300)))
    run.heat()
    assert run.kiln.outcome == "finished", run.kiln.status()


# ---- the real kiln, 2026-06-28

JUNE = ROOT / "data/2026-06-28-accel-fullbore"


def june_log() -> list[tuple[float, float, float, float]]:
    """time, chamber, target, heatsink"""
    rows = []
    for line in (JUNE / "accel_run_full.log").read_text("utf-8").splitlines():
        if line.startswith("#"):
            continue
        first, *rest = line.split()
        v = dict(x.split("=", 1) for x in rest if "=" in x)
        if "chamber" in v:
            rows.append((float(first), *(float(v[k]) for k in ("chamber", "target", "hs"))))
    assert len(rows) == 1004
    return [(t, a, b, c) for t, a, b, c in rows]


def replay(rows: list[tuple[float, float, float, float]], rate: float | None) -> Kiln:
    """The log at a reading a second. Between samples 2 to 10 s apart, a straight line, with the
    thermocouple's own noise so that it doesn't look frozen."""
    rng, kiln = random.Random(1), Kiln()
    kiln.tick(rows[0][0] - 1, rows[0][1], rows[0][3])
    kiln.start(program(seg(rate, 1220)))
    for (t, temp, _, heatsink), (t2, temp2, _, _) in itertools.pairwise(rows):
        for i in range(n := round(t2 - t)):
            kiln.tick(t + i, temp + (temp2 - temp) * i / n + rng.gauss(0, 0.04), heatsink)
            if kiln.state not in HEATING:
                return kiln
    return kiln


def test_june_ramp_and_full_power_raise_nothing() -> None:
    rows = june_log()
    peak = max(range(len(rows)), key=lambda i: rows[i][1])
    manual = next(i for i, r in enumerate(rows) if r[2] > 1000)
    # Where the heater came back after idle_timeout had switched it off for the second time
    back = next(i for i in range(manual, peak) if rows[i][0] - rows[i - 1][0] > 600)
    for part, rate in ((rows[:manual], 300), (rows[back : peak + 1], None)):
        kiln = replay(part, rate)
        assert kiln.state == "ramp", kiln.status()["fault"]
        assert not {"warning", "levelled_off"} & {e["event"] for e in kiln.drain_events()}
    assert kiln.peak == pytest.approx(872.3, abs=0.2)


def test_june_heater_switched_off_by_idle_timeout_is_noticed() -> None:
    rows = june_log()
    manual = next(i for i, r in enumerate(rows) if r[2] > 1000)
    kiln = replay(rows[manual:], None)
    fault = kiln.status()["fault"]
    assert fault and fault["code"] == "not_heating"
    assert 450 < (kiln.temp or 0) < 620


def test_june_cooldown_with_the_lid_cracked() -> None:
    rows = june_log()
    peak = max(range(len(rows)), key=lambda i: rows[i][1])
    kiln = Kiln()
    for t, temp, _, heatsink in rows[peak:]:
        kiln.tick(t, temp, heatsink)
    assert kiln.state == "cooling" and kiln.temp == rows[-1][1]


def test_june_readings_a_second_apart() -> None:
    """Twenty minutes at the chip's own rate, with nothing filled in"""
    store = json.loads((JUNE / "tempstore_snapshot.json").read_text("utf-8"))["result"]
    readings = store["heater_generic kiln"]["temperatures"]
    heatsink = store["temperature_sensor ssr_heatsink"]["temperatures"]
    assert len(readings) == len(heatsink) == 1200
    kiln = Kiln()
    kiln.tick(0, readings[0], heatsink[0])
    kiln.start(program(seg(None, 1220)))
    for t in range(1, 1200):
        kiln.tick(t, readings[t], heatsink[t])
        assert kiln.temp == readings[t]  # none thrown away
    assert kiln.state == "ramp", kiln.status()["fault"]
