"""Shared by the core's tests: short ways to say what to fire, and the contract's checks applied to
a live status and live events."""

import itertools
import json
from pathlib import Path
from typing import Any

from kiln.core.firing import HEATING, Kiln, Program, Segment
from kiln.core.programs import Library, check
from sim.plant import KILNS, Plant, Run
from tests.contract import shapes as s

ROOT = Path(__file__).parents[2]
PROGRAMS = ROOT / "programs"
FIRINGS = ["bisque_06", "glaze_5_bright", "glaze_6_durable", "glaze_6_slow_cool"]
LIBRARY = Library(PROGRAMS)
KEYS = list(s.STATUS)[: list(s.STATUS).index("fault") + 1]
FIRING_SHAPE = {k: s.STATUS[k] for k in KEYS}  # "The firing" in the contract


def seg(rate: float | None, target: float, hold: int = 0) -> Segment:
    return Segment(rate_c_per_h=rate, target_c=target, hold_s=hold, label="")


def program(*segments: Segment, cool_to: float | None = None) -> Program:
    p = Program(
        format=1,
        id="x",
        rev=1,
        name="X",
        cone=None,
        notes="",
        cool_to_c=cool_to,
        segments=list(segments),
    )
    assert check(p) == []
    return p


def at(temp: float, kiln: str = "strong", soak_s: int = 600) -> Run:
    """A kiln already at this temperature, with nothing running"""
    if temp <= 100:  # the element alone would carry it well past
        return Run(Plant(KILNS[kiln], temp))
    return Run(Plant(KILNS[kiln]).heat_to(temp, soak_s))


def firing(*segments: Segment, temp: float = 900, kiln: str = "strong") -> Run:
    run = at(temp, kiln)
    run.kiln.start(program(*(segments or (seg(100, 1100, 3600), seg(50, 900)))))
    return run


def check_status(kiln: Kiln) -> dict[str, Any]:
    """The status has the contract's shape and agrees with itself. Returns it."""
    k = kiln.status()
    json.dumps(k, allow_nan=False)
    assert list(k) == KEYS
    assert s.mismatches(k, FIRING_SHAPE) == []
    heating = k["state"] in HEATING
    for key in ("setpoint_c", "target_range_c"):
        assert (k[key] is not None) == heating, key
    if not heating:
        assert (k["hold_left_s"], k["waiting"], k["paused"]) == (0, False, False)
        assert k["levelled_off_c"] is None
    assert (k["fault"] is not None) == (k["state"] == "fault")
    assert (k["pause_left_s"] > 0) == k["paused"]
    assert not k["cooling_ramp"] or k["state"] == "ramp"
    fired = k["name"] is not None
    for key in ("start_segment", "start_c", "segment", "peak_c", "segment_start_c"):
        assert (k[key] is not None) == fired, key
    assert bool(k["plan"]) == fired == (k["limit_s"] > 0)
    assert (k["program"] is None) == (k["rev"] is None)
    if fired:
        assert (k["outcome"] is None) == heating
        assert 1 <= k["start_segment"] <= k["segment"] <= len(k["plan"])
        assert k["elapsed_s"] < k["limit_s"] or k["outcome"] == "fault"
    if heating:
        segment = k["plan"][k["segment"] - 1]
        assert k["hold_left_s"] <= segment["hold_s"]
        assert k["state"] == "hold" or k["hold_left_s"] == segment["hold_s"]
        goal = segment["target_c"] if k["levelled_off_c"] is None else k["levelled_off_c"]
        assert k["state"] == "ramp" or k["paused"] or k["setpoint_c"] == goal
        low, high = k["target_range_c"]
        assert 20 <= low <= high <= 1230
    return k


def check_events(events: list[dict[str, Any]]) -> None:
    assert [e for e in events if not s.is_event(e)] == []
    assert all(b["change"] == a["change"] + 1 for a, b in itertools.pairwise(events))
    for e in events:
        if e["event"] in ("cool_enough", "acknowledged", "fault_cleared"):
            assert e["setpoint_c"] is None
        elif e["event"] != "faulted":  # which can also happen with no heat on
            assert e["setpoint_c"] is not None, e
