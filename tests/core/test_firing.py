"""Following a program on simulated kilns, and changing it on the way"""

import itertools
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kiln.core.firing import (
    HEATING,
    Kiln,
    Limits,
    Outputs,
    Refused,
    cools,
    fahrenheit,
    nominal_s,
)
from kiln.core.programs import Library, ProgramError, digest
from sim.plant import KILNS, Plant, Run
from tests.contract import shapes as s
from tests.contract.test_contract_fixtures import KILN as STATUS_FIXTURES

from .helpers import FIRINGS, LIBRARY, at, check_events, check_status, firing, program, seg

CEILING = {
    "strong": 1250,
    "stronger": 1400,
    "marginal": 1186,
    "weak": 1147,
    "weakest": 1058,
    "loaded": 1250,
}


def refused(text: str) -> Any:
    return pytest.raises(Refused, check=lambda e: str(e) == text)


# ---- whole firings


@pytest.mark.parametrize("kiln", KILNS)
@pytest.mark.parametrize("id", FIRINGS)
def test_every_program_on_every_kiln(id: str, kiln: str) -> None:
    p = LIBRARY.get(id)
    run = Run(Plant(KILNS[kiln]))
    run.kiln.start(p)
    while run.kiln.state in HEATING:
        run.wait(600)
        check_status(run.kiln)
    k = run.kiln
    assert (k.state, k.outcome) == ("cooling", "finished"), k.status()["fault"]
    assert k.elapsed < k.limit_s * 0.8

    # The setpoint leads by 15 C at most, up or down. The log sees the kiln a second later.
    assert max(abs(sp - temp) for _, temp, sp, state, _ in run.log if state == "ramp") < 15.5
    top = max(x["target_c"] for x in p["segments"])
    levelled = run.named("levelled_off")
    if top < CEILING[kiln]:
        assert levelled == [] and abs((k.peak or 0) - top) < 3
    else:
        assert (k.peak or 0) == pytest.approx(CEILING[kiln], abs=4)
        assert {e["segment"] for e in levelled} <= {x["segment"] for x in k.status()["short"]}

    run.until(lambda k: k.state != "cooling")
    assert k.state == "complete" and run.contactor_changes == 2
    check_status(k)
    check_events(run.events)
    names = [e["event"] for e in run.events]
    assert names[:2] == ["started", "segment_started"]
    assert names[-2:] == ["heating_done", "cool_enough"]
    started = run.named("segment_started")
    assert [e["segment"] for e in started] == list(range(1, len(p["segments"]) + 1))
    # A hold is announced once, and never for a zero hold
    held = [e["segment"] for e in run.named("hold_started")]
    assert held == [n for n, x in enumerate(p["segments"], 1) if x["hold_s"]]


def test_events_at_the_start_and_the_end() -> None:
    run = at(600)
    run.kiln.start(program(seg(None, 602, 60)))
    run.heat()
    assert [e["event"] for e in run.events] == [
        "started",
        "segment_started",
        "hold_started",
        "heating_done",
    ]
    started = run.events[0]
    assert (started["program"], started["name"], started["rev"]) == ("x", "X", 1)
    assert started["setpoint_c"] == started["temp_c"]
    assert run.events[-1]["setpoint_c"] == 602  # as it was just before


def test_events_wait_to_be_drained() -> None:
    run = at(600)
    run.kiln.manual(700)
    assert [e["event"] for e in run.kiln.drain_events()] == ["started", "segment_started"]
    assert run.kiln.drain_events() == []


def test_the_change_counter_follows_events_only() -> None:
    run = Run(Plant(KILNS["strong"]), Kiln(change=52000))
    run.wait(100)
    assert run.kiln.change == 52000
    run.kiln.manual(500)
    assert run.kiln.change == 52002  # as in the contract's commands.json
    run.wait(100)
    assert run.kiln.change == 52002


def test_status_when_nothing_has_run() -> None:
    kiln = Kiln()
    assert check_status(kiln)["actions"] == []
    run = Run(Plant(KILNS["strong"], temp=21.4), Kiln(change=52000))
    k = check_status(run.kiln)
    assert abs(k.pop("temp_c") - 21.4) < 0.3
    fixture = {key: STATUS_FIXTURES["idle"][key] for key in k}
    assert k == fixture


def test_published_limits() -> None:
    limits = Limits().shown()
    assert limits == STATUS_FIXTURES["idle"]["limits"]
    assert s.mismatches(dict(limits), s.LIMITS) == []


def test_status_is_new_every_time() -> None:
    run = firing()
    a, b = run.kiln.status(), run.kiln.status()
    a["plan"][0]["target_c"] = 0
    a["actions"].clear()
    assert b == run.kiln.status() and b["plan"][0]["target_c"] == 1100


# ---- ramps and holds


def test_hold_counts_only_within_5_degrees() -> None:
    kiln = Kiln()
    kiln.tick(0, 600)
    kiln.start(program(seg(None, 600, 100)))
    for t, (temp, counts) in enumerate(
        [(600, True), (595.5, True), (594.5, False), (604.5, True), (605.5, False)], 1
    ):
        before = kiln.held
        kiln.tick(t, temp)
        assert (kiln.held > before) == counts
        assert kiln.waiting == (not counts)


def test_a_hold_starts_only_at_temperature() -> None:
    """Not somewhere above it on the way up, or below it on the way down"""
    kiln = Kiln()
    kiln.tick(0, 600)
    kiln.start(program(seg(3000, 610, 60), seg(3000, 580, 60)))
    kiln.drain_events()
    for t, temp in enumerate([605, 612, 620, 616, 615.1], 1):
        kiln.tick(t * 5, temp)
    assert kiln.setpoint == 610
    assert (kiln.state, kiln.waiting, kiln.drain_events()) == ("ramp", True, [])
    kiln.tick(26, 615)
    (event,) = kiln.drain_events()
    assert (event["event"], event["temp_c"]) == ("hold_started", 615)

    kiln.skip()
    kiln.drain_events()
    for t, temp in enumerate([600, 585.1, 570, 565, 574.9], 6):
        kiln.tick(t * 5, temp)
    for t in range(51, 65):
        kiln.tick(t, 574 + 0.01 * (t % 2))
    assert kiln.setpoint == 580
    assert (kiln.state, kiln.waiting, kiln.drain_events()) == ("ramp", True, [])
    kiln.tick(65, 575)
    assert [e["event"] for e in kiln.drain_events()] == ["hold_started"]


def cool_into_hold(kiln: Kiln, temp: float, goal: float) -> None:
    """The kiln is too hot for the hold it was just given. Cools it at 60 C/h."""
    assert "hold_started" not in [e["event"] for e in kiln.drain_events()]
    k = check_status(kiln)
    assert (k["state"], k["cooling_ramp"], k["setpoint_c"]) == ("ramp", True, goal)
    assert kiln.now is not None
    while temp > goal + 5:
        kiln.tick(kiln.now + 1, temp)
        assert (kiln.state, kiln.waiting, kiln.held) == ("ramp", True, 0)
        assert kiln.setpoint == goal and kiln.drain_events() == []
        temp -= 1 / 64
    kiln.tick(kiln.now + 1, temp)
    (event,) = kiln.drain_events()
    assert (event["event"], event["temp_c"]) == ("hold_started", goal + 5)
    assert kiln.state == "hold"


def test_a_hold_at_the_highest_target_waits_for_a_hotter_kiln() -> None:
    """The setpoint can't go above 1230, so it starts on the target. The kiln does not."""
    kiln = Kiln()
    kiln.tick(0, 1240)
    kiln.start(program(seg(None, 1230, 600)))
    cool_into_hold(kiln, 1240, 1230)


def test_a_kiln_that_drifted_in_a_pause_cools_before_the_next_hold() -> None:
    kiln = Kiln()
    kiln.tick(0, 600)
    kiln.start(program(seg(None, 600, 3600), seg(None, 600, 600)))
    kiln.tick(1, 600.1)
    kiln.pause()
    kiln.tick(2, 610)
    assert kiln.setpoint == 600
    kiln.drain_events()
    kiln.adjust_hold(-9999)
    assert kiln.i == 1
    cool_into_hold(kiln, 610, 600)


@pytest.mark.parametrize(("temp", "target"), [(1240, 1230), (610, 600)])
def test_a_kiln_too_hot_for_its_hold_must_still_cool(temp: float, target: float) -> None:
    kiln = Kiln()
    kiln.tick(0, temp)
    kiln.start(program(seg(None, target, 600)))
    for t in range(1, 1500):
        kiln.tick(t, temp + 0.01 * (t % 2))
    fault = kiln.status()["fault"]
    assert fault and fault["code"] == "not_cooling"


def test_a_zero_hold_below_the_kiln_is_passed_at_once() -> None:
    kiln = Kiln()
    kiln.tick(0, 1240)
    kiln.start(program(seg(None, 1230), seg(None, 1100, 60)))
    assert kiln.i == 1 and kiln.state == "ramp"


def test_hold_waits_out_a_loss_of_power() -> None:
    run = at(600)
    run.kiln.start(program(seg(None, 600, 3600)))
    run.wait(600)
    run.plant.dead = True
    run.wait(300)
    held = run.kiln.held
    assert run.kiln.waiting
    run.plant.dead = False
    run.until(lambda k: not k.waiting)
    assert run.kiln.held - held < 5
    run.heat()
    assert run.kiln.outcome == "finished"
    assert run.kiln.elapsed > 3700


def test_missing_ticks_do_not_slow_the_program() -> None:
    """A tick without a new reading is made up at the next"""
    kiln = Kiln()
    kiln.tick(0, 600)
    kiln.start(program(seg(60, 660, 600)))
    t = 0
    while kiln.state in HEATING:
        t += 1
        kiln.tick(t, None if t % 3 else kiln.setpoint + 0.01 * (t % 2))
    assert kiln.outcome == "finished"
    assert t == pytest.approx(3600 + 600, abs=310)  # arrives 5 C early at most


@pytest.mark.parametrize("kiln", ["marginal", "strong"])
def test_a_zero_hold_still_reaches_its_target(kiln: str) -> None:
    run = at(1000, kiln)
    run.kiln.start(program(seg(None, 1150), seg(500, 1050)))
    run.heat()
    assert 1144.8 <= (run.kiln.peak or 0) < 1156
    assert run.named("hold_started") == []


def test_repeated_targets() -> None:
    run = at(600)
    plan = [seg(100, 620), seg(100, 620), seg(100, 620, 60), seg(100, 640)]
    run.kiln.start(program(*plan))
    run.heat()
    assert [e["segment"] for e in run.named("segment_started")] == [1, 2, 3, 4]


def test_cooling_follows_the_kiln_or_the_rate_whichever_is_slower() -> None:
    run = at(1100, soak_s=7200)
    run.kiln.start(program(seg(60, 1100, 60), seg(2500, 900), seg(50, 800)))
    run.until(lambda k: k.i == 1).wait(300)
    k = check_status(run.kiln)
    assert k["cooling_ramp"] and k["waiting"]  # nothing cools at 2500 C/h
    run.heat()
    slow = [(t, temp) for t, temp, *_, segment in run.log if segment == 3]
    (t0, hot), (t1, cool) = slow[0], slow[-1]
    assert (hot - cool) / (t1 - t0) * 3600 == pytest.approx(50, abs=4)


def test_cool_to_is_the_programs_own() -> None:
    run = at(260)
    run.kiln.start(program(seg(None, 260, 10), cool_to=200))
    run.until(lambda k: k.state == "complete")
    assert check_status(run.kiln)["cool_to_c"] == 200
    assert run.plant.thermocouple == pytest.approx(200, abs=1)


# ---- starting part way


@pytest.mark.parametrize("temp", [22, 80, 400, 700, 900, 1130, 1160, 1180, 1204])
@pytest.mark.parametrize("segment", [1, 2, 3, 4, 5])
def test_start_from_any_segment_at_any_temperature(temp: float, segment: int) -> None:
    p = LIBRARY.get("glaze_6_slow_cool")
    run = at(temp)
    run.kiln.start(p, segment)
    k = check_status(run.kiln)
    assert (k["start_segment"], k["start_c"]) == (segment, pytest.approx(temp, abs=6))
    assert k["limit_s"] == round(10800 + 1.5 * nominal_s(p["segments"], segment, k["start_c"]))
    if k["state"] in HEATING:  # from where the kiln is, never a leap to the target
        assert abs(k["setpoint_c"] - k["start_c"]) <= 5
    else:  # a cool that is already over: no heat at all
        assert (segment, k["outcome"]) == (5, "finished") and temp < 760
    run.heat()
    assert run.kiln.outcome == "finished", run.kiln.status()
    for _, seen, setpoint, state, _ in run.log:
        assert state == "hold" or abs(setpoint - seen) < 15.5


@pytest.mark.parametrize("kiln", ["strong", "stronger", "marginal"])
@pytest.mark.parametrize("id", FIRINGS)
def test_a_hot_restart_has_time_to_cool_and_climb_back(id: str, kiln: str) -> None:
    run = at(900, kiln, soak_s=7200)
    run.kiln.start(LIBRARY.get(id))
    run.heat()
    assert run.kiln.outcome == "finished", run.kiln.status()["fault"]


def test_a_cool_that_is_already_over_adds_no_time() -> None:
    kiln = Kiln()
    kiln.tick(0, 20)
    kiln.start(program(seg(None, 1200), seg(1, 1199), seg(100, 1210)), 2)
    assert kiln.i == 2
    assert kiln.limit_s == 10800 + 1.5 * 11.9 * 3600  # not 73 days


def test_a_kiln_too_hot_for_its_segment_cools_before_the_hold() -> None:
    run = at(400)
    run.kiln.start(LIBRARY.get("glaze_6_durable"))
    run.wait(60)
    k = check_status(run.kiln)
    assert (k["state"], k["cooling_ramp"], k["waiting"]) == ("ramp", True, True)
    assert not run.on
    run.until(lambda k: k.state == "hold")
    assert run.plant.thermocouple == pytest.approx(126.1, abs=1)


def test_start_a_cool_that_is_already_over() -> None:
    run = at(700)
    run.kiln.start(LIBRARY.get("glaze_6_slow_cool"), 5)
    assert run.kiln.state == "cooling" and run.kiln.outcome == "finished"
    run.wait(10)
    assert run.contactor_changes == 0


# ---- levelling off


def test_levels_off_holds_there_and_carries_on() -> None:
    run = Run(Plant(KILNS["weakest"]))
    run.kiln.start(LIBRARY.get("glaze_6_slow_cool"))
    run.until(lambda k: k.level is not None)
    k = check_status(run.kiln)
    event = run.named("levelled_off")[0]
    assert event["again"] is False and event["target_c"] == 1148.89
    assert k["levelled_off_c"] == k["setpoint_c"] == event["reached_c"]
    assert k["short"] == [{"segment": 2, "reached_c": event["reached_c"], "wanted_c": 1148.89}]
    assert k["segment"] == 2
    run.heat()
    # The higher target got its own try. The lower one after it runs at the level already known.
    assert [(e["segment"], e["again"]) for e in run.named("levelled_off")] == [
        (2, False),
        (3, False),
    ]
    assert [x["segment"] for x in run.kiln.status()["short"]] == [2, 3, 4]


def level_kiln(climb_c_per_h: float, start: float) -> Kiln:
    """Fires a kiln that only ever climbs at one rate, until something happens"""
    kiln = Kiln()
    kiln.tick(0, start)
    kiln.start(program(seg(None, 1230, 3600)))
    for t in range(1, 7200):
        kiln.tick(t, start + climb_c_per_h * t / 3600 + 0.01 * (t % 2))
        if kiln.level is not None or kiln.state not in HEATING:
            break
    return kiln


@pytest.mark.parametrize(
    ("climb", "start", "expected"),
    [
        (9, 900, "levelled"),
        (11, 900, "climbing"),
        (9, 860, "fault"),
        (11, 860, "climbing"),
    ],
)
def test_level_off_thresholds(climb: float, start: float, expected: str) -> None:
    kiln = level_kiln(climb, start)
    code = kiln.status()["fault"]
    if expected == "levelled":
        assert kiln.state == "hold" and code is None
        assert 20 * 60 <= kiln.elapsed <= 21 * 60
    elif expected == "fault":
        assert code == {"code": "not_heating", "text": "The kiln is not heating"}
        assert 20 * 60 <= kiln.elapsed <= 21 * 60
    else:
        assert kiln.state == "ramp" and kiln.level is None


def test_levelling_off_again_in_one_hold_says_so() -> None:
    run = at(1100, "weak")
    run.kiln.start(program(seg(60, 1204, 4 * 3600), seg(60, 1210, 60)))
    run.until(lambda k: k.level is not None).wait(600)
    run.plant.supply = 0.9
    run.until(lambda k: k.i == 1)
    levelled = run.named("levelled_off")
    assert [e["again"] for e in levelled] == [False] + [True] * (len(levelled) - 1)
    assert len(levelled) > 1
    run.plant.supply = 1.0
    run.heat()
    last = run.named("levelled_off")[-1]
    assert (last["segment"], last["again"]) == (2, False)
    assert run.kiln.outcome == "finished"
    check_events(run.events)


def test_a_new_target_after_levelling_off_is_tried() -> None:
    run = at(1100, "weak")
    run.kiln.start(program(seg(60, 1204, 4 * 3600)))
    run.until(lambda k: k.level is not None)
    reached = run.kiln.level or 0
    run.kiln.adjust_target(-20)
    assert run.kiln.setpoint == 1184 and check_status(run.kiln)["levelled_off_c"] is None
    run.until(lambda k: k.level is not None)
    assert run.named("levelled_off")[-1]["again"]
    run.kiln.adjust_target(-30)  # 1154, as low as it may go, and still out of reach
    assert run.kiln.setpoint == 1154 > reached
    run.heat()
    assert run.kiln.outcome == "finished"


def test_lagging_below_a_slow_cool_is_not_levelling_off() -> None:
    kiln = Kiln()
    kiln.tick(0, 1000)
    kiln.start(program(seg(None, 1000), seg(20, 900)), 2)
    for t in range(1, 3 * 3600):
        kiln.tick(t, 993 - 20 * t / 3600 + 0.01 * (t % 2))
        assert kiln.state == "ramp" and kiln.level is None, kiln.status()


def test_a_pause_is_not_levelling_off() -> None:
    kiln = Kiln()
    kiln.tick(0, 1000)
    kiln.start(program(seg(100, 1100, 60)))
    kiln.pause()
    for t in range(1, 3600):
        kiln.tick(t, 993 + 0.01 * (t % 2))
    assert kiln.state == "ramp" and kiln.level is None


# ---- changes while firing


def test_longer_and_shorter_hold() -> None:
    run = at(600)
    run.kiln.start(program(seg(None, 600, 600), seg(60, 610)))
    run.kiln.adjust_hold(600)
    run.until(lambda k: k.i == 1)
    assert run.kiln.elapsed == pytest.approx(1200, abs=60)

    run = at(600)
    run.kiln.start(program(seg(None, 600, 3600)))
    run.wait(100)
    run.kiln.adjust_hold(-9999)
    k = check_status(run.kiln)
    assert 90 <= k["plan"][0]["hold_s"] <= 100  # what really happened
    assert k["changed"]
    run.wait(1)
    assert run.kiln.outcome == "finished"


@pytest.mark.parametrize("last", [True, False])
@pytest.mark.parametrize("paused", [True, False])
def test_shortening_a_hold_to_the_time_served_ends_it_at_once(last: bool, paused: bool) -> None:
    """Even in a pause, and with no tick in between"""
    run = at(600)
    run.kiln.start(program(seg(None, 600, 3600), *([] if last else [seg(60, 700, 60)])))
    run.until(lambda k: k.held > 100)
    if paused:
        run.kiln.pause()
        run.wait(60)
    run.kiln.drain_events()
    run.kiln.adjust_hold(-9999)
    k = check_status(run.kiln)
    names = [e["event"] for e in run.kiln.drain_events()]
    assert not k["paused"] and k["changed"]
    if last:
        assert run.kiln.outputs() == Outputs(0.0, False)
        assert (k["state"], k["outcome"]) == ("cooling", "finished")
        assert names == ["adjusted", "heating_done"]
    else:
        assert (k["segment"], k["state"]) == (2, "ramp")
        assert names == ["adjusted", "segment_started"]
        run.heat()
        assert run.kiln.outcome == "finished"


def test_a_paused_hold_with_time_left_stays_paused() -> None:
    run = at(600)
    run.kiln.start(program(seg(None, 600, 3600)))
    run.until(lambda k: k.held > 100)
    run.kiln.pause()
    run.kiln.adjust_hold(-3000)
    assert check_status(run.kiln)["paused"]


def test_hold_stays_within_24_hours_and_whole_seconds() -> None:
    run = firing()
    run.kiln.adjust_hold(1e9)
    assert run.kiln.plan[0]["hold_s"] == 86400
    change = run.kiln.change
    run.kiln.adjust_hold(60)
    assert run.kiln.change == change  # nothing changed, so nothing to tell
    run.kiln.adjust_hold(-0.4 - 86000)
    assert run.kiln.plan[0]["hold_s"] == 400
    run.kiln.adjust_hold(-1e9)
    assert run.kiln.plan[0]["hold_s"] == 0
    with refused("delta_s must be a number"):
        run.kiln.adjust_hold(float("nan"))
    check_events(run.named("adjusted"))


@pytest.mark.parametrize(
    ("holds", "added"),
    [
        ([600, 300], 0),
        ([600, 300, 600, 300, 600], 0),
        ([600, 900], 300),
        ([600, 300, 900, 300, 900], 300),
        ([600, 900, 1000], 400),
    ],
)
def test_only_a_new_longest_hold_extends_the_limit(holds: list[int], added: int) -> None:
    run = firing(seg(100, 910, 3600), seg(100, 920, holds[0]))
    limit = run.kiln.limit_s
    run.kiln.skip()  # each segment has its own longest hold
    for old, new in itertools.pairwise(holds):
        run.kiln.adjust_hold(new - old)
    assert run.kiln.limit_s == limit + added


def test_adjusted_events_carry_the_whole_plan() -> None:
    run = firing()
    run.kiln.adjust_hold(600)
    run.kiln.adjust_target(5.55)
    hold, target = run.named("adjusted")
    assert (hold["what"], hold["old"], hold["new"]) == ("hold_s", 3600, 4200)
    assert (target["what"], target["old"], target["new"]) == ("target_c", 1100, 1105.55)
    assert hold["plan"] == [seg(100, 1100, 4200), seg(50, 900)]
    assert target["plan"] == run.kiln.status()["plan"] == [seg(100, 1105.55, 4200), seg(50, 900)]


def test_target_moves_in_a_hold() -> None:
    run = at(1000, soak_s=7200)
    run.kiln.start(program(seg(None, 1000, 3600)))
    run.wait(120)
    run.kiln.adjust_target(20)
    run.wait(2)
    assert run.kiln.waiting and check_status(run.kiln)["state"] == "hold"
    run.until(lambda k: not k.waiting)
    assert run.plant.thermocouple > 1014
    held = run.kiln.held
    run.kiln.adjust_target(-60)
    run.wait(60)
    assert run.kiln.waiting and run.kiln.held < held + 30
    run.heat()
    assert run.kiln.outcome == "finished"
    with refused("No firing is running"):
        run.kiln.adjust_target(5)


def test_target_stays_near_the_program_and_never_turns_a_ramp() -> None:
    run = at(1080)
    run.kiln.start(program(seg(100, 1100, 60), seg(100, 900, 60)))
    run.wait(60)
    k = check_status(run.kiln)
    assert k["target_range_c"] == [k["setpoint_c"], 1150]
    text = f"Target must stay between {fahrenheit(k['setpoint_c'])} and 2102°F"
    for delta in (k["setpoint_c"] - 1100 - 0.02, 50.01):
        with refused(text):
            run.kiln.adjust_target(delta)
    run.kiln.adjust_target(50)
    run.kiln.adjust_target(-50)
    run.until(lambda k: k.i == 1).wait(60)
    k = check_status(run.kiln)
    assert k["cooling_ramp"] and k["target_range_c"] == [850, 950]
    run.kiln.adjust_target(-20)
    run.heat()
    assert run.plant.thermocouple == pytest.approx(880, abs=3)


def test_a_cool_after_levelling_off_is_not_turned_round() -> None:
    """The next segment keeps the level, which must not lift the rule"""
    kiln = Kiln()
    kiln.tick(0, 900)
    kiln.start(program(seg(None, 1200, 60), seg(10, 880, 60)))
    t = 0
    while kiln.i == 0:
        t += 1
        kiln.tick(t, 900 + 0.01 * (t % 2))
    kiln.tick(t + 1, 900.5)
    k = check_status(kiln)
    assert k["cooling_ramp"] and kiln.level == pytest.approx(900, abs=0.1)
    assert k["target_range_c"] == [830, k["setpoint_c"]]
    with pytest.raises(Refused):
        kiln.adjust_target(40)
    kiln.adjust_target(10)
    assert check_status(kiln)["cooling_ramp"]


def test_cooling_to_a_level_far_below_the_target() -> None:
    """Nothing is both within 50 C of the program and below the setpoint"""
    kiln = Kiln()
    kiln.tick(0, 900)
    kiln.start(program(seg(None, 1200, 60), seg(None, 1190, 60)))
    t = 0
    while kiln.level is None:
        t += 1
        kiln.tick(t, 900 + 0.01 * (t % 2))
    kiln.tick(t + 1, 920)
    kiln.skip()
    k = check_status(kiln)
    assert k["cooling_ramp"] and k["target_range_c"] == [1190, 1190]


def test_target_never_goes_above_1230() -> None:
    run = at(1180)
    run.kiln.start(program(seg(60, 1204.44, 600)))
    assert run.kiln.status()["target_range_c"][1] == 1230
    run.kiln.adjust_target(1230 - 1204.44)
    low = fahrenheit(run.kiln.setpoint)
    with refused(f"Target must stay between {low} and 2246°F"):
        run.kiln.adjust_target(0.01)
    with pytest.raises(Refused):
        run.kiln.adjust_target(float("nan"))


def test_moving_the_target_to_where_the_ramp_is_ends_it() -> None:
    run = firing(seg(100, 940, 60))
    run.wait(600)
    low = run.kiln.status()["target_range_c"][0]
    run.kiln.adjust_target(low - 940)
    run.until(lambda k: k.state == "hold", 60)


def test_pause_in_a_ramp_a_hold_and_a_cool() -> None:
    run = at(700)
    run.kiln.start(program(seg(200, 900, 600), seg(100, 800)))
    moments: list[Callable[[Kiln], bool]] = [
        lambda k: k.elapsed > 900,
        lambda k: k.state == "hold" and k.held > 60,
        lambda k: k.i == 1 and k.setpoint < 880,
    ]
    for ready in moments:
        run.until(ready)
        run.kiln.pause()
        run.kiln.pause()  # does nothing
        temp, held, limit = run.plant.thermocouple, run.kiln.held, run.kiln.limit_s
        assert "resume" in check_status(run.kiln)["actions"]
        assert run.kiln.status()["pause_left_s"] == 7200
        run.wait(1200)
        assert run.kiln.paused and abs(run.plant.thermocouple - temp) < 6
        assert (run.kiln.held, run.kiln.limit_s) == (held, limit)
        run.kiln.resume()
        run.kiln.resume()
    assert len(run.named("paused")) == len(run.named("resumed")) == 3
    run.heat()
    assert run.kiln.outcome == "finished"


def test_a_forgotten_pause_ends_after_two_hours() -> None:
    run = firing(seg(100, 1000, 60))
    run.wait(300)
    run.kiln.pause()
    paused = run.kiln.elapsed
    run.until(lambda k: not k.paused)
    assert run.kiln.elapsed - paused == pytest.approx(7200, abs=2)
    assert [e["auto"] for e in run.named("resumed")] == [True]


def test_pausing_again_and_again_can_not_outlast_the_limit() -> None:
    run = firing(seg(100, 1000, 60))
    limit = run.kiln.limit_s
    while run.kiln.state in HEATING:
        run.kiln.pause()
        run.wait(600)
    assert run.kiln.status()["fault"]["code"] == "run_time"
    assert run.kiln.status()["elapsed_s"] == run.kiln.limit_s == limit


def test_pause_stays_put_while_a_hold_is_catching_up() -> None:
    run = at(1000, soak_s=7200)
    run.kiln.start(program(seg(None, 1000, 3600)))
    run.wait(60)
    run.kiln.adjust_target(40)
    run.wait(20)
    run.kiln.pause()
    temp = run.plant.thermocouple
    run.wait(900)
    assert abs(run.plant.thermocouple - temp) < 6
    run.kiln.adjust_target(-20)
    assert run.kiln.setpoint < 1020
    run.kiln.resume()
    assert check_status(run.kiln)["setpoint_c"] == 1020


def test_skip() -> None:
    run = at(700)
    run.kiln.start(program(seg(200, 900, 600), seg(100, 1000, 60), seg(100, 900)))
    run.wait(900)
    run.kiln.pause()
    run.kiln.skip()
    k = check_status(run.kiln)
    assert (k["segment"], k["state"], k["paused"]) == (2, "ramp", False)
    assert k["setpoint_c"] == pytest.approx(run.plant.thermocouple, abs=1)
    run.kiln.skip()  # already below 900, so there is nothing to cool
    run.wait(1)
    assert run.kiln.state == "cooling" and not run.kiln.outputs().contactor
    check_events(run.events + run.kiln.drain_events())


def test_skipping_the_last_segment_ends_the_heating() -> None:
    run = firing(seg(100, 1100, 60))
    run.kiln.drain_events()
    run.kiln.skip()
    assert run.kiln.outputs() == Outputs(0, False)
    assert [e["event"] for e in run.kiln.drain_events()] == ["skipped", "heating_done"]
    assert run.kiln.outcome == "finished"


# ---- manual holds


def test_manual_hold() -> None:
    run = at(80)
    run.kiln.manual(93.33)
    k = check_status(run.kiln)
    assert (k["program"], k["name"], k["cone"], k["rev"]) == (None, "Manual", None, None)
    assert k["plan"] == [seg(None, 93.33, 14400)]
    assert k["target_range_c"] == [20, 1230]
    assert run.named("started")[0]["program"] is None
    run.kiln.adjust_target(300)
    assert run.kiln.plan[0]["target_c"] == 393.33
    k = check_status(run.kiln)
    assert k["changed"] and "save_changes" not in k["actions"]  # there is no file
    run.until(lambda k: k.setpoint > 350)
    run.kiln.adjust_target(-200)  # it can even turn round
    run.wait(1)
    k = check_status(run.kiln)
    assert (k["state"], k["cooling_ramp"]) == ("ramp", True)
    run.until(lambda k: k.state == "hold")
    assert run.plant.thermocouple == pytest.approx(193.33, abs=6)


@pytest.mark.parametrize("target", [19.9, 1300, float("nan"), float("inf")])
def test_manual_target_limits(target: float) -> None:
    with refused("Target must be 68 to 2246°F"):
        at(80).kiln.manual(target)


@pytest.mark.parametrize("hold", [0, 86401, float("nan")])
def test_manual_hold_limits(hold: float) -> None:
    with refused("Hold must be 1 second to 24 hours"):
        at(80).kiln.manual(100, hold)


# ---- what is refused, and what is offered


def test_refusals() -> None:
    run = at(80)
    k, p = run.kiln, LIBRARY.get("glaze_6_slow_cool")
    changes: list[Callable[[], None]] = [
        k.pause,
        k.resume,
        k.skip,
        lambda: k.adjust_hold(1),
        lambda: k.adjust_target(1),
    ]
    for command in changes:
        with refused("No firing is running"):
            command()
    with refused("There is no fault"):
        k.clear_fault()
    for segment in (0, 6):
        with refused(f"No segment {segment}"):
            k.start(p, segment)
    change = k.change
    k.abort("web")  # nothing to stop, so nothing happens
    k.acknowledge()
    assert (k.change, k.state) == (change, "idle")
    k.start(p)
    for text in ("A firing is already running", "Clear the fault first"):
        with refused(text):
            k.start(p)
        with refused(text):
            k.manual(100)
        k.fault("internal", "x")


def test_actions() -> None:
    run = at(150)
    k = run.kiln
    ready = {"start", "manual"}
    assert set(check_status(k)["actions"]) == ready
    k.start(program(seg(None, 150, 60)))
    heating = {"abort", "skip", "adjust_hold", "adjust_target"}
    assert set(check_status(k)["actions"]) == heating | {"pause"}
    k.adjust_hold(1)
    k.pause()
    assert set(check_status(k)["actions"]) == heating | {"resume", "save_changes"}
    k.resume()
    run.heat()
    assert set(check_status(k)["actions"]) == ready | {"save_changes"}
    run.until(lambda k: k.state == "complete")
    assert set(check_status(k)["actions"]) == ready | {"save_changes", "acknowledge"}
    k.mark_saved(2)
    k.acknowledge()
    assert k.state == "idle" and set(check_status(k)["actions"]) == ready
    assert check_status(k)["name"] == "X"  # still shown until the next start
    k.fault("internal", "x")
    assert check_status(k)["actions"] == ["clear_fault"]


def test_putting_away_an_interrupted_firing() -> None:
    kiln = Kiln(change=871300)
    kiln.tick(0, 903)
    kiln.acknowledge(interrupted=True)
    assert kiln.change == 871301 and kiln.state == "cooling"
    kiln.fault("internal", "x")
    kiln.acknowledge(interrupted=True)
    assert kiln.change == 871302


# ---- programs and firings


def test_editing_a_program_never_touches_its_firing(tmp_path: Path) -> None:
    library = Library(tmp_path)
    p = library.save(LIBRARY.get("bisque_06") | {"rev": 0})
    run = at(600)
    run.kiln.start(p, 4)
    p["segments"][3]["target_c"] = 30
    library.save(p)
    library.delete("bisque_06", 2)
    assert run.kiln.plan[3]["target_c"] == 926.67
    run.wait(60)
    assert run.kiln.state == "ramp"


def test_saving_the_changes(tmp_path: Path) -> None:
    library = Library(tmp_path)
    p = library.save(LIBRARY.get("bisque_06") | {"rev": 0})
    shown = digest(p)
    run = at(980)
    k = run.kiln
    k.start(p, 5)
    k.adjust_hold(600)
    k.adjust_target(30)
    change, limits = k.change, k.status()["target_range_c"][1]
    assert limits == 1047.78
    saved = library.save_changes("bisque_06", 1, shown, k.status()["plan"])
    k.adjust_hold(60)  # while the SD card was busy
    k.mark_saved(saved["rev"] or 0, saved["segments"])
    status = check_status(k)
    assert (status["rev"], status["changed"], status["change"]) == (2, True, change + 1)
    k.mark_saved(3)
    assert not check_status(k)["changed"]
    # Still within 50 C of the program as started, not as saved
    assert k.status()["target_range_c"][1] == limits
    with pytest.raises(Refused):
        k.adjust_target(30)
    file = library.get("bisque_06")
    assert file["segments"][4] == seg(60, 1027.78, 2400) | {"label": "Slow approach to cone 06"}
    assert file["notes"] == p["notes"]
    with pytest.raises(ProgramError, match="This program was edited since the firing started"):
        library.save_changes("bisque_06", 1, shown, k.status()["plan"])
    library.delete("bisque_06", 2)
    with pytest.raises(ProgramError, match="This program was deleted"):
        library.save_changes("bisque_06", 2, digest(file), k.status()["plan"])


def test_a_late_save_never_marks_another_firing() -> None:
    run = at(600)
    k = run.kiln
    k.start(program(seg(None, 600, 600)))
    old = k.started_change
    assert old == run.named("started")[0]["change"]
    k.adjust_hold(60)
    written = k.status()["plan"]
    k.abort("web")
    k.manual(600)
    k.adjust_hold(60)
    before = check_status(k)
    for started in (old, None):  # a manual hold has no file, whoever asks
        k.mark_saved(2, written, started)
        assert check_status(k) == before
    k.abort("web")
    k.start(program(seg(None, 600, 600)))  # the same program again
    k.adjust_hold(120)
    before = check_status(k)
    k.mark_saved(2, written, old)
    assert check_status(k) == before
    k.mark_saved(2, started_change=k.started_change)
    assert (check_status(k)["rev"], k.changed()) == (2, False)


# ---- anything at all


def test_random_commands_never_break_the_rules() -> None:
    """Run checks on every tick that power is on only in ramp and hold. Here, also straight after
    every command."""
    rng = random.Random(4)
    seen: set[str] = set()

    def commands(k: Kiln) -> list[Callable[[], None]]:
        def start() -> None:
            k.start(LIBRARY.get(rng.choice(FIRINGS)), rng.randint(1, 5))

        def saved() -> None:
            if k.program and k.program["id"]:
                k.mark_saved(9)

        def fault() -> None:
            if rng.random() < 0.2:
                k.fault("internal", "x")

        return [
            k.pause,
            k.resume,
            k.skip,
            k.acknowledge,
            k.clear_fault,
            start,
            start,
            saved,
            fault,
            lambda: k.abort("web"),
            lambda: k.adjust_hold(rng.randint(-4000, 4000)),
            lambda: k.adjust_target(rng.uniform(-60, 60)),
            lambda: k.manual(rng.uniform(20, 1230), rng.randint(1, 9000)),
        ]

    for _ in range(60):
        run = at(rng.choice([22, 100, 700, 1000]), rng.choice(["strong", "weak"]), 60)
        k = run.kiln
        for _ in range(50):
            try:
                rng.choice(commands(k))()
            except Refused as e:
                assert "\n" not in str(e) and not str(e).endswith(".")
            out, heating = k.outputs(), k.state in HEATING
            assert out.contactor == (out.target_c > 0) == heating
            check_status(k)
            run.events += k.drain_events()
            run.wait(rng.choice([1, 30, 400]))
            status = check_status(k)
            seen.add(status["state"])
            assert status["fault"] is None or status["fault"]["code"] == "internal"
        check_events(run.events)
    assert seen == s.STATES


def test_direction_comes_from_the_program() -> None:
    plan = [seg(1, 100), seg(1, 100), seg(1, 99), seg(1, 100)]
    assert [cools(plan, i) for i in range(4)] == [False, False, True, False]
