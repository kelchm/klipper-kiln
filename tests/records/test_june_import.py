"""The real firing of 2026-06-28, as a record"""

import itertools
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kiln import import_june, records
from tests.contract import shapes as s

from . import firing

SOURCE = Path(__file__).parents[2] / "data/2026-06-28-accel-fullbore"


@pytest.fixture(scope="module")
def june(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("june")
    assert import_june.write(SOURCE, folder) == 1
    return folder


def test_it_is_a_valid_record(june: Path) -> None:
    record = firing.checked(june)
    assert record.skipped == 0
    assert record.log.end is not None
    assert s.mismatches(record.log.end["summary"], s.SUMMARY) == []
    assert record.plan == import_june.MANUAL_PLAN
    assert [e["e"] for e in record.events] == [
        "begin",
        "clock",
        "started",
        "segment_started",
        "adjusted",
        "aborted",
        "end",
    ]


def test_the_logbook_lists_it(june: Path) -> None:
    (entry,) = firing.index(june)
    assert s.mismatches(entry, s.INDEX_ENTRY) == []
    assert (entry["name"], entry["outcome"], entry["clock"]) == (
        "Accelerated test",
        "aborted",
        "owner",
    )
    assert datetime.fromtimestamp(entry["started"], UTC).date().isoformat() == "2026-06-28"
    assert (entry["peak"], entry["heating_s"], entry["total_s"]) == (871.4, 6958, 7300)
    assert entry["exclude"]
    notes = records.loads((june / "0001.notes.json").read_bytes())
    assert s.mismatches(notes, s.NOTES) == []


def test_gaps_stay_gaps(june: Path) -> None:
    record = firing.checked(june)
    assert record.gaps == [
        [910, 1390],
        [1860, 2050],
        [2080, 2130],
        [2730, 3070],
        [3670, 4370],
        [5570, 5630],
        [6300, 6380],
        [6970, 7030],
    ]


def test_every_sample_is_made_of_real_readings(june: Path) -> None:
    """Each is the average of the readings in its own 10 s, so nothing was invented"""
    _, log = import_june.read_log(SOURCE / "accel_run_full.log")
    snapshot = import_june.read_snapshot(SOURCE / "tempstore_snapshot.json", log)
    rows = firing.checked(june).samples
    used = 0
    for t, temp, *_ in rows:
        in_log = [r.temp for r in log if t - 10 < r.t <= t]
        in_snapshot = [r.temp for r in snapshot if t - 10 < r.t <= t]
        readings = in_log or in_snapshot
        assert temp == pytest.approx(sum(readings) / len(readings), abs=0.006)
        used += len(in_log)
    assert used == len(log)  # and none was left out


def test_the_snapshot_fits_where_it_was_put() -> None:
    _, log = import_june.read_log(SOURCE / "accel_run_full.log")
    snapshot = {r.t: r for r in import_june.read_snapshot(SOURCE / "tempstore_snapshot.json", log)}
    pairs = [(r, snapshot[r.t]) for r in log if r.t in snapshot]
    assert len(pairs) > 50
    assert max(abs(a.temp - b.temp) for a, b in pairs) < 0.5
    # The heatsink was not used to place it
    assert max(abs(a.heatsink - b.heatsink) for a, b in pairs) < 0.5


def test_no_power_means_no_setpoint(june: Path) -> None:
    rows = firing.checked(june).samples
    off = [t for t, _, setpoint, *_ in rows if setpoint is None]
    assert {2690, 2700, 3610, 4370, 6960, 7300} <= set(off)
    assert all(b > a for a, b in itertools.pairwise(off))


def test_it_joins_an_existing_logbook(tmp_path: Path) -> None:
    rec = firing.recorder(tmp_path)
    firing.drive(rec, 20)
    rec.close(firing.MONO0 + 20)
    before = firing.raw(tmp_path)
    assert import_june.write(SOURCE, tmp_path) == 2
    assert firing.raw(tmp_path).startswith(before)
    assert firing.checked(tmp_path, 2).log.outcome == "aborted"
    assert firing.recorder(tmp_path).begin(5000, firing.PROGRAM, 1, firing.INFO) == 3
