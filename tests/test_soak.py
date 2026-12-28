"""Keeps `mise run soak` working. The long runs are done by hand."""

import os

import pytest

from kiln.core.firing import Kiln, Outputs
from sim.soak.shared import run_one


@pytest.mark.parametrize(("phase", "seed"), [("core", 1), ("klippy", 1)])
def test_a_seed_passes_and_is_always_the_same(phase: str, seed: int) -> None:
    if phase == "klippy":
        try:
            import sim.vsim  # noqa: F401
        except ImportError as e:
            if os.environ.get("CI"):
                raise
            pytest.skip(str(e))
    first, again = run_one(phase, seed), run_one(phase, seed)
    assert first.failure is None, first.failure
    assert first.records == first.firings > 0
    assert (first.digest, first.story) == (again.digest, again.story)


def test_a_bug_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Kiln, "outputs", lambda kiln: Outputs(0.0, kiln.state != "idle"))
    result = run_one("core", 1)
    assert result.failure and result.failure[0] == "power only in ramp and hold"
