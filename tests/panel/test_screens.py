"""Review new masks before committing. Regenerate with python -m tests.panel.test_screens."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from kiln.panel.bitmap import fit, width
from kiln.panel.menu import Model, fault_id, reading, stale
from kiln.panel.screens import Screen, labels, schedule, temp

from . import FIXTURES, library, status
from .png1bit import pixels, read, write

GOLDEN = Path(__file__).parent / "golden"
STATUSES = sorted(p.stem for p in (FIXTURES / "status").glob("*.json"))


def scenes() -> dict[str, bytes]:
    frames = {}
    screen = Screen([bytearray(128) for _ in range(8)])
    programs = library()
    p = programs[0]

    def draw(
        key: str,
        fixture: str,
        model: Model | None = None,
        *,
        flash: bool = False,
        delay: float = 0.0,
        **changes: object,
    ) -> None:
        s, now = status(fixture)
        screen.render(s | changes, now + delay, model, programs, flash=flash)
        frames[key] = pixels(screen.pages)

    for key in STATUSES:
        draw(key, key)
    for key in (
        "ramp",
        "hold",
        "waiting",
        "reading_lost",
        "paused",
        "levelled_off",
        "controlled_cooling",
        "interrupted",
    ):
        draw(key + "_detail", key, Model(page=1))
    draw("lag", "waiting", temp_c=1100.0)
    draw("lag_blink", "waiting", temp_c=1100.0, delay=1)
    draw("wait_hold", "hold", waiting=True)
    draw("complete_normal", "complete", short=[])
    draw("aborted", "aborted_cooling", flash=True)
    draw("manual_ramp", "manual", state="ramp")
    muted = Model(muted=fault_id(status("fault")[0]))
    draw("silenced", "fault", muted)
    draw("clear_fault", "fault", muted.open("clear_fault"))
    draw("unknown_fault", "fault", fault={"code": "other", "text": "Inspect the wiring"})
    draw("diagnostics", "ramp", Model(page=2))
    draw("diagnostics_errors", "reading_lost", Model(page=2), record={"error": "Disk full"})
    draw(
        "sensor_errors",
        "reading_lost",
        Model(view="diagnostics", top=1),
        record={"error": "Disk full"},
    )
    draw("changes", "hold", Model(view="changes", selected="adjust_hold"))
    draw("resume", "paused", Model(view="changes", selected="resume"))
    draw("settings", "idle", Model(view="settings", selected="night"))
    draw("result", "complete", Model(view="result", selected="acknowledge"))
    draw("extend", "hold", Model(view="adjust_hold", seconds=600))
    draw("shorten", "hold", Model(view="adjust_hold", seconds=-300))
    draw("target", "hold", Model(view="adjust_target", target_f=2090))
    for key in ("pause", "abort", "skip", "save_changes"):
        draw(key, "hold", Model(view=key))
    draw("skip_last", "controlled_cooling", Model(view="skip"))
    m = Model(view="manual_target", target_f=850, seconds=1800)
    for key in ("manual_target", "manual_time", "manual"):
        draw("manual_confirm" if key == "manual" else key, "idle", m.open(key))
    m = Model(view="start", program=p["id"], digest=p["digest"], rev=p["rev"])
    draw("confirm", "idle", m)
    draw("armed", "idle", replace(m, armed_at=1))
    draw("from_segment", "idle", replace(m, view="segment", step=3))
    draw("review_later", "idle", replace(m, step=3))
    programs.extend(
        dict(p, id=f"p{i}", name=label, cone="06")
        for i, label in enumerate(["Bisque", "Glaze", "Bright", "Long name for a firing"])
    )
    draw("programs", "idle", Model(view="programs", selected="p:p0"))
    draw("programs_end", "idle", Model(view="programs", selected="back", top=2))
    return frames


def test_goldens(tmp_path: Path) -> None:
    frames = scenes()
    assert set(frames) == {p.stem for p in GOLDEN.glob("*.png")}
    diffs = []
    for name, actual in frames.items():
        expected = read(GOLDEN / f"{name}.png")
        if expected != actual:
            path = tmp_path / f"{name}.xor.png"
            write(path, bytes(a ^ b for a, b in zip(expected, actual, strict=True)))
            diffs.append(str(path))
    assert not diffs, diffs


@pytest.mark.parametrize("key", STATUSES)
def test_contract_age(key: str) -> None:
    s, now = status(key)
    expected = json.loads((FIXTURES / "status" / f"{key}.json").read_text())["expect"]
    assert stale(s, now) == expected["stale"]
    assert (reading(s, now) is not None) == expected["reading_live"]


def test_age_between_ticks() -> None:
    s, now = status("ramp")
    assert reading(s, now + 2.9) is None
    assert not stale(s, s["tick_mono_s"] + 3)
    assert stale(s, s["tick_mono_s"] + 3.001)


def test_skipped_ramp_uses_actual_start_for_eta_and_cursor() -> None:
    s, _ = status("ramp")
    s.update(segment=3, segment_start_c=680, setpoint_c=680, hold_left_s=600)
    screen = Mock()
    assert schedule(screen, s, plot=True) == "~14h"
    # 8.2 nominal hours into a 22.4 hour plan, at 680°C on the 21-1204°C axis.
    assert screen.plot.call_args.args[1] == (47, 56)


def test_pixels_and_units() -> None:
    assert temp(1204.44) == "2200°F"
    assert temp(None) == "—"
    assert width("1111") == width("0000")
    assert fit("a🍃", 20) == "a?"
    assert fit("A long name", 12) == "A…"
    p = library()[0]
    rows = [dict(p, id=str(i), cone="06", name="A very long program " + str(i)) for i in range(2)]
    names = labels(rows)
    assert names["0"].startswith("▲06") and names["0"] != names["1"]
    assert all(width(s) <= 84 for s in names.values())


@pytest.mark.parametrize("value", [-50, 0, 20, 1204.44, 1300])
def test_temperature_boundaries(value: float) -> None:
    scr = Screen([bytearray(128) for _ in range(8)])
    for key in STATUSES:
        s, now = status(key)
        for page in range(3):
            scr.render(dict(s, temp_c=value, name="W" * 24, cone="022"), now, Model(page=page))


def test_stale_hides_every_view_and_reading() -> None:
    scr = Screen([bytearray(128) for _ in range(8)])
    scr.render({}, 10)
    expected = pixels(scr.pages)
    for key in STATUSES:
        s, _ = status(key)
        scr.render(s, 10**8, Model(view="start", page=1))
        assert pixels(scr.pages) == expected


if __name__ == "__main__":
    for key, frame in scenes().items():
        write(GOLDEN / f"{key}.png", frame)
