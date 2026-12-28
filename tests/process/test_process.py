"""What simulated time can't show: Klipper's real serial code and threads, its real microcontroller
code with its own time limits, and processes that really die. Needs `mise run sil`.

The scenarios spend their time waiting, so they run side by side.
"""

import os
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor

import pytest

from .bench import BOARD, OK, OPEN, RESET, WIRE, Bench

AT_ONCE = 5
Scenario = Callable[[Bench], None]


def open_tolerated(b: Bench) -> None:
    b.start()
    b.heat()
    before = b.status()["sensor"]["bad_readings"]
    b["tc_mode"] = OPEN
    time.sleep(2)
    assert b["coil"]
    b["tc_mode"] = OK
    time.sleep(2)
    s = b.status()
    assert s["state"] == "ramp" and s["sensor"]["valid"] and b["coil"]
    assert s["sensor"]["bad_readings"] >= before + 5


def open_fault(b: Bench) -> None:
    b.start()
    b.heat()
    b["tc_mode"] = OPEN
    assert 4 < b.opens(9) < 8
    time.sleep(12)
    s = b.status()
    assert s["fault"]["code"] == "no_reading" and b.state == "ready"
    assert not b["ssr"] and not s["sensor"]["valid"]


def chip_reset(b: Bench) -> None:
    b.start()
    b.heat()
    b["tc_mode"] = RESET
    b.until(lambda: b.status()["sensor"]["rewrites"] == 1, 6)
    time.sleep(3)
    s = b.status()
    assert s["sensor"]["valid"] and s["sensor"]["rewrites"] == 1
    assert abs(s["temp_c"] - b["temp"]) < 15
    assert b.state == "ready"


def data_wire(b: Bench) -> None:
    b.start()
    b.heat()
    b["tc_mode"] = WIRE
    b.opens(8)
    assert b.status()["fault"]["code"] == "no_reading"
    time.sleep(5)
    assert b.state == "ready"


def outside(b: Bench) -> None:
    b.start()
    b.heat()
    with pytest.raises(RuntimeError, match="Only the kiln module"):
        b.gcode("SET_HEATER_TEMPERATURE HEATER=kiln TARGET=900")
    assert b.status("heater_generic kiln")["target"] <= 300
    assert b.status("print_stats")["state"] == "printing"
    for _ in range(3):  # at any moment between two readings
        b.gcode("TURN_OFF_HEATERS")
        b.opens(2)
        assert 1.0 <= b.lead < 1.4
        assert b.status()["ended_by"] == "heaters_off"
        assert b.status("print_stats")["state"] == "standby"
        b.heat()


def abort_blocked(b: Bench) -> None:
    b.start()
    b.heat()
    wait = 'TEMPERATURE_WAIT SENSOR="heater_generic kiln" MINIMUM=1200'
    with b.send("gcode/script", script=wait):
        time.sleep(1)
        began = time.monotonic()
        b.ok("abort")
        b.until(lambda: not b["ssr"], 1)  # the heat goes first, then the contactor
        b.opens(2)
        assert time.monotonic() - began < 1.6
        assert 1.0 <= b.lead < 1.4  # the contacts never switch the load
        assert b.status()["ended_by"] == "web"


def kill_ssr_on(b: Bench) -> None:
    b.start()
    b.heat(to=200, target=600)
    b.kill()
    assert b["coil"]
    assert b.opens(6) > 0.2
    b.start(wait=False)
    b.until(lambda: b.state == "ready" and b.status()["record"]["id"], 40)
    s = b.status()
    assert s["interrupted"]["ended_by"] == "power_or_crash"
    assert s["interrupted"]["record_id"] == s["record"]["id"] == 1
    assert s["state"] in ("cooling", "idle")
    time.sleep(3)
    assert not b["coil"] and not b["ssr"]
    kinds = [line["e"] for line in b.record() if isinstance(line, dict)]
    assert kinds.count("begin") == 1 and kinds.count("restarted") == 1


def kill_ssr_off(b: Bench) -> None:
    """The SSR's own time limit doesn't run while it is off. Before, the contactor stayed closed"""
    b.start()
    b.heat(target=70)
    b.until(lambda: b["temp"] > 71 and not b["ssr"], 20)
    b.kill()
    assert not b["ssr"] and b["coil"]
    assert b.opens(6) > 0.2
    assert not b["ssr"]


def estop(b: Bench) -> None:
    b.start()
    b.heat(to=150)
    b.request("emergency_stop")
    b.opens(1)
    b.until(lambda: b.state == "shutdown", 2)
    b.until(lambda: b.state == "ready" and b.status()["sensor"]["valid"], 40)
    s = b.status()
    assert s["interrupted"]["ended_by"] == "klipper_shutdown"
    time.sleep(3)
    assert not b["coil"] and not b["ssr"]


def board_gone(b: Bench) -> None:
    b.start()
    b.heat()
    b.boards["host"].kill()
    b.boards["host"].wait()
    b.opens(10)
    (b.folder / "host").unlink()
    time.sleep(15)
    assert b.state != "ready"
    b.boards["host"] = b.board("host")
    b.until(lambda: b.state == "ready" and b.status()["sensor"]["valid"], 60)
    time.sleep(3)
    assert not b["coil"] and not b["ssr"]


SCENARIOS: list[Scenario] = [
    board_gone,  # the slowest first
    open_fault,
    estop,
    kill_ssr_on,
    kill_ssr_off,
    chip_reset,
    data_wire,
    abort_blocked,
    open_tolerated,
    outside,
]


def run(scenario: Scenario) -> None:
    bench = Bench()
    try:
        scenario(bench)
    except Exception as e:
        e.add_note(bench.why())
        log = bench.folder / "klippy.log"
        if log.exists():
            lines = log.read_text(errors="replace").splitlines()
            shown = [x for x in lines if not x.startswith(("Stats ", "Sent ", "Receive"))]
            e.add_note("\n".join(shown[-40:]))
        raise
    finally:
        bench.close()


@pytest.fixture(scope="module")
def running(request: pytest.FixtureRequest) -> Iterator[dict[str, "Future[None]"]]:
    if not BOARD.exists():
        if os.environ.get("CI"):
            raise FileNotFoundError(BOARD)
        pytest.skip("mise run sil builds the boards")
    wanted = {item.name for item in request.session.items}
    with ThreadPoolExecutor(AT_ONCE) as pool:
        yield {
            s.__name__: pool.submit(run, s)
            for s in SCENARIOS
            if f"test_scenario[{s.__name__}]" in wanted
        }


@pytest.mark.parametrize("name", [s.__name__ for s in SCENARIOS])
def test_scenario(running: dict[str, "Future[None]"], name: str) -> None:
    running[name].result(timeout=150)
