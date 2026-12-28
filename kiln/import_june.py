"""Turns the first high-temperature test, in data/2026-06-28-accel-fullbore/, into a record.

    python -m kiln.import_june data/2026-06-28-accel-fullbore <records folder>

Run it while Klipper is stopped: the running recorder keeps its own list of the records.

That firing ran on the old macros, so some of it has no exact equivalent in the format:
- The log lacks several stretches. The temperature_store snapshot has real readings for part of
  them. The rest stay gaps: nothing is interpolated.
- The heater was off twice in the middle (idle timeout). Those samples have no setpoint.
- The log stops at 404 C, so the record is closed the way a cold restart would close it.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import math
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import records

# Only the day is known. Noon in New York is the same day all over the Americas and Europe
STARTED = round(datetime(2026, 6, 28, 16, tzinfo=UTC).timestamp())
FULL_POWER_C = 1220.0
PROGRAM: dict[str, Any] = {
    "format": 1,
    "id": "accel",
    "rev": 0,
    "name": "Accelerated test",
    "cone": "6",
    "notes": "",
    "cool_to_c": 200.0,
    "segments": [
        {"rate_c_per_h": 300.0, "target_c": 1100.0, "hold_s": 0, "label": ""},
        {"rate_c_per_h": 150.0, "target_c": 1180.0, "hold_s": 0, "label": ""},
        {"rate_c_per_h": 80.0, "target_c": 1225.0, "hold_s": 600, "label": ""},
    ],
}
MANUAL_PLAN = [{"rate_c_per_h": None, "target_c": FULL_POWER_C, "hold_s": 0, "label": "Manual"}]
# The macros had no such limits. The format wants them, so these are today's
LIMITS: dict[str, float] = {
    "min_target_c": 20.0,
    "max_target_c": 1230.0,
    "nudge_c": 50.0,
    "min_rate_c_per_h": 1.0,
    "max_rate_c_per_h": 3000.0,
    "max_segments": 20,
    "max_hold_s": 86400,
    "max_program_s": 259200,
    "manual_hold_s": 14400,
    "pause_max_s": 7200,
    "holdback_c": 15.0,
    "arrive_c": 5.0,
    "heatsink_warn_c": 80.0,
    "heatsink_max_c": 90.0,
}


@dataclass
class Reading:
    t: int  # seconds since the log began
    temp: float
    target: float
    duty: float
    heatsink: float


def read_log(path: Path) -> tuple[int, list[Reading]]:
    """The Pi's (wrong) clock at the first line, and every line"""
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        first, *rest = line.split()
        if first.isdigit():
            v = dict(x.split("=", 1) for x in rest)
            values = (float(v[k]) for k in ("chamber", "target", "pow", "hs"))
            found.append(Reading(int(first), *values))
    began = found[0].t
    for r in found:
        r.t -= began
    return began, found


def read_snapshot(path: Path, log: list[Reading]) -> list[Reading]:
    """One reading a second, without times. They are found by sliding the snapshot along the log
    until the chamber temperatures match."""
    result = json.loads(path.read_text(encoding="utf-8"))["result"]
    kiln = result["heater_generic kiln"]
    temps = kiln["temperatures"]
    best, start = math.inf, 0
    for at in range(log[-1].t - len(temps) + 1):
        both = [(temps[r.t - at], r.temp) for r in log if 0 <= r.t - at < len(temps)]
        if len(both) >= 50:  # fewer could match by luck, at the edge of a gap
            misfit = sum((a - b) ** 2 for a, b in both) / len(both)
            if misfit < best:
                best, start = misfit, at
    if best > 0.5**2:
        raise ValueError("The snapshot does not fit the log")
    heatsink = result["temperature_sensor ssr_heatsink"]["temperatures"]
    columns = zip(temps, kiln["targets"], kiln["powers"], heatsink, strict=True)
    return [Reading(start + i, *values) for i, values in enumerate(columns)]


def samples(log: list[Reading], snapshot: list[Reading]) -> list[records.Line]:
    """Averages over the 10 s ending at t. The snapshot is used only where the log has nothing."""

    def windows(readings: list[Reading]) -> dict[int, list[Reading]]:
        found: dict[int, list[Reading]] = {}
        for r in readings:
            found.setdefault(math.ceil(r.t / records.SAMPLE_S) * records.SAMPLE_S, []).append(r)
        return found

    def mean(values: list[float]) -> float:
        return sum(values) / len(values)

    rows: list[records.Line] = []
    for t, group in sorted((windows(snapshot) | windows(log)).items()):
        rows.append(
            [
                t,
                round(mean([r.temp for r in group]), 2),
                group[-1].target or None,
                round(mean([r.duty for r in group]), 2),
                round(group[-1].heatsink, 1),
            ]
        )
    return rows


def events(log: list[Reading]) -> list[records.Line]:
    found: list[records.Line] = []

    def add(kind: str, at: Reading, before: Reading, **fields: Any) -> None:
        common = {"t": at.t, "e": kind, "change": len(found) + 1, "elapsed_s": at.t}
        values = {"temp_c": before.temp, "setpoint_c": before.target, "segment": 1}
        found.append({**common, **values, **fields})

    first = log[0]
    add("started", first, first, program=PROGRAM["id"], name=PROGRAM["name"], rev=0)
    add("segment_started", first, first)
    # When the program was given up for full power, by hand
    i = next(i for i, r in enumerate(log) if r.target == FULL_POWER_C)
    old = PROGRAM["segments"][0]["target_c"]
    change = {"what": "target_c", "old": old, "new": FULL_POWER_C, "plan": MANUAL_PLAN}
    add("adjusted", log[i], log[i - 1], **change)
    # The last time the heat went off is the abort
    i = max(i for i, r in enumerate(log) if r.target)
    add("aborted", log[i + 1], log[i], reason="console")
    return found


def convert(source: Path, rid: int) -> tuple[list[records.Line], dict[str, Any]]:
    """The record's lines and its notes"""
    began, log = read_log(source / "accel_run_full.log")
    snapshot = read_snapshot(source / "tempstore_snapshot.json", log)
    begin = {
        "v": 1,
        "id": rid,
        "t": 0,
        "e": "begin",
        "cols": records.COLS,
        "sample_s": records.SAMPLE_S,
        "program": PROGRAM,
        "start_segment": 1,
        "continues": None,
        "boot": "imported",
        "mono": 0.0,
        "unix": began,
        "clock_src": "unset",
        "info": {"release": "macros", "limits": LIMITS},
    }
    clock = {"t": 0, "e": "clock", "unix": began, "src": "unset"}
    body = events(log) + samples(log, snapshot)
    body.sort(key=lambda x: x[0] if isinstance(x, list) else x["t"])  # events first at the same t
    lines: list[records.Line] = [begin, clock, *body]
    record = records.digest(lines)
    record.log.close("restart")
    lines.append(
        {
            "t": record.log.last_t,
            "e": "end",
            "why": "restart",
            "summary": records.summarise(record),
            "started": record.started,
            "src": record.clock,
        }
    )
    off = [r.t for a, r in itertools.pairwise(log) if a.target and not r.target]
    marker = next(x for x in (source / "accel_run_full.log").read_text().split() if "ts=" in x)
    fan = int(marker.removeprefix("ts=")) - began

    def clock_time(t: int) -> str:
        return f"{t // 3600}:{t % 3600 // 60:02d}"

    notes = {
        "rev": 1,
        "title": "First full-power test, empty kiln",
        "load": "Empty",
        "notes": "\n".join(
            [
                "Imported from the log of the old macros. Only the day of the date is known.",
                "The log has gaps. Nothing was filled in, so they show as gaps.",
                "Began as a program at 300 C/h, given up for full power by hand at about 290 C.",
                f"The idle timeout switched the heater off at {clock_time(off[0])} and "
                f"{clock_time(off[1])}, both by mistake.",
                f"A fan was added to the SSR heatsink at {clock_time(fan)}.",
                "Stopped by hand. Then the lid was cracked and a fan pointed at the kiln, so the "
                "cooling is not natural. The log stops at 404 C.",
            ]
        ),
        "started": STARTED,
        "cones": [],
        "exclude": True,
    }
    return lines, notes


def write(source: Path, folder: Path) -> int:
    """Adds the firing under the next free number, all of it or nothing, and lists it"""
    folder.mkdir(parents=True, exist_ok=True)
    # Before the recorder opens the folder: it would close all but the newest of these
    for rid in records.numbers(str(folder))[1]:
        log = records.read(str(folder / f"{rid:04d}.jsonl")).log
        if log.head and not log.end:
            text = f"Firing {rid} is not finished. Start Klipper, so it can finish it, then stop it"
            raise records.RecordError("refused", text)
    rid = _open(folder).next_id
    lines, notes = convert(source, rid)
    record, beside = folder / f"{rid:04d}.jsonl", folder / f"{rid:04d}.notes.json"
    text = "".join(records.dumps(x) + "\n" for x in lines)
    try:
        # The record last: without it there is no firing
        records.put((str(beside), records.dumps(notes).encode()), (str(record), text.encode()))
    except OSError:
        for path in (record, beside):
            with contextlib.suppress(OSError):
                path.unlink()
        raise
    try:
        _open(folder)  # lists it
    except OSError as e:
        done = f"Firing {rid} was imported, but not listed. Klipper lists it when it starts"
        raise OSError(f"{done}: {e}") from e
    return rid


def _open(folder: Path) -> records.Recorder:
    recorder = records.Recorder(str(folder), threaded=False)
    recorder.close(0)
    if error := recorder.status()["error"]:
        raise OSError(error)
    return recorder


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: python -m kiln.import_june <data folder> <records folder>")
    try:
        print(f"Firing {write(Path(sys.argv[1]), Path(sys.argv[2]))}")
    except (OSError, records.RecordError) as e:
        sys.exit(str(e))
