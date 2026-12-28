"""The recorder and the reader, against docs/contract.md section 6 and a card that misbehaves"""

import copy
import errno
import itertools
import json
import logging
import math
import os
import random
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import CancelledError, Future
from pathlib import Path
from typing import Any

import pytest

from kiln import records
from tests.contract import shapes as s
from tests.contract.test_contract_fixtures import EVENTS, EXPECTED, FIXTURES, ROOT, load, outcome

from . import firing
from .firing import HEAT_S, MONO0, UNIX0, checked, cool, drive, index, lines_of, raw, recorder

RECORDS = FIXTURES / "records"
NOTES = {k: v for k, v in load("records/0001.notes.json").items() if k != "rev"}


@pytest.fixture(scope="module")
def whole(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """What an undisturbed firing writes, up to t 5999"""
    folder = tmp_path_factory.mktemp("whole")
    rec = recorder(folder)
    drive(rec, 6000)
    assert rec.active is None and rec.status()["error"] is None
    return raw(folder)


def refusal(future: Future[Any]) -> tuple[str, str]:
    e = future.exception(timeout=10)
    assert isinstance(e, records.RecordError)
    assert e.code in s.ERROR_CODES
    return e.code, e.text


# ---- The reader, against the shared fixtures


@pytest.mark.parametrize("name", EXPECTED)
def test_reads_the_fixtures_as_expected(name: str) -> None:
    record = records.read(str(RECORDS / f"{name}.jsonl"))
    assert {
        "about": EXPECTED[name]["about"],
        "samples": len(record.samples),
        "last_t": record.samples[-1][0],
        "gaps": record.gaps,
        "shifts": [x.shift for x in record.log.sessions],
        "started": record.started,
        "clock": record.clock,
        "outcome": record.log.outcome,
        "skipped_lines": record.skipped,
        "plan_as_fired": record.plan,
    } == EXPECTED[name]
    if record.log.end:
        assert records.summarise(record) == record.log.end["summary"]


def test_builds_the_fixture_index(tmp_path: Path) -> None:
    for damaged in (None, b"", b'{"v":1,"rec', b"\0" * 500):
        folder = tmp_path / str(damaged)[:6]
        shutil.copytree(RECORDS, folder)
        (folder / "index.json").unlink()
        if damaged is not None:
            (folder / "index.json").write_bytes(damaged)
        recorder(folder)
        assert json.loads((folder / "index.json").read_bytes()) == load("records/index.json")


@pytest.mark.parametrize(
    "last",
    [
        [],
        [{"e": "end", "why": "restart"}],
        [{"e": "end", "why": "superseded"}],
        [{"e": "aborted", "reason": "klipper_shutdown"}],
        [{"e": "aborted", "reason": "restart"}, {"e": "heating_done"}],
        [{"e": "aborted", "reason": "web"}, {"e": "end", "why": "superseded"}],
        [{"e": "heating_done"}, {"e": "end", "why": "restart"}],
        [{"e": "faulted"}, {"e": "restarted"}, {"e": "end", "why": "restart"}],
        [{"e": "restarted"}, {"e": "faulted"}],
    ],
)
def test_outcome_agrees_with_the_contract_test(last: list[dict[str, Any]]) -> None:
    lines: list[records.Line] = [{**x, "t": 100 + i} for i, x in enumerate(last)]
    assert records.digest([[0, 21.4, 21.4, 0.0, 21.0], *lines]).log.outcome == outcome(last)


def test_heating_time_is_the_ending_event_or_else_the_last_sample_before() -> None:
    rows: list[records.Line] = [[t, 100.0, None, 0.5, 30.0] for t in (10, 20, 30)]
    for line, expected in [
        ({"e": "heating_done", "t": 33.6}, 34),
        ({"e": "faulted", "t": 33.4}, 33),
        ({"e": "aborted", "t": 31, "reason": "restart"}, 31),
        ({"e": "restarted", "t": 90}, 30),
        ({"e": "end", "t": 99, "why": "superseded"}, 30),
    ]:
        later: records.Line = [100, 90.0, None, 0.0, 30.0]
        assert records.summarise(records.digest([*rows, line, later])) == {
            "outcome": outcome([line]),
            "peak": 100.0,
            "peak_t": 10,
            "heating_s": expected,
            "total_s": 100,
            "on_s": 15,
        }


def test_unreadable_lines_are_skipped() -> None:
    good = b"[10,1.0,null,0.0,null]\n"
    bad = [b"[20,1.0", b"\0\0\0", b"\xff\xfe", b"17", b"null", b"[]", b'{"t":1}', b"[1,NaN,1,1,1]"]
    bad += [b'["x",1,1,1,1]', b"[" * 100_000, b"[1%s,1,1,1,1]" % (b"0" * 400)]
    assert records.parse(good + b"\n".join(bad) + b"\n" + good) == (
        [[10, 1.0, None, 0.0, None]] * 2,
        len(bad),
    )


# ---- What gets written


def test_a_whole_firing(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    seen = []
    drive(rec, 6000, on=lambda t: seen.append(rec.status()) if t == 100 else None)
    assert seen == [{"id": 1, "error": None, "unsaved": 0, "clock": "ntp"}]
    assert rec.status() == {"id": None, "error": None, "unsaved": 0, "clock": None}

    record = checked(tmp_path)
    assert record.gaps == [] and record.skipped == 0
    assert [x[0] for x in record.samples] == list(range(0, len(record.samples) * 10, 10))
    assert record.plan[0]["hold_s"] == 300
    kinds = ["begin", "clock", "started", "segment_started", "hold_started", "adjusted"]
    assert [e["e"] for e in record.events] == [*kinds, "heating_done", "end"]
    end = lines_of(record, "end")[0]
    assert end["why"] == "cool" and end["started"] == UNIX0 and end["src"] == "ntp"
    assert end["summary"]["outcome"] == "finished" and end["summary"]["heating_s"] == HEAT_S
    # Averages over the 10 s ending at t
    for t, temp, setpoint, *_ in record.samples[1:]:
        assert temp == pytest.approx(sum(map(firing.temp_at, range(t - 9, t + 1))) / 10, abs=0.006)
        assert (setpoint is None) == (t >= HEAT_S)

    (entry,) = index(tmp_path)
    assert s.mismatches(entry, s.INDEX_ENTRY) == []
    assert entry["outcome"] == "finished" and entry["started"] == UNIX0


@pytest.mark.parametrize("phase", [0.04, 0.3, 0.97])
def test_ticks_that_do_not_fall_on_whole_seconds(tmp_path: Path, phase: float) -> None:
    rec = recorder(tmp_path)
    drive(rec, 6000, phase=phase)
    record = checked(tmp_path)
    assert record.gaps == [] and record.log.end
    assert len(record.samples) == pytest.approx(record.samples[-1][0] / 10, abs=1)


def test_every_core_event_is_kept_as_it_was(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    firing.begin(rec)
    for i, e in enumerate(EVENTS):
        rec.event(MONO0 + i, e)
        rec.tick(MONO0 + i, 100.0, 100.0, 0.5, 30.0)
    core = [e for e in checked(tmp_path).events if e["e"] in s.EVENT_FIELDS]
    assert core == [
        {"t": i, **{("e" if k == "event" else k): v for k, v in e.items()}}
        for i, e in enumerate(EVENTS)
    ]


def test_a_missing_reading_is_null(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    drive(rec, 100)
    for t in range(100, 140):
        broken = [None, 0.0, float("nan"), float("inf")][t // 10 - 10]
        rec.tick(MONO0 + t, broken, None, 0.0, None if t < 120 else float("nan"))
    rows = checked(tmp_path).samples
    # 100 still belongs to the 10 s before
    assert [r[1] is None for r in rows[-3:]] == [True] * 3 and rows[-4][1] is not None
    assert [r[4] for r in rows[-3:]] == [None] * 3 and rec.status()["error"] is None


def test_one_second_detail_after_a_fault(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    drive(rec, 305)
    rec.event(MONO0 + 305, firing.event("faulted", 305, code="jumped", text="Jumped"))
    assert lines_of(checked(tmp_path), "faulted") and not lines_of(checked(tmp_path), "detail")
    rec.tick(MONO0 + 305, 77.77, None, 0.0, 30.0)  # the layer passes on events first
    (detail,) = lines_of(checked(tmp_path), "detail")
    assert detail["t"] == 305 and len(detail["temp"]) == len(detail["duty"]) == 120
    assert detail["temp"][-1] == 77.77
    assert detail["temp"][0] == round(firing.temp_at(186), 2)


def test_detail_is_written_at_once_when_klipper_goes_down(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    drive(rec, 50)
    rec.event(MONO0 + 50, firing.event("aborted", 50, reason="klipper_shutdown"))
    (detail,) = lines_of(checked(tmp_path), "detail")
    assert detail["t"] == 49 and len(detail["temp"]) == 50  # there was no reading at 50


@pytest.mark.parametrize("ending", ["restart", "klipper_shutdown", "close", "begin"])
def test_detail_lines_up_with_the_samples(tmp_path: Path, ending: str) -> None:
    rec = recorder(tmp_path)
    firing.begin(rec)
    for t in range(50):
        rec.tick(MONO0 + t, 100.0 + t, None, t / 100, 30.0)
    owner = ending in ("close", "begin")
    aborted = firing.event("aborted", 50, reason="web" if owner else ending)
    rec.event(MONO0 + 50, aborted)
    if ending == "close":
        rec.close(MONO0 + 50.4)
    if ending == "begin":
        firing.begin(rec, MONO0 + 50.4)
    record = checked(tmp_path)
    (detail,) = lines_of(record, "detail")
    first = detail["t"] - len(detail["temp"]) + 1
    assert first == 0
    rows = [r for r in record.samples if 0 < r[0] <= detail["t"]]
    assert [r[0] for r in rows] == [10, 20, 30, 40]
    for t, temp, _, duty, _ in rows:
        window = slice(int(t - 9 - first), int(t + 1 - first))
        assert temp == pytest.approx(sum(detail["temp"][window]) / 10, abs=0.006)
        assert duty == pytest.approx(sum(detail["duty"][window]) / 10, abs=0.006)


def test_late_and_missed_ticks_do_not_shift_the_detail(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    firing.begin(rec)
    for t in range(56):
        if t != 33:
            rec.tick(MONO0 + t + 0.1 * (t == 10), 100.0 + t * t, None, t / 100, 30.0)
    rec.event(MONO0 + 55, firing.event("aborted", 55, reason="web"))
    record = checked(tmp_path)
    (detail,) = lines_of(record, "detail")
    # The tick at 10.1 is after the sample at 10, so it shares a second with the one at 11
    missing = (10, 33)
    assert detail["t"] == 55
    assert detail["temp"] == [None if t in missing else 100.0 + t * t for t in range(56)]
    assert detail["duty"] == [None if t in missing else t / 100 for t in range(56)]
    rows = [r for r in record.samples if r[0]]
    assert [r[0] for r in rows] == [10, 20, 30, 40, 50]
    for t, temp, _, duty, _ in rows:
        for value, name in ((temp, "temp"), (duty, "duty")):
            good = [x for x in detail[name][t - 9 : t + 1] if x is not None]
            assert value == pytest.approx(sum(good) / len(good), abs=0.006)


@pytest.mark.parametrize("seed", range(20))
def test_detail_matches_the_samples_whatever_the_ticks_do(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    rec = recorder(tmp_path)
    firing.begin(rec)
    phase = rng.random()
    for t in range(1, 300):
        if rng.random() < 0.9:
            temp = None if rng.random() < 0.1 else rng.uniform(100, 900)
            rec.tick(MONO0 + t + phase + rng.uniform(-0.45, 0.45), temp, None, rng.random(), 30.0)
    rec.event(MONO0 + 301, firing.event("faulted", 301, code="internal", text="x"))
    firing.begin(rec, MONO0 + 301)
    record = checked(tmp_path)
    (detail,) = lines_of(record, "detail")
    first = detail["t"] - len(detail["temp"]) + 1
    assert 110 < len(detail["temp"]) <= 120
    rows = [r for r in record.samples if first + 9 <= r[0] <= detail["t"]]
    assert len(rows) >= 10
    for t, temp, _, duty, _ in rows:
        for value, name in ((temp, "temp"), (duty, "duty")):
            good = [x for x in detail[name][t - 9 - first : t + 1 - first] if x is not None]
            assert value == (pytest.approx(sum(good) / len(good), abs=0.011) if good else None)


def test_no_detail_without_a_reading(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    firing.begin(rec)
    rec.event(MONO0, firing.event("aborted", 0, reason="restart"))
    record = checked(tmp_path)
    assert lines_of(record, "aborted") and not lines_of(record, "detail")
    assert rec.status()["error"] is None


def test_a_fault_just_before_closing_keeps_its_detail(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    drive(rec, 50)
    rec.event(MONO0 + 50, firing.event("faulted", 50, code="internal", text="x"))
    rec.close(MONO0 + 50)
    assert lines_of(checked(tmp_path), "detail")


def test_a_new_firing_closes_the_old_one(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    drive(rec, 333)
    assert firing.begin(rec, MONO0 + 333.4) == 2
    rec.event(MONO0 + 333.4, firing.event("started", 0, program="drying", name="Drying", rev=2))
    first, second = checked(tmp_path, 1), checked(tmp_path, 2)
    end = lines_of(first, "end")[0]
    assert (end["why"], end["t"], end["summary"]["outcome"]) == ("superseded", 333.4, "interrupted")
    assert end["summary"]["heating_s"] == 330
    assert [e["e"] for e in second.events] == ["begin", "clock", "started"]
    assert [e["outcome"] for e in index(tmp_path)] == ["open", "interrupted"]


def test_a_cool_sample_from_before_the_abort_does_not_close_it(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    firing.begin(rec)
    for t in range(19):
        rec.tick(MONO0 + t, 59.0 if t <= 10 else 61.0, 70.0, 1.0, 30.0)
    rec.event(MONO0 + 19, firing.event("aborted", 19, reason="web"))
    rec.tick(MONO0 + 19, 61.0, None, 0.0, 30.0)
    assert rec.status()["id"] == 1 and not lines_of(checked(tmp_path), "end")
    for t in range(20, 60):
        rec.tick(MONO0 + t, 61.0 if t <= 40 else 59.0, None, 0.0, 30.0)
    (end,) = lines_of(checked(tmp_path), "end")
    assert (end["why"], end["t"]) == ("cool", 50)
    assert (end["summary"]["heating_s"], end["summary"]["total_s"]) == (19, 50)


def test_recording_stops_72_hours_after_the_heat(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    drive(rec, HEAT_S + 1)
    for t in range(HEAT_S + 600, HEAT_S + 74 * 3600, 600):  # a lost thermocouple never gets cool
        rec.tick(MONO0 + t, None, None, 0.0, 30.0)
    end = lines_of(checked(tmp_path), "end")[0]
    assert end["why"] == "time_limit" and end["summary"]["outcome"] == "finished"
    assert end["t"] == HEAT_S + 72 * 3600 + 600


def test_a_manual_hold(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    program = {**firing.PROGRAM, "id": None, "rev": None, "name": "Manual"}
    assert rec.begin(MONO0, program, 1, firing.INFO, 7) == 1
    checked(tmp_path)
    (entry,) = index(tmp_path)
    assert (entry["program"], entry["name"], entry["continues"]) == (None, "Manual", 7)


# ---- The firing never notices


def test_no_firing_call_raises(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    drive(rec, 20)
    bad: Any = object()
    assert rec.tick(MONO0 + 20, bad, bad, bad, bad) is None
    assert rec.event(MONO0 + 20, bad) is None
    assert rec.event(MONO0 + 20, {"event": "adjusted", "new": float("nan")}) is None
    assert rec.tick(MONO0 + 20, 10**400, 10**400, 10**400, 10**400) is None
    assert "event" in rec.status()["error"]
    drive(rec, 40, since=21)
    assert len(checked(tmp_path).samples) == 4  # and it carries on
    assert rec.begin(MONO0 + 40, {"name": float("inf")}, 1, bad) is None
    assert rec.status()["id"] is None and rec.status()["error"]
    rec.tick(MONO0 + 41, 50.0, None, 0.0, 30.0)
    assert firing.begin(rec, MONO0 + 50) == 3  # the number is not tried again
    assert rec.status()["error"] is None


def test_a_log_that_cannot_be_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            used.append(threading.current_thread())
            raise OSError(errno.ENOSPC, "No space left on device")

    used: list[threading.Thread] = []
    handler = Broken()
    logging.getLogger().addHandler(handler)
    try:
        monkeypatch.setattr(records, "BUFFER_MAX", 5_000)
        monkeypatch.setattr(records, "BUFFER_EVENTS", 1_000)
        rec = recorder(tmp_path, threaded=True)
        bad: Any = object()
        firing.begin(rec)
        rec.event(MONO0, bad)
        rec.disk.pwrite = lambda fd, data, at: 0
        drive(rec, 3000, since=1)  # and the buffer runs over
        assert firing.begin(rec, MONO0 + 3000) is None
        rec.close(MONO0 + 3000, timeout=30)
        assert rec.disk.thread and not rec.disk.thread.is_alive()
        assert used and set(used) == {rec.disk.thread}  # a firing call never waits for the log
    finally:
        logging.getLogger().removeHandler(handler)


def test_no_firing_call_touches_the_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With the Pi's own clock. Where its time comes from is looked up by the disk thread"""
    synced = tmp_path / "synchronized"
    monkeypatch.setattr(records, "SYNCED_FILE", str(synced))
    rec = records.Recorder(str(tmp_path / "records"), boot="boot-1")
    here, real = threading.current_thread(), os.stat
    looked = threading.Event()

    def exists(path: str) -> bool:
        assert threading.current_thread() is not here, path
        try:
            real(path)
        except OSError:
            return False
        if path == str(synced):
            looked.set()
        return True

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "exists", exists)
        firing.begin(rec)
        assert rec.status()["clock"] in ("unset", "rtc")
        synced.touch()
        drive(rec, 20, since=1)
        assert looked.wait(10)
        while rec.system_clock.src != "ntp":  # it was looked up just now
            time.sleep(0.001)
        drive(rec, 40, since=20)
        assert rec.status()["clock"] == "ntp" and rec.status()["error"] is None
    rec.close(MONO0 + 40, timeout=30)


def test_unreadable_folder_at_startup(tmp_path: Path) -> None:
    folder = tmp_path / "records"
    folder.write_text("not a folder")
    for threaded in (False, True):
        rec = recorder(folder, threaded=threaded)
        drive(rec, 50)
        status = rec.status()
        assert status["error"] and (status["id"], status["unsaved"]) == (None, 0)
        assert rec.interrupted() is None
        assert refusal(rec.save_notes(1, {**NOTES, "rev": 0}))[0] == "refused"
        assert refusal(rec.delete(1))[0] == "refused"
        assert rec.set_clock(MONO0, UNIX0) == "ntp"
        rec.close(MONO0 + 50)
    assert folder.read_text() == "not a folder"


def test_deleted_folder_that_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It holds numbers that must not be used again"""
    real = os.listdir

    def listdir(path: str) -> list[str]:
        if path.endswith("deleted"):
            raise OSError(errno.EIO, "Input/output error")
        return real(path)

    monkeypatch.setattr(os, "listdir", listdir)
    rec = recorder(tmp_path)
    assert firing.begin(rec) is None and rec.status()["error"] == "Input/output error"
    assert real(tmp_path) == []


# ---- A card that misbehaves


class Card:
    """Stands in for the disk calls. Refuses to grow the file past `room`, after a short write."""

    def __init__(self, rec: records.Recorder) -> None:
        self.room: int | None = None
        self.write_error = self.sync_error = self.safe = 0
        rec.disk.pwrite = self.pwrite
        rec.disk.fsync = self.fsync

    def pwrite(self, fd: int, data: bytes, at: int) -> int:
        if self.write_error:
            raise OSError(self.write_error, os.strerror(self.write_error))
        if self.room is not None:
            data = data[: max(0, self.room - at)]
            if not data:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return os.pwrite(fd, data, at)

    def fsync(self, fd: int) -> None:
        if self.sync_error:
            os.ftruncate(fd, self.safe)  # a failed sync can lose all since the last good one
            raise OSError(self.sync_error, os.strerror(self.sync_error))
        os.fsync(fd)
        self.safe = os.fstat(fd).st_size


def failing(card: Card, what: str, on: bool) -> None:
    if what == "full":
        card.room = 8_001 if on else None
    elif what == "read-only":
        card.write_error = errno.EROFS if on else 0
    else:
        card.sync_error = errno.EIO if on else 0


@pytest.mark.parametrize("what", ["full", "read-only", "sync"])
def test_a_failing_card_then_recovery(tmp_path: Path, whole: bytes, what: str) -> None:
    rec = recorder(tmp_path)
    card = Card(rec)
    seen = []

    def on(t: int) -> None:
        if t == 1505:
            failing(card, what, True)
        if t == 4000:
            seen.append((rec.status(), raw(tmp_path)))
        if t == 4001:
            failing(card, what, False)

    drive(rec, 6000, on=on)
    status, partial = seen[0]
    words = {"full": "No space left", "read-only": "ead-only", "sync": "nput/output"}
    assert words[what] in status["error"] and status["unsaved"] > 1000 and status["id"] == 1
    assert whole.startswith(partial) and len(partial) < len(whole)
    assert raw(tmp_path) == whole
    assert rec.status()["error"] is None and rec.status()["unsaved"] == 0
    assert index(tmp_path)[0]["outcome"] == "finished"


def test_a_folder_made_read_only(tmp_path: Path, whole: bytes) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can write anywhere")
    rec = recorder(tmp_path)
    tmp_path.chmod(0o500)
    try:
        drive(rec, 3000)
        assert "denied" in rec.status()["error"] and rec.status()["unsaved"] > 5000
        assert not (tmp_path / "0001.jsonl").exists()
    finally:
        tmp_path.chmod(0o700)
    drive(rec, 6000, since=3000)
    assert raw(tmp_path) == whole and rec.status()["error"] is None


def test_the_buffer_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(records, "BUFFER_MAX", 15_000)
    monkeypatch.setattr(records, "BUFFER_EVENTS", 5_000)
    rec = recorder(tmp_path)
    card = Card(rec)
    drive(rec, 100)
    card.write_error = errno.ENOSPC
    most = 0

    def on(t: int) -> None:
        nonlocal most
        most = max(most, rec.disk.held)
        if t == 5000:
            card.write_error = 0

    drive(rec, 6000, since=100, on=on)
    assert 9_900 < most <= 15_000
    record = checked(tmp_path)
    assert record.skipped == 0 and len(record.gaps) == 1  # whole samples are missing, visibly
    assert lines_of(record, "adjusted", "heating_done") and record.log.end
    # It works again, but what is missing stays missing
    assert "no room" in rec.status()["error"] and rec.status()["unsaved"] == 0
    assert firing.begin(rec, MONO0 + 6000) == 2 and rec.status()["error"] is None


def test_written_bytes_that_are_not_forced_count_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "BUFFER_MAX", 15_000)
    monkeypatch.setattr(records, "BUFFER_EVENTS", 5_000)
    rec = recorder(tmp_path)
    drive(rec, 100)
    stuck, gate = threading.Event(), threading.Event()

    def fsync(fd: int) -> None:
        if threading.current_thread() is not threading.main_thread():
            stuck.set()
            assert gate.wait(30)
        os.fsync(fd)

    rec.close(MONO0 + 100)
    rec = recorder(tmp_path, threaded=True)
    rec.disk.fsync = fsync
    rec.tick(MONO0 + 100, 100.0, None, 0.0, 30.0)
    assert stuck.wait(10)
    written = rec.disk.written
    assert written and rec.disk.held - rec.disk.unsaved == written
    for t in range(101, 6000):
        rec.tick(MONO0 + t, 100.0, None, 0.0, 30.0)
        assert rec.disk.held <= 10_000
    assert rec.disk.held > 9_900 and "no room" in rec.status()["error"]
    gate.set()
    rec.close(MONO0 + 6000, timeout=30)


def test_what_did_not_fit_is_not_claimed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The summary has to match the file, even without the event that ended the heating"""
    monkeypatch.setattr(records, "BUFFER_MAX", 15_000)
    monkeypatch.setattr(records, "BUFFER_EVENTS", 5_000)
    rec = recorder(tmp_path)
    card = Card(rec)
    drive(rec, 100)
    card.write_error = errno.ENOSPC
    for _ in range(200):
        rec.event(MONO0 + 100, firing.event("paused", 100))
    # Other events leave some room for the ones that end the heating
    assert 500 <= records.BUFFER_MAX - rec.disk.held < 700
    with monkeypatch.context() as patch:
        patch.setattr(records, "BUFFER_MAX", rec.disk.held)
        rec.event(MONO0 + 100, firing.event("aborted", 100, reason="web"))
    assert rec.active and rec.active.log.outcome is None
    rec.event(MONO0 + 101, firing.event("faulted", 101, code="internal", text="x"))
    card.write_error = 0
    rec.disk.kick()
    assert "no room" in rec.status()["error"]
    firing.begin(rec, MONO0 + 200)
    record = checked(tmp_path)  # which compares the summary with the lines
    assert not lines_of(record, "aborted") and lines_of(record, "faulted")
    assert index(tmp_path)[1]["outcome"] == "fault"


def test_a_refused_event_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Even if the last of the room goes just as the event is handed over"""
    rec = recorder(tmp_path)
    drive(rec, 100)
    assert rec.active
    append, before = rec.disk.append, copy.deepcopy(vars(rec.active.log))
    with monkeypatch.context() as patch:

        def tight(op: Any) -> bool:
            patch.setattr(records, "BUFFER_MAX", rec.disk.held + len(op.data) - 1)
            return append(op)

        patch.setattr(rec.disk, "append", tight)
        rec.event(MONO0 + 99, firing.event("aborted", 99, reason="web"))
    assert vars(rec.active.log) == before
    assert "no room" in rec.status()["error"]


def test_bytes_never_count_twice(tmp_path: Path) -> None:
    class Data(bytearray):
        def __iadd__(self, more: Any) -> "Data":  # type: ignore[misc]
            locked.append(rec.disk.lock.locked())
            self.extend(more)
            return self

    locked: list[bool] = []
    rec = recorder(tmp_path)
    drive(rec, 5)
    rec.disk.data = Data()
    drive(rec, 50, since=5)
    assert locked and all(locked) and rec.disk.held == rec.disk.queued + len(rec.disk.data)


def test_a_firing_that_cannot_be_recorded_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even after the card works again: there is no file to add to"""
    monkeypatch.setattr(records, "BUFFER_MAX", 8_000)
    monkeypatch.setattr(records, "BUFFER_EVENTS", 500)
    rec = recorder(tmp_path)
    card = Card(rec)
    drive(rec, 100)
    card.write_error = errno.ENOSPC
    drive(rec, 2900, since=100)
    assert firing.begin(rec, MONO0 + 2900) is None
    card.write_error = 0
    rec.disk.kick()  # the thread does this every 30 s
    assert (rec.status()["id"], "no room" in rec.status()["error"]) == (None, True)
    assert firing.begin(rec, MONO0 + 2902) == 3 and rec.status()["error"] is None
    assert checked(tmp_path).log.outcome == "interrupted" and checked(tmp_path, 3).log.head


def test_a_full_card_does_not_hold_up_the_owner(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    drive(rec, 100)
    Card(rec).write_error = errno.ENOSPC
    drive(rec, 200, since=100)
    assert rec.save_notes(1, {**NOTES, "rev": 0}).result(0) == 1


def test_a_stalled_card_never_delays_a_tick(
    tmp_path: Path, whole: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = recorder(tmp_path, threaded=True)
    stuck, gate = threading.Event(), threading.Event()

    def fsync(fd: int) -> None:
        stuck.set()
        assert gate.wait(30)
        os.fsync(fd)

    rec.disk.fsync = fsync
    firing.begin(rec)
    assert stuck.wait(10)
    # The disk thread now hangs until the whole firing is over. A call that waited would too.
    worst = 0.0
    for t in range(6000):
        started = time.perf_counter()
        for e in firing.events_at(t):
            rec.event(MONO0 + t, e)
        heating = t < HEAT_S
        duty = 0.5 + 0.5 * math.sin(t / 50) if heating else 0.0
        temp = firing.temp_at(t)
        rec.tick(MONO0 + t, temp, temp if heating else None, duty, 30.0)
        worst = max(worst, time.perf_counter() - started)
    assert not gate.is_set() and rec.status()["unsaved"] > 10_000
    assert rec.status()["error"] is None
    monkeypatch.setattr(records, "STALLED_S", 0.0)
    assert rec.status()["error"] == "The card is not responding"
    assert worst < 0.5
    gate.set()
    rec.close(MONO0 + 6000, timeout=30)
    assert raw(tmp_path) == whole and rec.status()["unsaved"] == 0


def test_a_stuck_thread_writes_nothing_after_close(tmp_path: Path) -> None:
    """Klipper restarts inside one process, so the next recorder may already be at work"""
    rec = recorder(tmp_path, threaded=True)
    stuck, gate = threading.Event(), threading.Event()

    def fsync(fd: int) -> None:
        stuck.set()
        assert gate.wait(30)

    rec.disk.fsync = fsync
    drive(rec, 100)
    assert stuck.wait(10)
    rec.close(MONO0 + 100, timeout=0.05)
    (tmp_path / "index.json").unlink(missing_ok=True)
    before = raw(tmp_path)
    gate.set()
    assert rec.disk.thread
    rec.disk.thread.join(10)
    assert raw(tmp_path) == before and not (tmp_path / "index.json").exists()


class Stall:
    """Holds up one disk call until `gate` opens, and then does it"""

    def __init__(self, call: Callable[..., Any]) -> None:
        self.call = call
        self.stuck, self.gate = threading.Event(), threading.Event()

    def __call__(self, *args: Any) -> Any:
        self.stuck.set()
        assert self.gate.wait(30)
        return self.call(*args)


def stalled_write(folder: Path) -> tuple[records.Recorder, Stall]:
    """A recorder that was closed in the middle of writing a sample"""
    rec = recorder(folder, threaded=True)
    drive(rec, 95)
    while rec.status()["unsaved"]:
        time.sleep(0.001)
    rec.disk.pwrite = stall = Stall(os.pwrite)
    drive(rec, 101, since=95)
    assert stall.stuck.wait(10)
    rec.close(MONO0 + 101, timeout=0.01)
    return rec, stall


def test_a_stalled_write_can_not_spoil_the_next_recorder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, stall = stalled_write(tmp_path)
    monkeypatch.setattr(records, "OWNER_WAIT_S", 0.05)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    link = tmp_path.parent / f"{tmp_path.name}-link"
    link.symlink_to(tmp_path)
    for folder in (tmp_path, link):
        for threaded in (True, False):
            rec = recorder(folder, threaded=threaded)
            assert "stuck" in rec.status()["error"]
            rec.tick(MONO0 + 110, 200.0, None, 0.0, 30.0)
            assert firing.begin(rec, MONO0 + 111) is None
            assert refusal(rec.delete(1))[0] == "refused"
            assert refusal(rec.save_notes(1, {**NOTES, "rev": 0}))[0] == "refused"
            rec.close(MONO0 + 112)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    stall.gate.set()
    assert old.disk.thread
    old.disk.thread.join(10)
    rec = recorder(tmp_path)
    rec.tick(MONO0 + 120, 200.0, None, 0.0, 30.0)
    assert rec.status() == {"id": 1, "error": None, "unsaved": 0, "clock": "ntp"}
    record = checked(tmp_path)
    assert record.skipped == 0 and lines_of(record, "restarted")
    assert [r[0] for r in record.samples] == [*range(0, 101, 10), 120]


def test_the_next_recorder_waits_for_a_slow_write(tmp_path: Path) -> None:
    _, stall = stalled_write(tmp_path)
    timer = threading.Timer(0.1, stall.gate.set)
    timer.start()
    rec = recorder(tmp_path)
    assert stall.gate.is_set() and rec.status()["error"] is None
    rec.tick(MONO0 + 120, 200.0, None, 0.0, 30.0)
    record = checked(tmp_path)
    assert record.skipped == 0 and lines_of(record, "restarted")
    timer.join()


def test_a_replaced_recorder_writes_nothing(tmp_path: Path) -> None:
    """Even one that was never closed"""
    old = recorder(tmp_path)
    drive(old, 100)
    rec = recorder(tmp_path)
    before = raw(tmp_path)
    drive(old, 200, since=100)
    assert refusal(old.save_notes(1, {**NOTES, "rev": 0}))[0] == "refused"
    old.close(MONO0 + 200)
    assert raw(tmp_path) == before and not (tmp_path / "0001.notes.json").exists()
    assert rec.save_notes(1, {**NOTES, "rev": 0}).result(0) == 1


def test_what_came_just_before_close_is_written(tmp_path: Path) -> None:
    for i in range(1, 30):
        rec = recorder(tmp_path / str(i), threaded=True)
        drive(rec, 30)
        rec.event(MONO0 + 30, firing.event("aborted", 30, reason="restart"))
        rec.close(MONO0 + 30, timeout=30)
        assert lines_of(checked(tmp_path / str(i)), "aborted")


def test_samples_are_forced_once_a_minute_and_events_at_once(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    syncs = []
    now = 0

    def fsync(fd: int) -> None:
        syncs.append(now)

    rec.disk.fsync = fsync
    sizes = {}

    def on(t: int) -> None:
        nonlocal now
        sizes[t] = len(raw(tmp_path))
        now = t + 1
        if t == 1234:
            rec.event(MONO0 + now, firing.event("paused", now))

    drive(rec, 1600, on=on)
    assert all(b - a <= 60 for a, b in itertools.pairwise(syncs))
    assert {1235, 1500} <= set(syncs) and len(syncs) < 1600 / 60 + 8
    assert all(sizes[t] > sizes[t - 1] for t in range(10, 1600, 10))  # written every 10 s


def test_an_event_is_forced_before_the_next_sample_is_tried(tmp_path: Path) -> None:
    """All queued at once, so the card is full by the time the sample's turn comes"""
    rec = recorder(tmp_path, threaded=True)
    calls: list[str] = []
    first = Stall(os.pwrite)

    def pwrite(fd: int, data: bytes, at: int) -> int:
        kind = "sample" if data.startswith(b"[") else records.loads(data.split(b"\n")[0])["e"]
        calls.append(kind)
        if kind == "sample":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return int(first(fd, data, at))

    def fsync(fd: int) -> None:
        calls.append("sync")
        os.fsync(fd)

    rec.disk.pwrite, rec.disk.fsync = pwrite, fsync
    firing.begin(rec)
    assert first.stuck.wait(10)
    rec.event(MONO0, firing.event("started", 0, program="drying", name="Drying", rev=2))
    rec.tick(MONO0, 25.0, 25.0, 0.5, 30.0)
    first.gate.set()
    rec.close(MONO0, timeout=30)
    assert calls[:5] == ["begin", "sync", "started", "sync", "sample"]
    assert rec.disk.base == 0 and [e["e"] for e in checked(tmp_path).events][-1] == "started"


@pytest.mark.parametrize("phase", [0.0, 0.045, 0.5])
def test_ticks_a_little_off_do_not_put_off_the_forcing(tmp_path: Path, phase: float) -> None:
    rec = recorder(tmp_path)
    firing.begin(rec)
    synced: list[tuple[float, int]] = []

    def fsync(fd: int) -> None:
        synced.append((mono, checked(tmp_path).samples[-1][0]))

    rec.disk.fsync = fsync
    for t in range(1200):
        mono = MONO0 + phase + t + (0.01 if t // 60 % 2 else -0.01) * (t > 0)
        rec.tick(mono, 25.0, 25.0, 0.5, 30.0)
    assert [t for _, t in synced][1:] == list(range(60, 1200, 60))  # the first is at 0 or 10
    # On the clock it can only be off by as much as the ticks are
    assert all(b[0] - a[0] < 60.03 for a, b in itertools.pairwise(synced))


# ---- kill -9 and power cuts


def test_kill_9_at_random_moments(tmp_path: Path, whole: bytes) -> None:
    rnd = random.Random(4)
    lengths = set()
    for i in range(12):
        folder = tmp_path / str(i)
        child = subprocess.Popen(
            [sys.executable, "-m", "tests.records.crash_child", str(folder), "5000"],
            stdout=subprocess.PIPE,
            cwd=ROOT,
        )
        assert child.stdout
        assert child.stdout.readline() == b"go\n"
        time.sleep(rnd.uniform(0, 0.2))
        child.send_signal(signal.SIGKILL)
        durable = max(map(int, child.stdout.read().split()), default=0)
        child.wait()
        child.stdout.close()

        there = (folder / "0001.jsonl").exists()
        got = raw(folder) if there else b""
        assert whole.startswith(got) and len(got) >= durable
        lengths.add(len(got))
        rec = recorder(folder)
        interrupted = rec.interrupted()
        rec.tick(MONO0 + 9000, 30.0, None, 0.0, 30.0)
        if got.count(b"\n"):
            record = checked(folder)
            assert record.log.end and raw(folder).startswith(got[: got.rfind(b"\n") + 1])
            assert (interrupted is None) == (record.log.outcome == "finished")
        assert firing.begin(rec, MONO0 + 9001) == (2 if there else 1)
    assert len(lengths) > 3


@pytest.mark.parametrize("zeros", [0, 700, 5000])
def test_power_cut_at_any_byte(tmp_path: Path, zeros: int) -> None:
    """The file ends anywhere, perhaps with blocks that were never filled in, and the index is
    damaged"""
    first = tmp_path / "first"
    rec = recorder(first)
    drive(rec, 200)
    rec.event(MONO0 + 200, firing.event("aborted", 200, reason="web"))
    cool(rec, MONO0 + 200, start=65)
    data = raw(first)
    assert checked(first).log.end
    begun = data.index(b"\n") + 1
    cuts = [*range(0, begun, 200), *range(begun - 2, len(data) + 1, 11), len(data) - 1, len(data)]
    folder = tmp_path / "cut"
    (folder / "deleted").mkdir(parents=True)
    path = folder / "0001.jsonl"
    for cut in cuts:
        for old in folder.glob("*.json*"):
            old.unlink()
        path.write_bytes(data[:cut] + b"\0" * zeros)
        (folder / "index.json").write_bytes(b'{"v":1,"rec')
        (folder / "index.json.tmp").write_bytes(b"junk")
        rec = recorder(folder, boot="boot-2")
        rec.tick(50, 30.0, None, 0.0, 30.0)
        assert rec.status()["error"] is None, cut
        kept = data[: data[:cut].rfind(b"\n") + 1]
        assert raw(folder).startswith(kept)
        (entry,) = index(folder)
        assert s.mismatches(entry, s.INDEX_ENTRY) == []
        # Cut between a line and its newline, that line survives if no zeros follow
        begin_kept = cut >= begun or (cut == begun - 1 and not zeros)
        assert entry["outcome"] == "unreadable" if not begin_kept else entry["outcome"] != "open"
        if begin_kept:
            record = records.read(str(path))
            before, _ = records.parse(kept)
            assert records.parse(raw(folder))[0][: len(before)] == before
            assert record.skipped <= 1 and record.log.end
        assert firing.begin(rec, 60) == 2


def test_a_torn_line_does_not_spoil_the_next(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    drive(rec, 1000)
    whole_lines = raw(tmp_path)
    (tmp_path / "0001.jsonl").write_bytes(whole_lines + b"[1000,2")
    rec = recorder(tmp_path)
    rec.tick(MONO0 + 1100, 200.0, None, 0.0, 30.0)
    assert raw(tmp_path).startswith(whole_lines + b'[1000,2\n{"t":1100.0,"e":"restarted"')
    assert checked(tmp_path).skipped == 1


# ---- Restarts


def test_nothing_was_interrupted(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    assert rec.interrupted() is None
    drive(rec, 3100)  # heating is over
    assert recorder(tmp_path).interrupted() is None


def test_restart_while_hot_continues_the_record(tmp_path: Path) -> None:
    drive(recorder(tmp_path), 1995)  # no close: the process just went
    rec = recorder(tmp_path)
    expected = {
        "record_id": 1,
        "program": "drying",
        "name": "Drying",
        "cone": None,
        "segment": 1,
        "elapsed_s": 1990,
        "last_temp_c": checked(tmp_path).samples[-1][1],
        "ended_by": "power_or_crash",
    }
    assert rec.interrupted() == expected
    check = s.STATUS["interrupted"]
    assert check(rec.interrupted())
    assert rec.status()["id"] is None
    rec.tick(MONO0 + 2050, None, None, 0.0, 30.0)  # nothing is decided without a reading
    assert not lines_of(checked(tmp_path), "restarted")
    closed = cool(rec, MONO0 + 2060)
    record = checked(tmp_path)
    (restarted,) = lines_of(record, "restarted")
    assert restarted["t"] == 2060 and restarted["ended_by"] == "power_or_crash"
    assert record.gaps == [[1990, 2060]] and record.log.sessions[1].gap_known
    end = lines_of(record, "end")[0]
    assert (end["why"], end["summary"]["outcome"]) == ("cool", "interrupted")
    assert end["summary"]["heating_s"] == 1990
    assert rec.interrupted() == expected  # still not seen by the owner
    assert firing.begin(rec, closed + 10, continues=1) == 2
    assert rec.interrupted() is None
    assert [e["continues"] for e in index(tmp_path)] == [1, None]


@pytest.mark.parametrize("reason", ["restart", "klipper_shutdown"])
def test_an_orderly_restart(tmp_path: Path, reason: str) -> None:
    rec = recorder(tmp_path)
    drive(rec, 1000)
    rec.event(MONO0 + 1000.4, firing.event("aborted", 1000, reason=reason))
    rec.close(MONO0 + 1000.4)
    rec = recorder(tmp_path)
    found = rec.interrupted()
    assert found and (found["ended_by"], found["elapsed_s"]) == (reason, 1000)
    rec.tick(MONO0 + 1010, 200.0, None, 0.0, 30.0)
    # A second restart ended nothing
    rec = recorder(tmp_path)
    assert rec.interrupted() == found
    rec.tick(MONO0 + 1020, 200.0, None, 0.0, 30.0)
    rec.event(MONO0 + 1021, firing.event("acknowledged", 1021))
    assert rec.interrupted() is None
    rec = recorder(tmp_path)
    assert rec.interrupted() is None
    cool(rec, MONO0 + 1030)
    record = checked(tmp_path)
    assert [e["ended_by"] for e in lines_of(record, "restarted")] == [reason, None, None]
    assert record.log.outcome == "interrupted" and record.log.summary()["heating_s"] == 1000


def test_restart_during_cooling(tmp_path: Path) -> None:
    drive(recorder(tmp_path), 3100)
    rec = recorder(tmp_path)
    assert rec.interrupted() is None
    cool(rec, MONO0 + 3200)
    record = checked(tmp_path)
    assert lines_of(record, "restarted")[0]["ended_by"] is None
    assert index(tmp_path)[0]["outcome"] == "finished"


@pytest.mark.parametrize(("until", "expected"), [(1000, "interrupted"), (3300, "finished")])
def test_restart_when_cold_closes_the_record(tmp_path: Path, until: int, expected: str) -> None:
    drive(recorder(tmp_path), until)
    rec = recorder(tmp_path, boot="boot-2")
    rec.tick(40, 59.9, None, 0.0, 30.0)
    end = lines_of(checked(tmp_path), "end")[0]
    assert (end["why"], end["summary"]["outcome"]) == ("restart", expected)
    assert end["t"] == end["summary"]["total_s"] == until - 10
    assert (rec.interrupted() is not None) == (expected == "interrupted")
    assert index(tmp_path)[0]["outcome"] == expected


def test_a_start_before_any_reading_supersedes(tmp_path: Path) -> None:
    drive(recorder(tmp_path), 1000)
    rec = recorder(tmp_path)
    assert firing.begin(rec, MONO0 + 2000) == 2 and rec.interrupted() is None
    assert lines_of(checked(tmp_path), "end")[0]["why"] == "superseded"


def test_only_the_newest_firing_can_continue(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    drive(rec, 1000)
    data = raw(tmp_path)
    firing.begin(rec, MONO0 + 1000)
    (tmp_path / "0001.jsonl").write_bytes(data)  # its end never reached the card
    rec = recorder(tmp_path)
    found = rec.interrupted()
    assert found and found["record_id"] == 2
    assert lines_of(checked(tmp_path, 1), "end")[0]["why"] == "superseded"
    assert [e["outcome"] for e in index(tmp_path)] == ["open", "interrupted"]


# ---- Clocks


def test_a_clock_jump_changes_only_the_date(tmp_path: Path, whole: bytes) -> None:
    now: list[Callable[[float], tuple[float, str]]] = [firing.unset]
    rec = recorder(tmp_path, lambda mono: now[0](mono))

    def on(t: int) -> None:
        if t == 1000:
            now[0] = firing.right

    drive(rec, 6000, on=on)
    record, undisturbed = checked(tmp_path), records.digest(*records.parse(whole))
    assert record.samples == undisturbed.samples and record.gaps == []
    assert (record.started, record.clock) == (UNIX0, "ntp")
    assert lines_of(record, "clock")[0]["src"] == "unset"
    assert len(lines_of(record, "clock")) == 2
    assert index(tmp_path)[0]["started"] == UNIX0


def test_a_phone_dates_this_firing_and_the_one_before(tmp_path: Path) -> None:
    rec = recorder(tmp_path, firing.unset)
    drive(rec, 6000)
    assert index(tmp_path)[0]["clock"] == "unset"
    before = raw(tmp_path)
    firing.begin(rec, MONO0 + 7000)
    drive_on = MONO0 + 7005
    for wrong in (1.69e9, 4.2e9, float("nan"), float("inf"), True, "now", None, 10**400):
        assert rec.set_clock(drive_on, wrong) is None  # type: ignore[arg-type]
    assert rec.status()["clock"] == "unset" and raw(tmp_path) == before
    assert rec.set_clock(drive_on, UNIX0 + 7005) == "browser"
    assert rec.status()["clock"] == "browser"

    one, two = checked(tmp_path, 1), checked(tmp_path, 2)
    assert (one.started, one.clock) == (UNIX0, "browser")
    assert (two.started, two.clock) == (UNIX0 + 7000, "browser")
    late = json.loads(raw(tmp_path)[len(before) :])
    assert late == {
        "t": 7005,
        "e": "clock",
        "unix": UNIX0 + 7005,
        "src": "browser",
        "started": UNIX0,
    }
    dates = [(e["started"], e["clock"]) for e in index(tmp_path)]
    assert dates == [(UNIX0 + 7000, "browser"), (UNIX0, "browser")]
    rec.set_clock(drive_on + 1, UNIX0 + 7006)
    assert raw(tmp_path).endswith(json.dumps(late, separators=(",", ":")).encode() + b"\n")
    recorder(tmp_path)  # and the list says the same when it is built again
    assert [(e["started"], e["clock"]) for e in index(tmp_path)] == dates


@pytest.mark.parametrize(("boot", "clock"), [("boot-1", "browser"), ("boot-2", "unset")])
def test_a_closed_record_is_dated_only_in_the_same_boot(
    tmp_path: Path, boot: str, clock: str
) -> None:
    drive(recorder(tmp_path, firing.unset), 6000)
    rec = recorder(tmp_path, firing.unset, boot=boot)  # Klipper restarted in between
    rec.set_clock(MONO0 + 9000, UNIX0 + 9000)
    record = checked(tmp_path)
    assert record.clock == clock
    assert (record.started == UNIX0) == (clock == "browser")


def test_the_network_beats_a_phone(tmp_path: Path) -> None:
    now: list[Callable[[float], tuple[float, str]]] = [firing.unset]
    rec = recorder(tmp_path, lambda mono: now[0](mono))
    drive(rec, 100)
    assert rec.set_clock(MONO0 + 100, UNIX0 + 107) == "browser"
    now[0] = firing.right
    assert rec.set_clock(MONO0 + 101, UNIX0 + 108) == "ntp"
    drive(rec, 200, since=102)
    record = checked(tmp_path)
    assert [e["src"] for e in lines_of(record, "clock")] == ["unset", "browser", "ntp"]
    assert record.started == UNIX0


def test_power_cut_with_a_known_clock(tmp_path: Path) -> None:
    drive(recorder(tmp_path), 1000)
    off = 3600  # from the last sample until the Pi's clock reads 0

    def after(mono: float) -> tuple[float, str]:
        true = UNIX0 + 990 + off + mono
        return (true, "ntp") if mono > 60 else (true - off, "unset")

    rec = recorder(tmp_path, after, boot="boot-2")
    cool(rec, 45.0)
    record = checked(tmp_path)
    assert record.log.sessions[1].gap_known
    # The first new sample is at a multiple of 10 on the raw clock, up to 10 s after the restart
    ((begin, end),) = record.gaps
    assert begin == 990 and 45 + off <= end - begin <= 55 + off
    assert (record.started, record.clock) == (UNIX0, "ntp")


@pytest.mark.parametrize("before", [firing.right, firing.unset])
def test_power_cut_with_an_unknown_clock(
    tmp_path: Path, before: Callable[[float], tuple[float, str]]
) -> None:
    """The gap is at least as long as the Pi has been on, and a wrong clock can't stretch it"""
    drive(recorder(tmp_path, before), 1000)
    rec = recorder(tmp_path, lambda mono: (UNIX0 + 9e6 + mono, "unset"), boot="boot-2")
    cool(rec, 45.0)
    record = checked(tmp_path)
    assert not record.log.sessions[1].gap_known
    assert record.gaps == [[990, 1040]]
    assert record.started == round(before(MONO0)[0])


def test_the_clock_that_only_becomes_known_after_the_cut(tmp_path: Path) -> None:
    drive(recorder(tmp_path, firing.unset), 1000)
    rec = recorder(tmp_path, lambda mono: (UNIX0 + 5000 + mono, "ntp"), boot="boot-2")
    cool(rec, 45.0)
    record = checked(tmp_path)
    assert record.gaps == [[990, 1040]] and not record.log.sessions[1].gap_known
    assert record.clock == "ntp"


# ---- Notes and deleting


def test_notes(tmp_path: Path) -> None:
    rec = recorder(tmp_path, threaded=True)
    drive(rec, 100)
    assert rec.save_notes(1, {**NOTES, "rev": 0}).result(10) == 1
    mugs = {**NOTES, "rev": 1, "title": "Mugs", "started": 1.75e9}
    assert rec.save_notes(1, mugs).result(10) == 2
    assert refusal(rec.save_notes(1, {**NOTES, "rev": 1})) == (
        "conflict",
        "Changed somewhere else since you opened it",
    )
    assert refusal(rec.save_notes(42, {**NOTES, "rev": 0})) == ("not_found", "No firing 42")
    rec.close(MONO0 + 100, timeout=30)
    saved = json.loads((tmp_path / "0001.notes.json").read_bytes())
    assert s.mismatches(saved, s.NOTES) == []
    assert (saved["rev"], saved["title"]) == (2, "Mugs")
    for _ in range(2):
        (entry,) = index(tmp_path)
        assert s.mismatches(entry, s.INDEX_ENTRY) == []
        assert (entry["title"], entry["started"], entry["clock"]) == ("Mugs", 1.75e9, "owner")
        assert entry["cones"] == NOTES["cones"]
        recorder(tmp_path)


CONE = {"shelf": "Top", "cone": "06", "bend": "3"}


@pytest.mark.parametrize(
    "change",
    [
        {"rev": -1},
        {"rev": True},
        {"rev": 0.0},
        {"title": "x" * 81},
        {"title": None},
        {"load": "x" * 4001},
        {"notes": 5},
        {"started": "today"},
        {"started": True},
        {"started": float("nan")},
        {"exclude": 1},
        {"extra": 1},
        {"cones": None},
        {"cones": [CONE] * 25},
        {"cones": [{**CONE, "shelf": "x" * 25}]},
        {"cones": [{**CONE, "cone": "11"}]},
        {"cones": [{**CONE, "cone": 6}]},
        {"cones": [{**CONE, "cone": []}]},
        {"cones": [{**CONE, "bend": "7"}]},
        {"cones": [{**CONE, "extra": 1}]},
        {"cones": [{"shelf": "Top", "cone": "06"}]},
    ],
)
def test_notes_that_break_the_rules(tmp_path: Path, change: dict[str, Any]) -> None:
    rec = recorder(tmp_path)
    firing.begin(rec)
    assert refusal(rec.save_notes(1, {**NOTES, "rev": 0, **change}))[0] == "bad_request"
    assert not (tmp_path / "0001.notes.json").exists()


def test_notes_limits_and_missing_fields(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    firing.begin(rec)
    for name in (*NOTES, "rev"):
        short = {k: v for k, v in {**NOTES, "rev": 0}.items() if k != name}
        assert refusal(rec.save_notes(1, short)) == ("bad_request", f"{name} is missing")
    cones = [{"shelf": "x" * 24, "cone": c, "bend": b} for c in s.CONES[:3] for b in s.BENDS]
    fullest = {"title": "x" * 80, "load": "é" * 4000, "notes": "x" * 4000, "cones": cones}
    assert len(cones) == 24
    assert rec.save_notes(1, {**NOTES, "rev": 0, **fullest}).result(0) == 1


def test_damaged_notes_can_be_replaced(tmp_path: Path) -> None:
    drive(recorder(tmp_path), 20)
    (tmp_path / "0001.notes.json").write_bytes(b'{"rev":3,"ti')
    rec = recorder(tmp_path)
    assert index(tmp_path)[0]["title"] == ""
    assert rec.save_notes(1, {**NOTES, "rev": 0}).result(0) == 1


def test_delete_and_numbering(tmp_path: Path) -> None:
    rec = recorder(tmp_path, firing.unset)
    drive(rec, 100)
    assert refusal(rec.delete(1)) == ("refused", "This firing is still being recorded")
    firing.begin(rec, MONO0 + 100)
    firing.begin(rec, MONO0 + 200)
    rec.save_notes(1, {**NOTES, "rev": 0}).result(0)
    for rid in (1, 2):
        assert rec.delete(rid).result(0) is None
    assert refusal(rec.delete(2)) == ("not_found", "No firing 2")
    assert refusal(rec.delete("2"))[0] == "bad_request"  # type: ignore[arg-type]
    assert sorted(p.name for p in (tmp_path / "deleted").iterdir()) == [
        "0001.jsonl",
        "0001.notes.json",
        "0002.jsonl",
    ]
    # Both were waiting for a date. That must not bring them back, or stop anything else
    rec.set_clock(MONO0 + 300, UNIX0 + 300)
    assert [e["id"] for e in index(tmp_path)] == [3] and rec.status()["error"] is None
    assert not (tmp_path / "0001.jsonl").exists()
    # An open record can't go either while its fate is undecided
    rec = recorder(tmp_path)
    assert refusal(rec.delete(3))[0] == "refused"
    rec.tick(MONO0 + 400, 30.0, None, 0.0, 30.0)
    rec.delete(3).result(0)
    assert index(tmp_path) == []
    assert firing.begin(recorder(tmp_path)) == 4


def test_a_deleted_firing_stays_deleted_once_a_full_card_recovers(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    card = Card(rec)
    drive(rec, 100)
    card.write_error = errno.ENOSPC
    firing.begin(rec, MONO0 + 100)  # so the end of the first is still waiting
    assert rec.delete(1).result(0) is None  # moving a file needs no space
    card.write_error = 0
    rec.disk.kick()
    assert [e["id"] for e in index(tmp_path)] == [2] and rec.status()["error"] is None
    assert not (tmp_path / "0001.jsonl").exists()
    assert checked(tmp_path / "deleted").log.outcome == "interrupted"


def test_numbers_past_9999(tmp_path: Path) -> None:
    (tmp_path / "9999.jsonl").write_bytes(b"")
    rec = recorder(tmp_path)
    assert firing.begin(rec) == 10_000
    assert checked(tmp_path, 10_000).log.head
    assert [e["outcome"] for e in index(tmp_path)] == ["open", "unreadable"]
    assert firing.begin(recorder(tmp_path), MONO0 + 10) == 10_001


def test_a_number_not_in_use_yet_can_not_be_deleted(tmp_path: Path) -> None:
    """While the card is stuck the job waits, and by then the number may be the next firing's"""
    rec = recorder(tmp_path, threaded=True)
    rec.disk.pwrite = stall = Stall(os.pwrite)
    firing.begin(rec)
    assert stall.stuck.wait(10)
    futures: list[Future[Any]] = [rec.delete(2), rec.save_notes(2, {**NOTES, "rev": 0})]
    assert firing.begin(rec, MONO0 + 10) == 2
    late = rec.delete(2)
    stall.gate.set()
    assert [refusal(f) for f in futures] == [("not_found", "No firing 2")] * 2
    assert refusal(late) == ("refused", "This firing is still being recorded")
    for rid in (0, -1, 3, 10**400):
        assert refusal(rec.delete(rid))[0] == "not_found"
    rec.close(MONO0 + 20, timeout=30)
    assert checked(tmp_path, 2).log.end is None and not (tmp_path / "deleted").exists()
    assert not (tmp_path / "0002.notes.json").exists()


def test_deleting_checks_again_when_it_is_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = recorder(tmp_path)
    firing.begin(rec)
    checks: list[int] = []
    real = rec._must_be_closed

    def closed(rid: int) -> None:
        checks.append(rid)
        if len(checks) > 1:
            real(rid)

    monkeypatch.setattr(rec, "_must_be_closed", closed)
    assert refusal(rec.delete(1)) == ("refused", "This firing is still being recorded")
    assert checks == [1, 1] and (tmp_path / "0001.jsonl").exists()


# ---- Commands around a shutdown


def stuck_with_jobs(rec: records.Recorder) -> tuple[Stall, Future[int], Future[None]]:
    """The card is stuck on a sample. Behind that wait notes for firing 1, and its deletion."""
    drive(rec, 95)
    firing.begin(rec, MONO0 + 96)
    while len(index_or_none(Path(rec.folder))) < 2:
        time.sleep(0.001)
    rec.disk.pwrite = stall = Stall(os.pwrite)
    rec.tick(MONO0 + 96, 100.0, None, 0.0, 30.0)
    assert stall.stuck.wait(10)
    return stall, rec.save_notes(1, {**NOTES, "rev": 0}), rec.delete(1)


def index_or_none(folder: Path) -> list[dict[str, Any]]:
    return index(folder) if (folder / "index.json").exists() else []


def test_a_cancelled_command_is_not_carried_out(tmp_path: Path) -> None:
    rec = recorder(tmp_path, threaded=True)
    stall, notes, deletion = stuck_with_jobs(rec)
    assert deletion.cancel()
    stall.gate.set()
    assert notes.result(10) == 1
    rec.close(MONO0 + 100, timeout=30)
    with pytest.raises(CancelledError):
        deletion.result(0)
    assert (tmp_path / "0001.jsonl").exists() and rec.status()["error"] is None


def test_closing_answers_every_command(tmp_path: Path) -> None:
    rec = recorder(tmp_path, threaded=True)
    stall, notes, deletion = stuck_with_jobs(rec)
    assert deletion.cancel()
    rec.close(MONO0 + 100, timeout=0.01)
    assert notes.done() and refusal(notes) == ("refused", "Recording was closed")
    late = rec.save_notes(1, {**NOTES, "rev": 0})
    assert late.done() and refusal(late) == ("refused", "Recording was closed")
    stall.gate.set()
    new = recorder(tmp_path)  # once the old thread is gone
    assert new.status()["error"] is None
    assert not (tmp_path / "0001.notes.json").exists() and not (tmp_path / "deleted").exists()


def test_a_command_in_progress_ends_before_the_next_recorder_begins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = recorder(tmp_path, threaded=True)
    drive(rec, 95)
    firing.begin(rec, MONO0 + 96)
    while len(index_or_none(tmp_path)) < 2:
        time.sleep(0.001)
    with monkeypatch.context() as patch:
        stall = Stall(records.write_json)
        patch.setattr(records, "write_json", stall)
        notes, deletion = rec.save_notes(1, {**NOTES, "rev": 0}), rec.delete(1)
        assert stall.stuck.wait(10)
        rec.close(MONO0 + 100, timeout=0.01)
        assert not notes.done() and refusal(deletion)[0] == "refused"
        patch.setattr(records, "OWNER_WAIT_S", 0.05)
        assert "stuck" in recorder(tmp_path).status()["error"]
        stall.gate.set()
        assert notes.result(10) == 1
    new = recorder(tmp_path)
    assert index(tmp_path)[1]["title"] == NOTES["title"]
    assert refusal(new.save_notes(1, {**NOTES, "rev": 0}))[0] == "conflict"
