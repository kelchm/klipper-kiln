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


def test_no_start_on_a_board_that_does_not_answer(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def go(k: Any) -> None:
        k.wait(3)
        board = rig.world.boards["host"]
        monkeypatch.setattr(board, "do_spi_send", lambda p: None)
        board.registers[2] = 0xFF
        k.until(lambda: k.kiln.sensor.mismatches >= 2, 8, 0.01)
        assert k.status()["sensor"]["age_s"] < 3  # the last reading isn't old yet
        for command in ({"program": "bisque_06"}, {"target_c": 100}):
            reply = k.web("kiln/start" if "program" in command else "kiln/manual", **command)
            assert reply["error"]["text"] == "No thermocouple reading"
        k.wait(2)
        assert "start" not in k.status()["actions"]

    rig.run(go)
    assert not rig.world.times("contactor closed")


def test_a_second_sensor_does_not_take_its_place(rig: Rig) -> None:
    rig.extra = """
[temperature_sensor spare]
sensor_type: KILN_MAX31856
sensor_pin: host:gpio7
spi_bus: spidev0.0
min_temp: 0
max_temp: 100
"""

    def go(k: Any) -> None:
        assert k.status("temperature_sensor spare")["temperature"] == 25
        assert k.status()["temp_c"] == pytest.approx(rig.world.plant.thermocouple, abs=2)
        assert k.kiln.sensor is k.kiln.power.heater.sensor
        now = rig.world.now
        rig.world.tc = "open"
        k.until_state("fault", 10, 0.1)
        assert k.status()["fault"]["code"] == "no_reading"
        k.wait(0.2)
        assert rig.world.times("open")[0] - now < 7
        assert k.status("temperature_sensor spare")["temperature"] == 25

    rig.heat(100)
    rig.firing(go)


def cooling(rig: Rig, k: Any) -> None:
    """In a segment that goes down, with the kiln above the setpoint and so no heat"""
    segments = [{"rate_c_per_h": None, "target_c": t} for t in (900, 500)]
    k.wait(3)
    k.ok("program_save", program={"format": 1, "id": "down", "name": "Down", "segments": segments})
    k.ok("start", program="down", segment=2)
    k.wait(10)
    assert k.status()["cooling_ramp"] and rig.world.contactor and not rig.world.ssr


def test_a_jump_down_never_turns_the_heat_on(rig: Rig) -> None:
    rig.heat(900)

    def go(k: Any) -> None:
        cooling(rig, k)
        now = rig.world.now
        rig.world.tc_offset = -150.0
        while k.status()["state"] == "ramp":
            assert not rig.world.ssr and not k.status()["duty"] and k.state == "ready"
            assert rig.world.now - now < 7
            k.wait(0.02)
        assert k.status()["fault"]["code"] == "jumped" and rig.world.now - now > 4.6
        k.wait(1)
        assert not rig.world.contactor and not rig.world.ssr
        k.wait(6)  # with no heat on, it is believed in the end
        k.ok("clear_fault")
        assert k.status()["temp_c"] == pytest.approx(rig.world.plant.thermocouple - 150, abs=5)
        k.ok("manual", target_c=1000)
        k.wait(5)
        assert rig.world.ssr

    rig.run(go)


def test_a_second_jump_repeats_what_the_core_believes(rig: Rig) -> None:
    """Not the lower reading that the heater got before the core believed the way back up"""
    rig.heat(900)

    def go(k: Any) -> None:
        k.wait(3)
        sensor = k.kiln.sensor
        segments = [{"rate_c_per_h": None, "target_c": t} for t in (900, 500)]
        program = {"format": 1, "id": "down", "name": "Down", "segments": segments}
        k.ok("program_save", program=program)
        rig.world.tc_offset = -150.0
        k.until(lambda: sensor.believed[1] < 800 and sensor.fed[1] < 800, 10, 0.01)
        rig.world.tc_offset = 0.0
        k.until(lambda: sensor.believed[1] > 850, 10, 0.001)
        assert sensor.fed[1] < 800  # the heater has not had the new one yet
        now = rig.world.now
        rig.world.tc_offset = -150.0
        k.ok("start", program="down", segment=2)
        while k.status()["state"] == "ramp":
            assert not rig.world.ssr and not k.status()["duty"] and k.state == "ready"
            assert rig.world.now - now < 7
            k.wait(0.02)
        assert k.status()["fault"]["code"] == "jumped"
        k.wait(1)
        assert not rig.world.contactor and not rig.world.ssr

    rig.run(go)


def test_a_short_jump_is_ignored(rig: Rig) -> None:
    rig.heat(900)

    def go(k: Any) -> None:
        cooling(rig, k)
        rig.world.tc_offset = -150.0
        for _ in range(300):
            assert not rig.world.ssr
            k.wait(0.01)
        rig.world.tc_offset = 0.0
        k.wait(10)
        assert k.status()["state"] == "ramp" and k.status()["sensor"]["valid"]

    rig.run(go)


@pytest.mark.parametrize("gap", [4.8, 5.7])
def test_the_five_seconds_run_from_when_a_reading_was_taken(rig: Rig, gap: float) -> None:
    """Not from the tick after it, which can be most of a second later"""

    def go(k: Any) -> None:
        sensor = k.kiln.sensor

        def next_good() -> float:
            last = sensor.good
            k.until(lambda: sensor.good is not last, 6, 0.005)
            return float(sensor.good[0])

        last = next_good()
        while not 0.75 < k.kiln.next_tick - rig.world.now < 0.95:
            last = next_good()
        rig.world.tc = "open"
        k.wait(gap - 0.15)
        assert k.status()["state"] == "ramp"  # no tick has seen 5 s yet
        rig.world.tc = "ok"
        assert next_good() - last == pytest.approx(gap, abs=0.01)
        k.wait(1)
        if gap < 5:
            assert k.status()["state"] == "ramp"
        else:
            assert k.status()["fault"]["code"] == "no_reading" and not rig.world.contactor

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


def test_a_manual_hold_from_below_freezing(rig: Rig) -> None:
    rig.world = rig.vsim.World(temp=-10.0)
    rig.world.plant.ambient = -10.0

    def go(k: Any) -> None:
        s = k.status()
        assert s["temp_c"] == pytest.approx(-10, abs=2) and s["sensor"]["valid"]
        assert s["state"] == "ramp" and s["sensor"]["bad_readings"] == 0

    rig.firing(go, 100)


def test_no_start_below_the_lower_limit(rig: Rig) -> None:
    rig.world = rig.vsim.World(temp=-60.0)
    rig.world.plant.ambient = -60.0

    def go(k: Any) -> None:
        k.wait(10)
        s = k.status()
        assert s["temp_c"] is None and not s["sensor"]["valid"] and s["actions"] == []
        assert s["sensor"]["problem"] == "The thermocouple reading is out of range"
        reply = k.web("kiln/manual", target_c=100)
        assert reply["error"]["text"] == "No thermocouple reading"
        k.wait(600)  # far more than the firmware's 255 bad readings in a row
        assert k.state == "ready"

    rig.run(go)
    assert not rig.world.times("contactor closed")


def test_falling_below_the_lower_limit_is_a_fault(rig: Rig) -> None:
    """Too slowly for a jump, so the core sees nothing wrong with any one reading"""
    rig.world = rig.vsim.World(temp=-12.0)
    rig.world.plant.ambient = -12.0

    def go(k: Any) -> None:
        while rig.world.tc_last >= -50:
            rig.world.tc_offset -= 1.0
            k.wait(0.1)
        now = rig.world.now
        assert k.status()["state"] == "ramp" and rig.world.contactor
        while k.status()["state"] == "ramp":
            assert rig.world.now - now < 7
            rig.world.tc_offset -= 1.0
            k.wait(0.1)
        assert k.status()["fault"]["code"] == "no_reading"
        assert k.status()["sensor"]["problem"] == "The thermocouple reading is out of range"
        assert k.kiln.sensor.good[1] >= -50
        k.wait(1)
        assert not rig.world.contactor and not rig.world.ssr and k.state == "ready"

    rig.firing(go)


def test_too_hot_is_not_a_missing_reading(rig: Rig) -> None:
    """Above `max_temp` too, it has to reach the core, which doesn't wait 5 s"""
    rig.heat(1200)

    def go(k: Any) -> None:
        now = rig.world.now
        while k.status()["state"] != "fault":
            assert rig.world.now - now < 6
            rig.world.tc_offset += 4.0
            k.wait(0.1)
        assert k.status()["fault"]["code"] == "too_hot"
        while rig.world.tc_last < 1310:
            rig.world.tc_offset += 4.0
            k.wait(0.1)
        k.wait(2)
        assert k.status()["temp_c"] > 1300 and k.status()["sensor"]["bad_readings"] == 0

    rig.firing(go, 1210)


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
