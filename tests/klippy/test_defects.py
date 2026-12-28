"""Ways in which the macros and the first prototypes could leave heat on or a firing lost. Each was
shown to happen there, and must not happen here."""

import time
from typing import Any

from .conftest import Rig


def test_no_reheating_after_an_emergency_stop(rig: Rig) -> None:
    """The macro runner closed the contactor again 12 s later"""
    lives: list[int] = []

    def go(k: Any) -> None:
        lives.append(1)
        k.wait(3)
        if len(lives) == 1:
            k.ok("start", program="bisque_06")
            k.wait(10)
            k.gcode("M112")
            k.wait(60)
        k.wait(60)
        assert not rig.world.contactor and k.status()["state"] == "idle"

    rig.run(go)
    assert len(rig.world.times("contactor closed")) == 1


def test_a_card_that_cannot_be_written_never_restarts_a_firing(rig: Rig) -> None:
    """An old state file said "hold", and the kiln went on after a stop"""

    def before(k: Any) -> None:
        def full(*args: Any) -> int:
            raise OSError(28, "No space left on device")

        k.kiln.recorder.disk.pwrite = full
        rig.world.wait_for_card = False
        k.ok("abort")
        time.sleep(0.3)  # the disk has its own thread, in real time
        k.wait(5)
        assert k.status()["record"]["error"] == "No space left on device"
        assert not rig.world.contactor
        k.kill()

    rig.heat(300)
    rig.firing(before)
    rig.world.wait_for_card = True

    def after(k: Any) -> None:
        k.wait(60)
        assert not rig.world.contactor and k.status()["state"] == "cooling"

    rig.run(after)


def test_target_from_outside_does_not_stick(rig: Rig) -> None:
    """A target set by hand before a hold at 15 °C kept the kiln heating to 1200"""

    def go(k: Any) -> None:
        k.wait(3)
        try:
            k.gcode("SET_HEATER_TEMPERATURE HEATER=kiln TARGET=1200\nKILN_MANUAL TARGET_C=25")
        except k.printer.command_error:
            pass
        else:
            raise AssertionError("the target was accepted")
        k.ok("manual", target_c=25)
        k.wait(5)
        assert k.kiln.power.heater.target_temp <= 25

    rig.run(go)


def test_flickering_dead_reading_above_a_target_ends(rig: Rig) -> None:
    """Two values taking turns were not "frozen", so a cool towards 760 °C never ended"""
    rig.heat(1000)
    turns = iter(range(10**9))
    rig.world.thermocouple = lambda: 1000.0 + 0.0625 * (next(turns) % 2)  # type: ignore[method-assign]

    def go(k: Any) -> None:
        k.wait(3)
        program = {
            "format": 1,
            "id": "down",
            "name": "Down",
            "segments": [
                {"rate_c_per_h": None, "target_c": 1000},
                {"rate_c_per_h": 200, "target_c": 760},
            ],
        }
        k.ok("program_save", program=program)
        k.ok("start", program="down")
        k.until_state("fault", 4000)
        assert k.status()["fault"]["code"] == "not_cooling"

    rig.run(go)
    assert not rig.world.ssr


def test_reading_of_zero_never_heats(rig: Rig) -> None:
    """A loose data wire reads as 0 °C: full power, for ever"""
    rig.world.tc = "zero"

    def go(k: Any) -> None:
        k.wait(5)
        assert k.web("kiln/manual", target_c=500)["error"]["text"] == "No thermocouple reading"
        k.wait(100)
        assert not rig.world.contactor and k.status()["temp_c"] is None

    rig.run(go)


def test_a_dead_thermocouple_while_klipper_is_away(rig: Rig) -> None:
    """The next Klipper carried on by itself"""
    rig.firing(lambda k: k.kill())
    rig.world.tc = "open"
    rig.world.advance(rig.world.now + 10)
    rig.world.tc = "ok"

    def after(k: Any) -> None:
        k.wait(60)
        assert not rig.world.contactor and k.status()["state"] == "idle"

    rig.run(after)


def test_heating_with_no_response_is_our_fault_not_klippers(rig: Rig) -> None:
    """`verify_heater` could end a good firing, or miss a dead sensor for an hour"""

    def go(k: Any) -> None:
        rig.world.plant.dead = True
        k.until_state("fault", 3600)
        assert k.status()["fault"]["code"] in ("not_heating", "frozen")
        assert k.state == "ready"

    rig.firing(go)
