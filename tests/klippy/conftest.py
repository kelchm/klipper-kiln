"""The real module in the real klippy host code, in simulated time. Needs `mise run klipper`."""

import os
import shutil
from collections.abc import Callable, Iterator
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from tests.contract import shapes

if TYPE_CHECKING:
    from sim.vsim import Session, World

ROOT = Path(__file__).parents[2]


class Rig:
    """One kiln with its card, through any number of restarts"""

    def __init__(self, folder: Path) -> None:
        from sim import vsim

        self.vsim = vsim
        self.world: World = vsim.World()
        self.folder = folder
        self.programs, self.records = folder / "programs", folder / "records"
        shutil.copytree(ROOT / "programs", self.programs)
        self.panel = False
        self.extra = ""  # more Klipper config
        self.options: dict[str, Any] = {}

    def heat(self, temp: float, soak_s: int = 0) -> None:
        """The kiln is already this hot"""
        self.world.plant.heat_to(temp, soak_s)

    def run(self, script: "Callable[[Session], Any]") -> Any:
        """From power on until the script returns. A `k.kill()` in it ends klippy at once."""
        vsim = self.vsim
        config = vsim.write_config(self.folder, self.panel, self.extra, **self.options)
        try:
            return vsim.run(self.world, config, script)
        finally:
            self.world.advance(self.world.now + 1.0)

    def firing(self, script: "Callable[[Session], Any]", temp: float = 500.0) -> Any:
        """The same, with a manual hold under way"""

        def go(k: "Session") -> Any:
            k.wait(3)
            k.ok("manual", target_c=temp, hold_s=36000)
            k.wait(5)
            assert self.world.contactor and self.world.ssr
            return script(k)

        return self.run(go)

    def lines(self, rid: int = 1) -> list[Any]:
        from kiln.records import parse

        lines, skipped = parse((self.records / f"{rid:04d}.jsonl").read_bytes())
        assert not skipped
        return lines

    def named(self, rid: int = 1) -> list[str]:
        """The kinds of event in a record, in order"""
        return [x["e"] for x in self.lines(rid) if isinstance(x, dict)]


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    try:
        import_module("sim.vsim")
    except ImportError as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(str(e))
    controller = import_module("extras.kiln.adapter").Controller
    publish = controller._publish
    found: list[str] = []
    seen = {"count": 0, "change": 0}
    rig = Rig(tmp_path)

    def checked(self: Any) -> None:
        """Every status has to be as the contract says. Hours of the same take too long to check,
        so after a while only one in 50 is, and every one that follows an event."""
        publish(self)
        s = self.status
        seen["count"] += 1
        if seen["count"] < 1000 or seen["count"] % 50 == 0 or s["change"] != seen["change"]:
            found.extend(shapes.mismatches(s, shapes.STATUS))
        seen["change"] = s["change"]
        if s["duty"] and not s["contactor"]:
            found.append("power with the contactor open")
        if (s["fault"] is not None) != (s["state"] == "fault"):
            found.append("fault and state disagree")

    monkeypatch.setattr(controller, "_publish", checked)
    yield rig
    assert not found, found[:5]
