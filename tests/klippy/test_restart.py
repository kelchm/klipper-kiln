"""What survives when Klipper stops, however it stops. The kiln always stays off afterwards."""

import json
import threading
from itertools import pairwise
from typing import Any

import pytest

from kiln.records import read

from .conftest import Rig


def stays_off(rig: Rig, k: Any, seconds: float = 60) -> None:
    before = len(rig.world.times("contactor closed"))
    k.wait(seconds)
    assert k.status()["state"] in ("idle", "cooling", "fault")
    assert not rig.world.contactor and len(rig.world.times("contactor closed")) == before


@pytest.mark.parametrize("gap", [0.5, 3.0, 8.0, 60.0])
def test_killed(rig: Rig, gap: float) -> None:
    """The boards may be in the middle of their 5 s when Klipper comes back"""
    rig.heat(300)
    rig.firing(lambda k: k.kill())
    died = rig.world.now
    rig.world.advance(died + gap)

    def after(k: Any) -> None:
        k.wait(5)
        assert rig.world.times("contactor open")[0] - died < 6
        s = k.status()
        assert s["interrupted"]["record_id"] == 1
        assert s["interrupted"]["ended_by"] == "power_or_crash"
        assert s["state"] == "cooling" and "acknowledge" in s["actions"]
        assert s["record"]["id"] == 1  # the same record goes on
        stays_off(rig, k)
        change = s["change"]
        k.ok("acknowledge")
        s = k.status()
        assert s["interrupted"] is None and s["change"] == change + 1
        assert s["events"][-1]["event"] == "acknowledged"

    rig.run(after)
    named = rig.named()
    assert named.count("begin") == 1 and named.count("restarted") == 1

    def later(k: Any) -> None:
        k.wait(5)
        assert k.status()["interrupted"] is None

    rig.run(later)


def test_continued_firing(rig: Rig) -> None:
    rig.heat(400)

    def before(k: Any) -> None:
        k.wait(3)
        k.ok("start", program="bisque_06", segment=3)
        k.wait(120)
        k.kill()

    rig.run(before)
    rig.world.advance(rig.world.now + 90)

    def after(k: Any) -> None:
        k.wait(5)
        seen = k.status()["interrupted"]
        assert (seen["program"], seen["segment"]) == ("bisque_06", 3)
        k.wait(60)
        k.ok("start", program="bisque_06", segment=seen["segment"])
        s = k.status()
        assert s["interrupted"] is None and s["record"]["id"] == 2
        k.wait(60)

    rig.run(after)
    old = read(str(rig.records / "0001.jsonl"))
    assert old.gaps and old.log.outcome == "interrupted"
    assert old.log.end and old.log.end["why"] == "superseded"
    head = rig.lines(2)[0]
    assert head["continues"] == 1 and head["start_segment"] == 3


@pytest.mark.parametrize("command", ["RESTART", "FIRMWARE_RESTART"])
def test_restart_command_while_heating(rig: Rig, command: str) -> None:
    rig.heat(300)
    lives: list[float] = []

    def go(k: Any) -> None:
        lives.append(rig.world.now)
        k.wait(3)
        if len(lives) == 1:
            k.ok("manual", target_c=500)
            k.wait(5)
            k.gcode(command)
            assert not rig.world.contactor
            raise AssertionError if not k.printer.run_result else Stop
        assert k.status()["interrupted"]["ended_by"] == "restart"
        stays_off(rig, k)

    class Stop(Exception):
        pass

    # The first life ends while its script is still in the restart command
    args = rig.vsim.start_args(rig.vsim.write_config(rig.folder))
    with pytest.raises(Stop):
        rig.vsim.run(rig.world, rig.folder / "printer.cfg", go, args)
    args["start_reason"] = command.lower()
    rig.world.advance(rig.world.now + 1)
    rig.vsim.run(rig.world, rig.folder / "printer.cfg", go, args)
    aborted = next(x for x in rig.lines() if isinstance(x, dict) and x["e"] == "aborted")
    assert aborted["reason"] == "restart"
    assert rig.named().index("aborted") < rig.named().index("restarted")


@pytest.mark.parametrize("how", ["estop", "mcu", "bug"])
def test_shutdown_recovers_by_itself(rig: Rig, how: str) -> None:
    rig.heat(300)
    rig.options["recover_delay"] = 10
    stopped: list[float] = []

    def go(k: Any) -> None:
        if stopped:
            assert 10 <= rig.world.now - stopped[0] < 20
            k.wait(3)
            assert k.status()["interrupted"]["ended_by"] == "klipper_shutdown"
            stays_off(rig, k)
            return
        k.wait(3)
        k.ok("manual", target_c=500)
        k.wait(5)
        stopped.append(rig.world.now)
        if how == "estop":
            k.web("emergency_stop")
        elif how == "mcu":
            rig.world.boards["expander"].shutdown("Timer too close")
        else:
            k.reactor.register_callback(lambda e: 1 / 0)
        k.wait(0.5)
        assert k.state == "shutdown" and not rig.world.contactor
        assert k.status()["ended_by"] == "klipper_shutdown"
        assert k.web("kiln/manual", target_c=100)["error"]["code"] == "refused"
        assert k.status("print_stats")["state"] == "standby"
        k.wait(100)
        raise AssertionError("it did not restart")

    rig.run(go)
    assert "aborted" in rig.named()


def test_only_abort_is_accepted_in_a_shutdown(rig: Rig) -> None:
    """An `acknowledge` was answered with ok, but never recorded, so the notice came back"""
    rig.heat(300)
    rig.firing(lambda k: k.kill())
    rig.world.advance(rig.world.now + 8)
    commands: dict[str, dict[str, Any]] = {
        "acknowledge": {},
        "clear_fault": {},
        "pause": {},
        "resume": {},
        "skip": {},
        "adjust_hold": {"delta_s": 60},
        "adjust_target": {"delta_c": 5},
        "save_changes": {},
        "start": {"program": "bisque_06"},
        "manual": {"target_c": 100},
    }
    stopped = False

    def go(k: Any) -> None:
        nonlocal stopped
        k.wait(5)
        assert k.status()["interrupted"]
        if not stopped:
            stopped = True
            k.web("emergency_stop")
            k.wait(0.5)
            assert k.state == "shutdown"
            for name, given in commands.items():
                error = k.web("kiln/" + name, **given)["error"]
                assert error and error["text"] == "Klipper is restarting", name
            k.ok("abort")
            assert k.status()["interrupted"]
            k.wait(100)
            raise AssertionError("it did not restart")
        k.ok("acknowledge")
        assert k.status()["interrupted"] is None

    rig.run(go)
    assert rig.named().count("acknowledged") == 1


@pytest.mark.parametrize("temp", [300, 30])
def test_acknowledged_before_the_first_reading(rig: Rig, temp: float) -> None:
    """The record isn't open again yet, and with a broken thermocouple it never will be"""
    rig.heat(temp)
    rig.firing(lambda k: k.kill())
    rig.world.advance(rig.world.now + 8)
    rig.world.tc = "open"

    def acknowledge(k: Any) -> None:
        k.wait(10)
        s = k.status()
        assert s["record"]["id"] is None and s["interrupted"]
        k.ok("acknowledge")
        assert k.status()["interrupted"] is None
        k.wait(1)
        k.kill()

    rig.run(acknowledge)
    rig.world.advance(rig.world.now + 8)
    rig.world.tc = "ok"

    def after(k: Any) -> None:
        assert k.status()["interrupted"] is None
        k.wait(5)
        s = k.status()
        assert s["interrupted"] is None and s["record"]["error"] is None
        assert s["record"]["id"] == (1 if temp > 60 else None)

    rig.run(after)
    named = rig.named()
    assert named.count("acknowledged") == 1
    assert named[-1] == ("clock" if temp > 60 else "end")
    times = [x["t"] if isinstance(x, dict) else x[0] for x in rig.lines()]
    assert times == sorted(times)
    assert read(str(rig.records / "0001.jsonl")).log.outcome == "interrupted"


def test_boards_that_stay_away(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """At once three times, then after 10, 30 and 60 s, then every minute. Klipper then leaves out
    its own goodbye, and the recorder still has to work afterwards."""
    vsim, tries = rig.vsim, []

    def gone(self: Any, *args: Any) -> None:
        tries.append(rig.world.now)
        if len(tries) <= 8:
            raise vsim.serialhdl.error("no board")
        connect(self, *args)

    connect = vsim.Serial.connect_uart
    monkeypatch.setattr(vsim.Serial, "connect_uart", gone)

    def go(k: Any) -> None:
        if k.state != "ready":
            k.wait(1000)
        k.wait(3)
        assert k.status()["record"]["error"] is None

    rig.run(go)
    gaps = [round(b - a) for a, b in pairwise(tries[:9])]
    assert gaps == [1, 1, 1, 11, 31, 61, 61, 61]


def test_fault_outlives_a_restart(rig: Rig) -> None:
    rig.heat(300)

    def fail(k: Any) -> None:
        rig.world.heatsink = 95
        k.until_state("fault", 5)
        k.wait(1)
        rig.world.heatsink = None
        k.kill()

    rig.firing(fail)
    assert json.loads((rig.folder / "fault").read_text())["code"] == "heatsink"

    def after(k: Any) -> None:
        k.wait(3)
        s = k.status()
        assert (s["state"], s["outcome"]) == ("fault", "fault")
        assert s["fault"]["code"] == "heatsink" and s["actions"] == ["clear_fault"]
        assert s["events"] == [] and s["interrupted"] is None
        assert k.web("kiln/manual", target_c=100)["error"]["text"] == "Clear the fault first"

    def clear(k: Any) -> None:
        after(k)
        k.ok("clear_fault")

    def again(k: Any) -> None:
        k.wait(3)
        k.ok("manual", target_c=100)

    rig.run(after)
    rig.run(clear)
    assert not (rig.folder / "fault").exists()
    rig.run(again)


def test_fault_comes_before_an_interruption(rig: Rig) -> None:
    rig.heat(300)
    rig.firing(lambda k: k.kill())
    rig.world.advance(rig.world.now + 8)
    (rig.folder / "fault").write_text('{"code": "heatsink", "text": "Too hot"}')

    def after(k: Any) -> None:
        k.wait(3)
        s = k.status()
        assert s["actions"] == ["clear_fault"] and s["interrupted"]
        k.ok("acknowledge")
        assert k.status()["interrupted"]  # nothing happens in `fault`
        k.ok("clear_fault")
        assert "acknowledge" in k.status()["actions"]
        k.ok("acknowledge")
        assert k.status()["interrupted"] is None

    rig.run(after)


@pytest.mark.parametrize("text", ["", "{", '{"code": "new", "text": "?"}', "[]", '{"code": []}'])
def test_damaged_fault_file_is_still_a_fault(rig: Rig, text: str) -> None:
    (rig.folder / "fault").write_text(text)

    def go(k: Any) -> None:
        k.wait(3)
        assert k.status()["fault"]["code"] == "internal"
        k.ok("clear_fault")

    rig.run(go)
    assert not (rig.folder / "fault").exists()


def test_fault_is_kept_when_recording_fails(rig: Rig) -> None:
    rig.records.write_text("not a folder")

    def fail(k: Any) -> None:
        rig.world.tc = "open"
        k.until_state("fault", 10)
        k.wait(1)
        k.kill()

    rig.firing(fail)
    assert json.loads((rig.folder / "fault").read_text())["code"] == "no_reading"


def test_fault_file_that_cannot_be_written_is_tried_again(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: Any) -> None:
        raise OSError(28, "No space left on device")

    def fail(k: Any) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(k.kiln.latch.file, "write", full)
            rig.world.tc = "open"
            k.until_state("fault", 10)
            k.wait(15)
            assert k.kiln.latch.unsaved
        k.wait(15)
        assert (rig.folder / "fault").exists()

    rig.firing(fail)


def test_a_late_clear_does_not_remove_a_new_fault(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same fault again, while the card is still busy with the clear"""

    def go(k: Any) -> None:
        file, gate = k.kiln.latch.file, threading.Event()
        write = file.write

        def slow(fault: Any) -> None:
            if fault is None:
                gate.wait(20)
            write(fault)

        def heat_until_too_hot() -> None:
            k.ok("manual", target_c=500)
            rig.world.heatsink = 95
            k.until_state("fault", 5)
            rig.world.heatsink = None
            k.wait(10)

        k.wait(3)
        heat_until_too_hot()
        assert (rig.folder / "fault").exists()
        monkeypatch.setattr(file, "write", slow)
        rig.world.wait_for_card = False
        k.ok("clear_fault")
        heat_until_too_hot()
        threading.Timer(0.3, gate.set).start()  # while Klipper is going down

    rig.run(go)
    rig.world.wait_for_card = True

    def after(k: Any) -> None:
        k.wait(3)
        assert k.status()["fault"]["code"] == "heatsink"
        assert k.web("kiln/manual", target_c=100)["error"]["text"] == "Clear the fault first"

    rig.run(after)


def test_config_mistake_leaves_nothing_behind(rig: Rig) -> None:
    """The recorder from before a restart has to let go, or the next one couldn't record"""
    rig.extra = "[nonsense]\n"

    def broken(k: Any) -> None:
        assert k.state == "error"

    rig.run(broken)
    rig.extra = ""

    def go(k: Any) -> None:
        assert k.status()["record"]["error"] is None

    rig.firing(go)


def test_kiln_has_to_come_first(rig: Rig) -> None:
    config = rig.vsim.write_config(rig.folder)
    text = config.read_text()
    heater = text[text.index("[heater_generic kiln]") : text.index("[temperature_sensor")]
    config.write_text(heater + text.replace(heater, ""))

    def go(k: Any) -> None:
        message, state = k.printer.get_state_message()
        assert state == "error" and "KILN_MAX31856" in message

    rig.vsim.run(rig.world, config, go)
