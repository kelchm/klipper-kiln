"""What can go wrong with the thermocouple"""

from typing import Any

import pytest

from .conftest import Rig

COLD = {
    "format": 1,
    "id": "cold",
    "name": "From a cold garage",
    "segments": [{"rate_c_per_h": 60, "target_c": 40}],
}


def test_short_break_is_tolerated(rig: Rig) -> None:
    def go(k: Any) -> None:
        rig.world.tc = "open"
        k.wait(2)
        s = k.status()
        assert s["sensor"]["problem"] == "The thermocouple is disconnected"
        assert s["state"] == "ramp" and rig.world.contactor and rig.world.ssr
        k.wait(2)
        assert k.status()["state"] == "ramp"
        assert not k.status()["sensor"]["valid"]  # over 3 s old, so not live
        rig.world.tc = "ok"
        k.wait(2)
        s = k.status()
        assert s["state"] == "ramp" and s["sensor"]["valid"] and s["sensor"]["problem"] is None
        assert s["sensor"]["bad_readings"] >= 10

    rig.firing(go)


@pytest.mark.parametrize("fault", ["open", "zero"])
def test_lost_reading_is_a_fault_and_klipper_stays_up(rig: Rig, fault: str) -> None:
    def go(k: Any) -> None:
        now = rig.world.now
        rig.world.tc = fault
        k.until_state("fault", 10, 0.1)
        assert k.status()["fault"]["code"] == "no_reading"
        k.wait(0.2)
        assert 1 < rig.world.times("open")[0] - now < 8
        assert not rig.world.ssr or not rig.world.contactor
        k.wait(600)  # far more than the firmware's 255 bad readings in a row
        assert k.state == "ready"
        assert k.status()["temp_c"] and not k.status()["sensor"]["valid"]
        k.ok("clear_fault")
        assert "start" not in k.status()["actions"]
        reply = k.web("kiln/manual", target_c=100)
        assert reply["error"]["text"] == "No thermocouple reading"
        rig.world.tc = "ok"
        k.wait(8)
        k.ok("manual", target_c=100)

    rig.firing(go)
    assert not [text for _, text in rig.world.log if "shutdown" in text]


def test_chip_reset_is_put_right(rig: Rig) -> None:
    def go(k: Any) -> None:
        board = rig.world.boards["host"]
        wanted = bytes(board.registers[:3])
        assert wanted[0] & 0x30  # break detection is on
        board.glitch()
        k.wait(6.5)
        s = k.status()
        assert bytes(board.registers[:3]) == wanted
        assert s["state"] in ("ramp", "fault") and s["sensor"]["rewrites"] == 1
        k.wait(5)
        assert k.status()["sensor"]["valid"]
        assert k.status()["temp_c"] == pytest.approx(rig.world.plant.thermocouple, abs=5)

    rig.firing(go)


def test_settings_that_never_stick_are_a_fault(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    def go(k: Any) -> None:
        board = rig.world.boards["host"]
        monkeypatch.setattr(board, "do_spi_send", lambda p: None)
        board.registers[2] = 0xFF  # readings still arrive and look right
        k.until_state("fault", 8, 0.1)
        assert k.status()["fault"]["code"] == "no_reading"
        k.wait(4)
        assert not k.status()["sensor"]["valid"]
        assert k.status()["sensor"]["problem"] == "The thermocouple board does not answer"

    rig.firing(go)


def test_below_freezing(rig: Rig) -> None:
    rig.world = rig.vsim.World(temp=-12.0)
    rig.world.plant.ambient = -12.0

    def go(k: Any) -> None:
        k.wait(5)
        s = k.status()
        assert s["temp_c"] == pytest.approx(-12, abs=0.5) and s["sensor"]["valid"]
        assert not rig.world.ssr
        k.web("kiln/program_save", program=COLD)
        k.ok("start", program="cold")
        k.until_state("complete", 7200)

    rig.run(go)


def test_frozen_reading(rig: Rig) -> None:
    def go(k: Any) -> None:
        rig.world.tc = "frozen"
        k.until_state("fault", 200)
        assert k.status()["fault"]["code"] == "frozen"
        k.wait(0.2)
        assert not rig.world.contactor

    rig.firing(go)


def test_a_board_that_stops_reporting(rig: Rig) -> None:
    """Klipper then stops refreshing the SSR, so the Expander shuts down before the 5 s are over"""

    def go(k: Any) -> None:
        if k.status()["interrupted"]:
            assert k.status()["interrupted"]["ended_by"] == "klipper_shutdown"
            assert not rig.world.contactor
            return
        k.wait(3)
        k.ok("manual", target_c=500)
        k.wait(5)
        now = rig.world.now
        rig.world.tc = "silent"
        k.until(lambda: not rig.world.contactor, 8, 0.1)
        assert rig.world.now - now < 6
        rig.world.tc = "ok"
        k.wait(60)
        raise AssertionError("Klipper did not restart itself")

    rig.run(go)


@pytest.mark.parametrize(
    ("fault", "problem"),
    [
        ("open", "The thermocouple is disconnected"),
        ("silent", "The thermocouple board does not answer"),
    ],
)
def test_no_thermocouple_at_power_on(rig: Rig, fault: str, problem: str) -> None:
    rig.world.tc = fault

    def go(k: Any) -> None:
        k.wait(300)
        s = k.status()
        assert k.state == "ready" and s["state"] == "idle"
        assert s["temp_c"] is None and s["sensor"]["age_s"] is None
        assert s["actions"] == [] and s["sensor"]["problem"] == problem
        assert k.web("kiln/start", program="bisque_06")["error"]["code"] == "refused"

    rig.run(go)
