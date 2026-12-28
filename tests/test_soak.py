"""Keeps `mise run soak` working. The long runs are done by hand."""

import logging
import os
import signal
import sys
import time
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

from kiln.core.firing import COOLING, Kiln, Outputs
from sim.soak.__main__ import options
from sim.soak.shared import Watch, left_open, open_files, run_one
from sim.soak.workers import Worker


@pytest.fixture
def klippy() -> Any:
    try:
        return import_module("sim.soak.klippy")
    except ImportError as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(str(e))


def broken(phase: str, seed: int) -> str:
    """The invariant that didn't hold"""
    result = run_one(phase, seed)
    assert result.failure
    return result.failure[0]


@pytest.mark.parametrize(("phase", "seed"), [("core", 1), ("klippy", 1)])
def test_a_seed_passes_and_is_always_the_same(
    phase: str, seed: int, request: pytest.FixtureRequest
) -> None:
    if phase == "klippy":
        request.getfixturevalue("klippy")
    first, again = run_one(phase, seed), run_one(phase, seed)
    assert first.failure is None, first.failure
    assert first.records == first.firings > 0
    assert (first.digest, first.story) == (again.digest, again.story)


def test_a_bug_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Kiln, "outputs", lambda kiln: Outputs(0.0, kiln.state != "idle"))
    assert broken("core", 1) == "power only in ramp and hold"


def test_run_time_must_have_run_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Kiln, "_check", lambda kiln, *_: "run_time" if kiln.elapsed >= 1 else None)
    assert broken("core", 1) == "run_time only at the limit"


def test_a_short_ssr_pulse_is_caught(klippy: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    published = klippy.World.published

    def pulse(world: Any, controller: Any) -> None:
        published(world, controller)
        if controller.core.state == COOLING and world.contactor and world.ended == world.now:
            world.at(world.now + 0.45, lambda: setattr(world, "ssr", 1.0))
            world.at(world.now + 0.47, lambda: setattr(world, "ssr", 0.0))

    monkeypatch.setattr(klippy.World, "published", pulse)
    assert broken("klippy", 3) == "the SSR only comes on when a firing asks for it"


@pytest.mark.parametrize("times", [1, 2])
def test_a_crash_is_not_a_kill(klippy: Any, monkeypatch: pytest.MonkeyPatch, times: int) -> None:
    """Klipper shuts down after the first, and gives up after the second"""
    advance, crashes = klippy.World.advance, iter(range(times))

    def crash(world: Any, until: float) -> None:
        if world.now > 1100 and next(crashes, None) is not None:
            raise RuntimeError("planted")
        advance(world, until)

    monkeypatch.setattr(klippy.World, "advance", crash)
    result = run_one("klippy", 1)
    assert result.failure and "RuntimeError: planted" in result.failure[1]


DOWN = "Can not update MCU '{}' config as it is shutdown"


@pytest.mark.parametrize(
    ("after_kill", "message"),
    [
        (False, DOWN.format("expander")),
        (False, DOWN.format("mcu")),  # right, but nothing was killed yet
        (True, DOWN.format("expander")),
        (True, "different config as it is shutdown"),
    ],
)
def test_only_a_board_down_after_a_kill_is_expected(
    klippy: Any, monkeypatch: pytest.MonkeyPatch, after_kill: bool, message: str
) -> None:
    planted: list[str] = []
    connect = klippy.mcu.MCU._connect

    def fail(board: Any) -> None:
        if klippy.vsim.WORLD.reconnecting == after_kill and not planted:
            planted.append(message)
            raise klippy.mcu.error(message)
        connect(board)

    monkeypatch.setattr(klippy.mcu.MCU, "_connect", fail)
    result = run_one("klippy", 1)
    assert planted and result.failure
    assert result.failure[0] == "no exception in the log" and message in result.failure[1]


def test_a_board_down_once_klipper_is_ready_is_not_expected(
    klippy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    planted: list[float] = []
    published = klippy.World.published

    def fail(world: Any, controller: Any) -> None:
        published(world, controller)
        ready = world.printer.get_state_message()[1] == "ready"
        if world.dead and controller is not world.dead and ready and not planted:
            planted.append(world.now)
            try:
                raise klippy.mcu.error(DOWN.format("mcu"))
            except klippy.mcu.error:
                logging.exception("planted")

    monkeypatch.setattr(klippy.World, "published", fail)
    assert broken("klippy", 1) == "no exception in the log"
    assert planted


KNOWN = "over_setpoint: full speed to a low temperature, then a cooler segment"


def test_an_overshoot_into_a_cooler_segment_is_known(klippy: Any) -> None:
    result = run_one("klippy", 100)
    assert result.failure is None, result.failure
    assert KNOWN in [kind for kind, _ in result.trips]


@pytest.mark.parametrize("leak", [0.02, 1.0])
def test_a_welded_ssr_is_not_a_known_overshoot(
    klippy: Any, monkeypatch: pytest.MonkeyPatch, leak: float
) -> None:
    """The soak isn't told of it. The small leak hardly changes how far the kiln overshoots."""
    look = Watch.look

    def weld(watch: Watch, now: float, core: Kiln) -> None:
        if core.i == 1:  # the cooler segment
            watch.plant.leak = leak
        look(watch, now, core)

    monkeypatch.setattr(Watch, "look", weld)
    result = run_one("klippy", 100)
    assert result.failure and result.failure[0] == "no fault without a cause"
    assert result.failure[1].startswith("over_setpoint")
    assert not result.trips


def test_a_failed_import_belongs_to_its_seed() -> None:
    result = run_one("nonsense", 7)
    assert result.failure and "No module named 'sim.soak.nonsense'" in result.failure[1]


def test_a_pipe_left_open_is_found() -> None:
    before = open_files()
    ends = os.pipe()
    try:
        assert len(left_open(before)) == 2
        os.close(ends[0])
        assert left_open(before) == [f"{ends[1]}: {open_files()[ends[1]]}"]
    finally:
        os.close(ends[1])
    assert left_open(before) == []


def test_a_suspended_worker_is_ended(tmp_path: Path) -> None:
    worker = Worker(str(tmp_path))
    try:
        worker.give("core", 1, 60.0)
        assert worker.take().failure is None
        process = worker.process
        assert process and process.pid
        os.kill(process.pid, signal.SIGSTOP)
        began = time.monotonic()
        worker.give("core", 1, 1.0)
        failure = worker.take().failure
        assert failure and failure[0] == "a scenario never hangs"
        assert time.monotonic() - began < 10
        assert process.exitcode == -signal.SIGKILL  # reaped
        worker.give("core", 1, 60.0)  # with a new process
        assert worker.take().failure is None
    finally:
        worker.stop()


@pytest.mark.parametrize("given", ["--minutes=0", "--duration=0", "--duration=-1", "--minutes=nan"])
def test_no_run_without_an_end(
    given: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["soak", given])
    with pytest.raises(SystemExit) as e:
        options()
    assert e.value.code == 2 and "must be more than 0" in capsys.readouterr().err
