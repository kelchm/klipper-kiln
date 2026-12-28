"""The contactor, the SSR and who may move them"""

from typing import Any

import pytest

from .conftest import Rig


def test_heat_waits_for_the_contactor_and_goes_first(rig: Rig) -> None:
    ssr: list[tuple[float, float]] = []
    world = rig.world

    def watch(k: Any, seconds: float) -> None:
        for _ in range(round(seconds / 0.02)):
            if not ssr or ssr[-1][1] != world.ssr:
                ssr.append((world.now, world.ssr))
            k.wait(0.02)

    def go(k: Any) -> None:
        k.wait(3)
        k.ok("manual", target_c=500)
        watch(k, 5)
        k.ok("abort")
        stopped = world.now
        watch(k, 4)
        (closed,), (opened,) = world.times("closed"), world.times("open")
        on, off = (t for t, _ in ssr[1:])
        assert [level for _, level in ssr] == [0, 1, 0]
        assert on - closed >= 1.0
        assert off - stopped < 1.0
        assert world.opened_at - world.ssr_off_at >= 1.0
        assert opened - off > 0.95  # as seen here, every 0.02 s
        assert opened - stopped < 1.5

    rig.run(go)


@pytest.mark.parametrize("thermocouple", ["ok", "silent"])
def test_the_ssr_is_off_for_a_second_first(rig: Rig, thermocouple: str) -> None:
    """Klipper sends SSR commands ahead of time, so it isn't off yet when the stop comes"""
    world = rig.world

    def go(k: Any) -> None:
        k.wait(3)
        for n in range(12):  # anywhere between two readings, two ticks and two refreshes
            world.tc = "ok"
            k.wait(2)
            k.ok("manual", target_c=1000)
            k.until(lambda: world.ssr, 5, 0.01)
            k.wait(0.31 * n)
            world.tc = thermocouple
            k.wait(0.07)
            now = world.now
            k.ok("abort")
            k.until(lambda: not world.contactor, 2, 0.01)
            assert world.ssr_off_at >= now
            assert 1.0 <= world.opened_at - world.ssr_off_at < 1.2
            k.wait(2)
        assert k.state == "ready"

    rig.run(go)


def test_a_fault_opens_it_at_once(rig: Rig) -> None:
    def go(k: Any) -> None:
        now = rig.world.now
        rig.world.heatsink = 95.0
        k.until_state("fault", 5, 0.05)
        assert k.status()["fault"]["code"] == "heatsink"
        k.wait(0.15)
        assert not rig.world.contactor
        assert rig.world.times("open")[0] - now < 2

    rig.firing(go)


def test_a_start_right_after_a_stop_still_opens_it(rig: Rig) -> None:
    def go(k: Any) -> None:
        k.gcode("KILN_ABORT\nKILN_MANUAL TARGET_C=500")
        assert k.status()["state"] == "ramp"
        k.wait(8)
        assert rig.world.contactor and rig.world.ssr
        (_, again), (opened,) = rig.world.times("closed"), rig.world.times("open")
        assert again - opened >= 2.0

    rig.firing(go)
    assert rig.named(1).count("aborted") == 1
    assert rig.named(2)[:3] == ["begin", "clock", "started"]


def test_the_expander_opens_it_when_klipper_dies_with_the_ssr_off(rig: Rig) -> None:
    def go(k: Any) -> None:
        k.until(lambda: not rig.world.ssr, 3600, 0.05)
        assert rig.world.contactor
        k.kill()

    rig.firing(go, temp=60.0)
    died = rig.world.now
    rig.world.advance(died + 6)
    assert not rig.world.contactor
    assert rig.world.times("open")[0] - died <= 5
    assert rig.world.times("expander: shutdown: Missed scheduling")


def test_a_start_right_after_a_crash_waits_for_the_old_ssr_command(rig: Rig) -> None:
    """Klippy is back before the Expander's 5 s are over. Klipper opens the contactor as it
    connects, but the dead klippy's SSR command goes on for a moment. Found by a random soak."""
    rig.heat(300)
    world = rig.world

    def crash(k: Any) -> None:
        k.wait(0.6)  # so that the next one can start at once: it depends on the last reading
        assert world.ssr and world.contactor
        k.kill()

    def after(k: Any) -> None:
        assert world.ssr and not world.contactor  # what makes this dangerous
        opened = world.opened_at
        k.until(lambda: k.web("kiln/manual", target_c=900)["ok"], 0.2, 0.05)
        k.until(lambda: world.contactor, 5, 0.01)
        assert not world.ssr
        closed = world.times("contactor closed")[-1]
        assert closed - opened >= 2.0
        k.until(lambda: world.ssr, 5, 0.01)
        assert world.now - closed >= 1.0

    rig.firing(crash, temp=900)
    rig.run(after)


def test_nothing_else_sets_the_heater(rig: Rig) -> None:
    def go(k: Any) -> None:
        with pytest.raises(Exception, match="Only the kiln module"):
            k.gcode("SET_HEATER_TEMPERATURE HEATER=kiln TARGET=900")
        assert k.status()["state"] == "ramp"
        assert k.status("heater_generic kiln")["target"] <= 60
        k.gcode("TURN_OFF_HEATERS")
        k.wait(2)
        s = k.status()
        assert (s["state"], s["ended_by"], s["contactor"]) == ("idle", "heaters_off", False)
        assert not rig.world.contactor
        k.gcode("SET_HEATER_TEMPERATURE HEATER=kiln TARGET=0")  # nothing to stop: no complaint
        k.ok("manual", target_c=100)
        k.gcode("SET_HEATER_TEMPERATURE HEATER=kiln TARGET=0")
        assert k.status()["ended_by"] == "heaters_off"

    rig.firing(go)


def test_stop_does_not_wait_for_the_gcode_queue(rig: Rig) -> None:
    def go(k: Any) -> None:
        script = 'TEMPERATURE_WAIT SENSOR="heater_generic kiln" MINIMUM=1200'
        k.reactor.register_callback(lambda e: k.gcode(script))
        k.wait(5)
        assert k.printer.lookup_object("gcode").get_mutex().test()
        now = rig.world.now
        k.ok("abort")
        k.wait(0.6)
        assert not rig.world.ssr
        k.wait(1)
        assert rig.world.times("open")[0] - now < 1.5
        rig.world.tc_offset = 1300  # lets the waiting command finish
        k.wait(20)

    rig.firing(go)


def test_klippers_own_guards_are_replaced(rig: Rig) -> None:
    rig.extra = f"[virtual_sdcard]\npath: {rig.folder}\n[pause_resume]\n[display_status]\n"
    (rig.folder / "x.gcode").write_text("G4 P100\n")

    def go(k: Any) -> None:
        for name in ("verify_heater kiln", "idle_timeout", "pid_calibrate", "print_stats"):
            found = type(k.printer.lookup_object(name))
            assert found.__module__ == "extras.kiln.adapter", name
        assert k.status("print_stats")["state"] == "printing"
        assert k.status("idle_timeout")["state"] == "Printing"
        k.gcode("PID_CALIBRATE HEATER=kiln TARGET=300")
        assert any("Unknown command" in line for line in k.output)
        k.gcode("SDCARD_PRINT_FILE FILENAME=x.gcode")  # Klipper's own module uses the stand-in
        k.wait(5)
        assert k.state == "ready" and k.status()["state"] == "ramp"
        k.ok("abort")
        assert k.status("print_stats")["state"] == "standby"

    rig.firing(go)
