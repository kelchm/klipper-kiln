"""The real firing of 2026-06-28, as a record"""

import errno
import itertools
import os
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


def finished(folder: Path) -> None:
    """One firing, closed at a cold restart"""
    firing.drive(firing.recorder(folder), 20)
    rec = firing.recorder(folder)
    rec.tick(firing.MONO0 + 30, 20.0, None, 0.0, 30.0)
    rec.close(firing.MONO0 + 30)


def files(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def test_it_joins_an_existing_logbook(tmp_path: Path) -> None:
    finished(tmp_path)
    before = firing.raw(tmp_path)
    assert import_june.write(SOURCE, tmp_path) == 2
    assert firing.raw(tmp_path).startswith(before)
    assert firing.checked(tmp_path, 2).log.outcome == "aborted"
    assert firing.recorder(tmp_path).begin(5000, firing.PROGRAM, 1, firing.INFO) == 3


@pytest.mark.parametrize("later", [False, True])
def test_it_leaves_an_unfinished_firing_alone(tmp_path: Path, later: bool) -> None:
    rec = firing.recorder(tmp_path)
    firing.drive(rec, 1000)
    rec.close(firing.MONO0 + 1000)
    if later:  # and one that can't be read
        (tmp_path / "0002.jsonl").write_bytes(b"")
    before = files(tmp_path)
    with pytest.raises(records.RecordError, match="Firing 1 is not finished"):
        import_june.write(SOURCE, tmp_path)
    assert files(tmp_path) == before
    if not later:
        found = firing.recorder(tmp_path).interrupted()
        assert found and found["record_id"] == 1


@pytest.mark.parametrize("fails", ["write", "notes", "record", "folder"])
def test_a_failed_import_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    finished(tmp_path)
    before = files(tmp_path)
    fsync, replace, sync_folder = os.fsync, os.replace, records._sync_folder
    full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def broken_fsync(fd: int) -> None:
        if fails == "write" and os.fstat(fd).st_size > 10_000:
            raise full
        fsync(fd)

    def broken_replace(old: str, new: str) -> None:
        if new.endswith({"notes": "0002.notes.json", "record": "0002.jsonl"}.get(fails, "-")):
            raise full
        replace(old, new)

    def broken_sync(folder: str) -> None:
        if fails == "folder" and (tmp_path / "0002.jsonl").exists():
            raise full
        sync_folder(folder)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", broken_fsync)
        patch.setattr(os, "replace", broken_replace)
        patch.setattr(records, "_sync_folder", broken_sync)
        with pytest.raises(OSError, match="No space left"):
            import_june.write(SOURCE, tmp_path)
    assert files(tmp_path) == before
    assert import_june.write(SOURCE, tmp_path) == 2


def test_an_index_that_cannot_be_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    finished(tmp_path)
    before = files(tmp_path)
    replace = os.replace
    allowed = 0

    def broken(old: str, new: str) -> None:
        nonlocal allowed
        if new.endswith("index.json"):
            allowed -= 1
            if allowed < 0:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        replace(old, new)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", broken)
        with pytest.raises(OSError, match="No space left"):
            import_june.write(SOURCE, tmp_path)
        assert files(tmp_path) == before  # found out before anything was added
        allowed = 1
        with pytest.raises(OSError, match=r"Firing 2 was imported, but not listed.*No space left"):
            import_june.write(SOURCE, tmp_path)
    assert files(tmp_path)["index.json"] == before["index.json"]
    firing.recorder(tmp_path)
    assert [e["id"] for e in firing.index(tmp_path)] == [2, 1]
    assert firing.checked(tmp_path, 2).log.outcome == "aborted"


def test_a_folder_still_being_written_to(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(records, "OWNER_WAIT_S", 0.05)
    rec = firing.recorder(tmp_path, threaded=True)
    with pytest.raises(OSError, match="stuck writing"):
        import_june.write(SOURCE, tmp_path)
    rec.close(firing.MONO0, timeout=30)
    assert not list(tmp_path.glob("0*"))
