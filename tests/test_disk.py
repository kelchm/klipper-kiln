"""The fault file, on a card that is slow, stuck or full"""

import threading
from pathlib import Path

import pytest

from kiln.disk import Fault, FaultFile, FaultLatch, Worker

HOT: Fault = ("heatsink", "Too hot")


@pytest.fixture
def path(tmp_path: Path) -> Path:
    FaultFile(tmp_path / "fault").write(HOT)
    return tmp_path / "fault"


def test_a_late_clear_writes_what_is_wanted_by_then(path: Path) -> None:
    worker, gate = Worker(), threading.Event()
    latch = FaultLatch(path, worker)
    worker.submit(lambda: gate.wait(5))
    latch.set(None, 0.0)
    latch.set(HOT, 1.0)
    gate.set()
    worker.close(5)
    latch.close(5)
    assert FaultFile(path).read() == HOT and not latch.unsaved


def test_a_new_fault_during_a_clear(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker, begun, gate = Worker(), threading.Event(), threading.Event()
    latch = FaultLatch(path, worker)
    write = latch.file.write

    def slow(fault: Fault | None) -> None:
        if fault is None:
            begun.set()
            gate.wait(5)
        write(fault)

    monkeypatch.setattr(latch.file, "write", slow)
    latch.set(None, 0.0)
    assert begun.wait(5)
    latch.set(HOT, 1.0)
    gate.set()
    worker.close(5)
    latch.close(5)
    assert FaultFile(path).read() == HOT


def test_the_worker_is_stuck_at_something_else(path: Path) -> None:
    worker, gate = Worker(), threading.Event()
    latch = FaultLatch(path, worker)
    worker.submit(lambda: gate.wait(5))
    latch.set(None, 0.0)
    worker.close(0.01)
    latch.close(5)
    assert FaultFile(path).read() is None
    gate.set()
    worker.thread.join(5)


def test_a_fault_that_could_not_be_saved_goes_on_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(fault: Fault | None) -> None:
        raise OSError(28, "No space left on device")

    worker = Worker()
    latch = FaultLatch(tmp_path / "fault", worker)
    monkeypatch.setattr(latch.file, "write", full)
    latch.set(HOT, 0.0)
    worker.close(5)
    latch.close(5)
    assert latch.unsaved

    worker = Worker()
    again = FaultLatch(tmp_path / "fault", worker, latch)
    assert again.fault == HOT
    again.set(HOT, 0.0)
    worker.close(5)
    assert FaultFile(tmp_path / "fault").read() == HOT
