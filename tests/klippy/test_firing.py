"""Whole firings through the real module"""

import json
from typing import Any

import pytest

from kiln.records import read, summarise

from .conftest import Rig


@pytest.mark.parametrize("name", ["bisque_06", "glaze_6_slow_cool"])
def test_full_firing(rig: Rig, name: str) -> None:
    segments = json.loads((rig.programs / f"{name}.json").read_text())["segments"]

    def go(k: Any) -> None:
        k.wait(3)
        row = next(p for p in k.ok("programs")["programs"] if p["id"] == name)
        s = k.status()
        k.ok(
            "start",
            program=name,
            rev=row["rev"],
            digest=row["digest"],
            expect_change=s["change"],
        )
        seen = set()
        while k.status()["state"] in ("ramp", "hold"):
            s = k.status()
            seen.add((s["segment"], s["state"]))
            assert k.status("print_stats")["state"] == "printing"
            k.wait(30)
        s = k.status()
        assert s["outcome"] == "finished", s["fault"]
        assert s["state"] == "cooling" and s["short"] == []
        assert {n for n, _ in seen} == set(range(1, len(segments) + 1))
        assert k.status("print_stats")["state"] == "standby"
        k.until_state("complete", 48 * 3600)
        assert "acknowledge" in k.status()["actions"]
        k.until(lambda: k.status()["record"]["id"] is None, 24 * 3600, 60)

    rig.run(go)
    assert [text for _, text in rig.world.log] == ["contactor closed", "contactor open"]
    record = read(str(rig.records / "0001.jsonl"))
    summary = summarise(record)
    assert summary["outcome"] == "finished"
    assert summary["peak"] == pytest.approx(max(s["target_c"] for s in segments), abs=3)
    assert summary["on_s"] == pytest.approx(rig.world.plant.on_s, rel=0.02)
    assert record.skipped == 0 and record.gaps == []
    assert record.log.end and record.log.end["why"] == "cool"
    named = rig.named()
    assert named[:4] == ["begin", "clock", "started", "segment_started"]
    assert named[-3:] == ["heating_done", "cool_enough", "end"]
    index = json.loads((rig.records / "index.json").read_text())["records"]
    assert [(r["id"], r["outcome"]) for r in index] == [(1, "finished")]


def test_weak_elements_level_off_and_the_program_carries_on(rig: Rig) -> None:
    rig.world = rig.vsim.World(model="weak")
    rig.heat(1100)

    def go(k: Any) -> None:
        k.wait(3)
        k.ok("start", program="glaze_6_slow_cool", segment=3)
        k.until(lambda: k.status()["levelled_off_c"], 24 * 3600, 10)
        k.until(lambda: k.status()["outcome"], 24 * 3600, 10)
        s = k.status()
        assert s["outcome"] == "finished" and s["short"]

    rig.run(go)
    assert "levelled_off" in rig.named()


def test_changes_during_a_firing(rig: Rig) -> None:
    rig.heat(1140)

    def go(k: Any) -> None:
        k.wait(3)
        k.ok("start", program="glaze_6_slow_cool", segment=2)
        k.until_state("hold", 3600)
        held = k.status()["hold_left_s"]
        k.ok("adjust_hold", delta_s=600)
        assert k.status()["hold_left_s"] == held + 600
        k.ok("adjust_target", delta_c=5.0)
        k.ok("pause")
        assert k.status()["paused"] and k.status("print_stats")["state"] == "printing"
        k.wait(30)
        k.ok("resume")
        k.ok("skip")
        assert k.status()["segment"] == 3

        assert k.status()["changed"] and "save_changes" in k.status()["actions"]
        before = json.loads((rig.programs / "glaze_6_slow_cool.json").read_text())
        for n in (1, 2):  # the second save has to know the first one's file
            reply = k.ok("save_changes", expect_change=k.status()["change"])
            assert reply["rev"] == before["rev"] + n and not k.status()["changed"]
            k.ok("adjust_hold", delta_s=60)
        after = json.loads((rig.programs / "glaze_6_slow_cool.json").read_text())
        assert after["segments"][1]["hold_s"] == before["segments"][1]["hold_s"] + 600
        k.ok("abort")

    rig.run(go)
