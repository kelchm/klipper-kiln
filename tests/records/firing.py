"""A stand-in firing, and what the Klipper layer would do with the recorder each second."""

import itertools
import math
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from kiln import records
from tests.contract.test_contract_fixtures import FIXTURES, check_lines, load

MONO0 = 1000.0
UNIX0 = 1_798_800_000.0  # what the right clock shows at MONO0
PROGRAM: dict[str, Any] = records.read(str(FIXTURES / "records/0002.jsonl")).events[0]["program"]
LIMITS = load("status/hold.json")["result"]["status"]["kiln"]["limits"]
INFO: dict[str, Any] = {"release": "test", "limits": LIMITS}
HEAT_S = 3000
HOLD_S = 1500


def right(mono: float) -> tuple[float, str]:
    return UNIX0 + mono - MONO0, "ntp"


def unset(mono: float) -> tuple[float, str]:
    """The Pi's clock when nothing has set it: weeks behind"""
    return UNIX0 + mono - MONO0 - 23 * 86400, "unset"


def recorder(
    folder: Path, clock: records.Clock = right, boot: str = "boot-1", threaded: bool = False
) -> records.Recorder:
    return records.Recorder(str(folder), clock, boot, threaded)


def temp_at(t: float) -> float:
    if t <= HEAT_S:
        return 25 + 0.2 * min(t, HOLD_S) + math.sin(t / 7)
    return 20 + (temp_at(HEAT_S) - 20) * math.exp((HEAT_S - t) / 1000)


def event(kind: str, t: float, change: int = 1, **fields: Any) -> dict[str, Any]:
    common = {"event": kind, "change": change, "elapsed_s": round(min(t, HEAT_S))}
    values = {"temp_c": round(temp_at(t), 2), "setpoint_c": round(temp_at(t), 2), "segment": 1}
    return {**common, **values, **fields}


def events_at(t: int) -> Iterator[dict[str, Any]]:
    if t == 0:
        yield event("started", t, program="drying", name="Drying", rev=2)
        yield event("segment_started", t, 2)
    if t == HOLD_S:
        yield event("hold_started", t, 3)
    if t == 2000:
        plan = [{**PROGRAM["segments"][0], "hold_s": 300}, *PROGRAM["segments"][1:]]
        yield event("adjusted", t, 4, what="hold_s", old=120, new=300, plan=plan)
    if t == HEAT_S:
        yield event("heating_done", t, 5)


def begin(rec: records.Recorder, mono: float = MONO0, continues: int | None = None) -> int | None:
    return rec.begin(mono, PROGRAM, 1, INFO, continues)


def drive(
    rec: records.Recorder,
    until: int,
    since: int = 0,
    on: Callable[[int], None] | None = None,
    phase: float = 0.0,
) -> None:
    """Runs the firing from second `since` up to, not including, `until`"""
    for t in range(since, until):
        mono = MONO0 + t + phase
        if t == 0:
            begin(rec)
        for e in events_at(t):
            rec.event(mono, e)
        heating = t < HEAT_S
        duty = 0.5 + 0.5 * math.sin(t / 50) if heating else 0.0
        rec.tick(mono, temp_at(t), temp_at(t) if heating else None, duty, 30.0)
        if on:
            on(t)


def cool(rec: records.Recorder, mono: float, start: float = 200.0, seconds: int = 100_000) -> float:
    """Cools until the record closes. Returns the time."""
    for t in range(seconds):
        rec.tick(mono + t, 20 + (start - 20) * math.exp(-t / 300), None, 0.0, 30.0)
        if t and rec.active is None:
            return mono + t
    raise AssertionError("the record never closed")


def raw(folder: Path, rid: int = 1) -> bytes:
    return (folder / f"{rid:04d}.jsonl").read_bytes()


def in_order(lines: list[records.Line]) -> list[records.Line]:
    """`detail` follows the fault or abort, but has the time of its last reading, which can be a
    little before that. Only it is moved here: the contract's check wants the rest in order."""
    found: list[records.Line] = []
    for x in lines:
        at = len(found)
        if isinstance(x, dict) and x["e"] == "detail":
            assert any(isinstance(y, dict) and y["e"] in ("faulted", "aborted") for y in found)
            while (y := found[at - 1]) and (y[0] if isinstance(y, list) else y["t"]) > x["t"]:
                at -= 1
        found.insert(at, x)
    return found


def checked(folder: Path, rid: int = 1) -> records.Record:
    """Reads a record, and holds every line of it to the contract"""
    lines, skipped = records.parse(raw(folder, rid))
    check_lines(in_order(lines))
    record = records.digest(lines, skipped)
    if record.log.end:
        end = record.log.end
        assert end["summary"] == records.summarise(record)
        rows = [x for x in lines if isinstance(x, list)]
        assert abs(end["summary"]["on_s"] - sum(r[3] * 10 for r in rows)) < 0.501
        if end["why"] == "cool":
            assert rows[-1][1] < 60 and end["summary"]["total_s"] >= end["summary"]["heating_s"]
    return record


def lines_of(record: records.Record, *kinds: str) -> list[dict[str, Any]]:
    return [e for e in record.events if e["e"] in kinds]


def index(folder: Path) -> list[dict[str, Any]]:
    found = records.loads((folder / "index.json").read_bytes())
    assert found["v"] == 1
    entries: list[dict[str, Any]] = found["records"]
    ids = [e["id"] for e in entries]
    assert all(a > b for a, b in itertools.pairwise(ids))
    return entries
