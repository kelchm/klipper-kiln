"""The shapes in docs/contract.md, as plain checks. Test code only: the real validation of
programs and commands belongs to the module."""

import math
import re
from collections.abc import Callable
from typing import Any

Check = Callable[[Any], bool]
Shape = dict[str, Check]

STATES = {"idle", "ramp", "hold", "cooling", "complete", "fault"}
HEATING = {"ramp", "hold"}
CONES = [f"0{n}" for n in range(22, 0, -1)] + [str(n) for n in range(1, 11)]
FAULTS = {
    "no_reading",
    "jumped",
    "frozen",
    "too_hot",
    "over_setpoint",
    "not_heating",
    "not_cooling",
    "heatsink",
    "run_time",
    "internal",
}
ABORT_REASONS = {"panel", "web", "console", "heaters_off", "restart", "klipper_shutdown"}
RESTART_REASONS = {"restart", "klipper_shutdown", "power_or_crash"}
CLOCK_RANK = {"unset": 0, "rtc": 1, "browser": 2, "ntp": 3}
BENDS = {"standing", "1", "2", "3", "4", "5", "6", "flat"}
SAMPLE_COLUMNS = ["t", "temp", "setpoint", "duty", "heatsink"]


def num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)


def whole(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def text(v: Any) -> bool:
    return isinstance(v, str)


def flag(v: Any) -> bool:
    return isinstance(v, bool)


def is_null(v: Any) -> bool:
    return v is None


def between(low: float, high: float) -> Check:
    return lambda v: num(v) and low <= v <= high


def count(low: int = 0) -> Check:
    return lambda v: whole(v) and v >= low


def exactly(n: int) -> Check:
    """Not just `v == n`, which true passes for 1"""
    return lambda v: whole(v) and v == n


def one_of(options: Any) -> Check:
    return lambda v: isinstance(v, str) and v in options


def nullable(check: Check) -> Check:
    return lambda v: v is None or check(v)


def list_of(check: Check, most: int | None = None) -> Check:
    return lambda v: (
        isinstance(v, list) and (most is None or len(v) <= most) and all(check(x) for x in v)
    )


def digest(v: Any) -> bool:
    return text(v) and re.fullmatch(r"[0-9a-f]{16}", v) is not None


def obj(shape: Shape) -> Check:
    return lambda v: isinstance(v, dict) and not mismatches(v, shape)


def mismatches(value: dict[str, Any], shape: Shape) -> list[str]:
    """Missing, extra and wrong fields. Empty if the value has exactly this shape."""
    return (
        [f"missing {k}" for k in shape if k not in value]
        + [f"extra {k}" for k in value if k not in shape]
        + [f"wrong {k}: {value[k]!r}" for k in shape if k in value and not shape[k](value[k])]
    )


SEGMENT: Shape = {
    "rate_c_per_h": nullable(between(1, 3000)),
    "target_c": between(20, 1230),
    "hold_s": lambda v: whole(v) and 0 <= v <= 86400,
    "label": lambda v: text(v) and len(v) <= 60,
}
PLAN = list_of(obj(SEGMENT), 20)
PROGRAM: Shape = {
    "format": exactly(1),
    "id": lambda v: text(v) and re.fullmatch(r"[a-z0-9][a-z0-9_]{0,31}", v) is not None,
    "rev": count(),
    "name": lambda v: text(v) and 1 <= len(v) <= 24 and v.isprintable(),
    "cone": nullable(one_of(CONES)),
    "notes": lambda v: text(v) and len(v) <= 4000,
    "cool_to_c": nullable(between(20, 300)),
    "segments": lambda v: PLAN(v) and len(v) >= 1,
}
# What a record holds: a manual hold has no file, so no id or rev
FIRED_PROGRAM: Shape = {**PROGRAM, "id": nullable(PROGRAM["id"]), "rev": nullable(count())}
PROGRAM_DEFAULTS = {"rev": 0, "cone": None, "notes": "", "cool_to_c": None}
SEGMENT_DEFAULTS = {"hold_s": 0, "label": ""}

EVENT: Shape = {
    "event": text,
    "change": count(),
    "elapsed_s": count(),
    "temp_c": nullable(num),
    "setpoint_c": nullable(num),
    "segment": nullable(count(1)),
}
EVENT_FIELDS: dict[str, Shape] = {
    "started": {"program": nullable(text), "name": text, "rev": nullable(count())},
    "segment_started": {},
    "hold_started": {},
    "levelled_off": {"target_c": num, "reached_c": num, "again": flag},
    "adjusted": {"what": one_of({"hold_s", "target_c"}), "old": num, "new": num, "plan": PLAN},
    "skipped": {},
    "paused": {},
    "resumed": {"auto": flag},
    "warning": {"code": one_of({"heatsink"}), "heatsink_c": num},
    "heating_done": {},
    "aborted": {"reason": one_of(ABORT_REASONS)},
    "faulted": {"code": one_of(FAULTS), "text": text},
    "fault_cleared": {},
    "cool_enough": {},
    "acknowledged": {},
}


def is_event(v: Any) -> bool:
    return (
        isinstance(v, dict)
        and v.get("event") in EVENT_FIELDS
        and not mismatches(v, {**EVENT, **EVENT_FIELDS[v["event"]]})
    )


LIMITS: Shape = {
    "min_target_c": num,
    "max_target_c": num,
    "nudge_c": num,
    "min_rate_c_per_h": num,
    "max_rate_c_per_h": num,
    "max_segments": count(1),
    "max_hold_s": count(1),
    "max_program_s": count(1),
    "manual_hold_s": count(1),
    "pause_max_s": count(1),
    "holdback_c": num,
    "arrive_c": num,
    "heatsink_warn_c": num,
    "heatsink_max_c": num,
}

COMMANDS = {  # name: (required arguments, optional arguments, extra fields in the reply)
    "start": ({"program"}, {"segment", "rev", "digest"}, set()),
    "manual": ({"target_c"}, {"hold_s"}, set()),
    "abort": (set(), set(), set()),
    "pause": (set(), set(), set()),
    "resume": (set(), set(), set()),
    "skip": (set(), set(), set()),
    "adjust_hold": ({"delta_s"}, set(), set()),
    "adjust_target": ({"delta_c"}, set(), set()),
    "acknowledge": (set(), set(), set()),
    "clear_fault": (set(), set(), set()),
    "save_changes": (set(), set(), {"rev"}),
    "programs": (set(), set(), {"programs", "bad"}),
    "program_get": ({"id"}, set(), {"program", "digest"}),
    "program_save": ({"program"}, set(), {"program"}),
    "program_delete": ({"id", "rev"}, set(), set()),
    "record_notes": (
        {"id", "rev", "title", "load", "notes", "started", "cones", "exclude"},
        set(),
        {"rev"},
    ),
    "record_delete": ({"id"}, set(), set()),
    "set_clock": ({"unix"}, set(), {"clock"}),
}
FIRING_COMMANDS = set(list(COMMANDS)[:11])
ERROR_CODES = {
    "stale",
    "refused",
    "bad_request",
    "invalid",
    "conflict",
    "not_found",
    "internal",
}

STATUS: Shape = {
    "state": one_of(STATES),
    "waiting": flag,
    "paused": flag,
    "change": count(),
    "actions": list_of(one_of(FIRING_COMMANDS)),
    "target_range_c": nullable(lambda v: list_of(num, 2)(v) and len(v) == 2 and v[0] <= v[1]),
    "pause_left_s": count(),
    "levelled_off_c": nullable(num),
    "outcome": nullable(one_of({"finished", "aborted", "fault"})),
    "program": nullable(text),
    "name": nullable(text),
    "cone": nullable(one_of(CONES)),
    "rev": nullable(count()),
    "start_segment": nullable(count(1)),
    "start_c": nullable(num),
    "segment": nullable(count(1)),
    "plan": PLAN,
    "short": list_of(obj({"segment": count(1), "reached_c": num, "wanted_c": num})),
    "changed": flag,
    "cooling_ramp": flag,
    "segment_start_c": nullable(num),
    "setpoint_c": nullable(num),
    "temp_c": nullable(num),
    "peak_c": nullable(num),
    "elapsed_s": count(),
    "hold_left_s": count(),
    "limit_s": count(),
    "cool_to_c": between(20, 300),
    "fault": nullable(obj({"code": one_of(FAULTS), "text": text})),
    "contactor": flag,
    "duty": between(0, 1),
    "heatsink_c": nullable(num),
    "heatsink_warn": flag,
    "tick_mono_s": num,
    "boot_id": text,
    "sensor": obj(
        {
            "valid": flag,
            "age_s": nullable(num),
            "bad_readings": count(),
            "rewrites": count(),
            "problem": nullable(text),
        }
    ),
    "release": text,
    "ended_by": nullable(one_of(ABORT_REASONS)),
    "limits": obj(LIMITS),
    "record": obj(
        {
            "id": nullable(count(1)),
            "error": nullable(text),
            "unsaved": count(),
            "clock": nullable(one_of(CLOCK_RANK)),
        }
    ),
    "interrupted": nullable(
        obj(
            {
                "record_id": count(1),
                "program": nullable(text),
                "name": text,
                "cone": nullable(one_of(CONES)),
                "segment": count(1),
                "elapsed_s": count(),
                "last_temp_c": nullable(num),
                "ended_by": one_of(RESTART_REASONS),
            }
        )
    ),
    "events": list_of(is_event, 16),
    "host": is_null,
    "cones": is_null,
    "forecast": is_null,
}

WITNESS_CONES = list_of(
    obj(
        {
            "shelf": lambda v: text(v) and len(v) <= 24,
            "cone": one_of(CONES),
            "bend": one_of(BENDS),
        }
    ),
    24,
)
NOTES: Shape = {
    "rev": count(),
    "title": lambda v: text(v) and len(v) <= 80,
    "load": lambda v: text(v) and len(v) <= 4000,
    "notes": lambda v: text(v) and len(v) <= 4000,
    "started": nullable(num),
    "cones": WITNESS_CONES,
    "exclude": flag,
}
SUMMARY: Shape = {
    "outcome": one_of({"finished", "aborted", "fault", "interrupted"}),
    "peak": nullable(num),
    "peak_t": nullable(num),
    "heating_s": count(),
    "total_s": count(),
    "on_s": count(),
}
CLOCK = one_of(CLOCK_RANK)
RECORD_LINES: dict[str, Shape] = {
    "begin": {
        "v": exactly(1),
        "id": count(1),
        "cols": lambda v: v == SAMPLE_COLUMNS,
        "sample_s": exactly(10),
        "program": obj(FIRED_PROGRAM),
        "start_segment": count(1),
        "continues": nullable(count(1)),
        "boot": text,
        "mono": num,
        "unix": num,
        "clock_src": CLOCK,
        "info": obj({"release": text, "limits": obj(LIMITS)}),
    },
    "clock": {"unix": num, "src": CLOCK},
    "restarted": {"boot": text, "mono": num, "ended_by": nullable(one_of(RESTART_REASONS))},
    "detail": {
        "dt": exactly(1),
        "temp": list_of(nullable(num), 120),
        "duty": list_of(nullable(between(0, 1)), 120),
    },
    "end": {
        "why": one_of({"cool", "restart", "superseded", "time_limit"}),
        "summary": obj(SUMMARY),
        "started": nullable(num),
        "src": nullable(CLOCK),
    },
}
# Only in a line added after "end", to date a closed record
LATE_CLOCK: Shape = {**RECORD_LINES["clock"], "started": num}
INDEX_ENTRY: Shape = {
    "id": count(1),
    "program": nullable(text),
    "name": text,
    "cone": nullable(one_of(CONES)),
    "continues": nullable(count(1)),
    "outcome": one_of({"finished", "aborted", "fault", "interrupted", "open", "unreadable"}),
    "started": nullable(num),
    "clock": nullable(one_of([*CLOCK_RANK, "owner"])),
    **{k: nullable(num) for k in ("peak", "peak_t", "heating_s", "total_s", "on_s")},
    "title": text,
    "cones": WITNESS_CONES,
    "exclude": flag,
}
