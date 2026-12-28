"""Every command, as the web page, g-code and the panel send it"""

import json
import logging
import threading
from pathlib import Path
from typing import Any

import pytest

from kiln.core.programs import digest
from tests.contract import shapes

from .conftest import ROOT, Rig

FIXTURES = ROOT / "tests/fixtures/contract"
CASES = json.loads((FIXTURES / "commands.json").read_text())["cases"]
CHANGE = {
    p.stem: json.loads(p.read_text())["result"]["status"]["kiln"]["change"]
    for p in (FIXTURES / "status").glob("*.json")
}
BUG = "A bug in our own code"
GLAZE = "glaze_6_slow_cool"


def prepare(rig: Rig, case: dict[str, Any]) -> None:
    """The programs and records the cases are about"""
    for path in rig.programs.iterdir():
        path.unlink()
    for path in (FIXTURES / "programs/valid").glob("*.json"):
        if path.stem == GLAZE or case["method"] == "printer.kiln.programs":
            (rig.programs / path.name).write_bytes(path.read_bytes())
    broken = json.loads((FIXTURES / "programs/invalid/too_long.json").read_text())["program"]
    (rig.programs / "broken.json").write_text(json.dumps({**broken, "id": "broken"}))
    if "deleted_rev" in case:
        gone = {"rev": case["deleted_rev"]}
        (rig.programs / "drying.json.deleted").write_text(json.dumps(gone))
    rig.records.mkdir()
    for rid in (41, 42):
        head, rest = (FIXTURES / "records/0001.jsonl").read_bytes().split(b"\n", 1)
        head = json.dumps({**json.loads(head), "id": rid}).encode()
        (rig.records / f"{rid:04d}.jsonl").write_bytes(head + b"\n" + rest)
    if "old tab" in case["about"]:
        notes = json.loads((FIXTURES / "records/0001.notes.json").read_text())
        (rig.records / "0042.notes.json").write_text(json.dumps(notes))


def bring_to(rig: Rig, k: Any, state: str, case: dict[str, Any]) -> None:
    k.wait(3)
    if state in ("ramp", "hold", "levelled_off", "paused", "fault"):
        k.ok("start", program=GLAZE, segment=2)
    if state in ("hold", "levelled_off"):
        k.until_state("hold", 600)
        k.ok("adjust_hold", delta_s=300)
        if "edited during" in case["about"]:
            path = rig.programs / f"{GLAZE}.json"
            path.write_text(json.dumps({**json.loads(path.read_text()), "name": "Edited"}))
    elif state == "paused":
        k.ok("pause")
    elif state == "fault":
        rig.world.heatsink = 95
        k.until_state("fault", 5)
        rig.world.heatsink = None
    elif state == "complete":
        k.ok("manual", target_c=600, hold_s=1)
        k.until_state("complete", 24 * 3600, 60)


@pytest.mark.parametrize("by", ["web", "gcode"])
@pytest.mark.parametrize("case", CASES, ids=lambda c: c["about"])
def test_contract(rig: Rig, case: dict[str, Any], by: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if by == "gcode" and case["gcode"] is None:
        pytest.skip("web only")
    name, given = case["method"].removeprefix("printer.kiln."), case["given"]
    prepare(rig, case)
    if given in ("ramp", "paused", "fault"):
        rig.heat(600)
    elif given in ("hold", "levelled_off"):
        rig.heat(1146)

    def go(k: Any) -> None:
        bring_to(rig, k, given, case)
        params, now = dict(case["params"]), k.status()["change"]
        offset = now - CHANGE[given]  # ours starts at a random number
        if "expect_change" in params:
            params["expect_change"] += offset
        if name == "record_delete" and given == "ramp":
            params["id"] = k.status()["record"]["id"]
        if case["about"] == BUG:
            monkeypatch.setattr(k.kiln.library, "reload", lambda: 1 / 0)
        want = json.loads(json.dumps(case["reply"]))
        if by == "gcode":
            line = " ".join(f"{key.upper()}={value}" for key, value in params.items())
            try:
                k.gcode(f"KILN_{name.upper()} {line}")
            except k.printer.command_error as e:
                error = want["error"]
                assert str(e) == "\n".join([error["text"], *error["problems"]])
            else:
                assert want["ok"]
        else:
            reply = k.web(f"kiln/{name}", **params)
            assert reply.pop("ok") == want.pop("ok"), reply
            assert reply.pop("error") == want.pop("error")
            assert reply.pop("change") - offset == want.pop("change")
            assert set(reply) == set(want)
            if "program" in want:
                assert reply["program"] == want["program"]
            if "programs" in want:
                assert reply["programs"] and reply["bad"]
        assert k.state == "ready"
        if want.get("ok", True) is False or case["reply"]["ok"] is False:
            assert k.status()["change"] == now

    if given == "interrupted":
        rig.heat(600)
        rig.firing(lambda k: k.kill(), temp=700)
        rig.world.advance(rig.world.now + 8)
    rig.run(go)


def test_every_command_is_there(rig: Rig) -> None:
    def go(k: Any) -> None:
        endpoints = k.printer.lookup_object("webhooks")._endpoints
        names = {n.removeprefix("kiln/") for n in endpoints if n.startswith("kiln/")}
        assert names == set(shapes.COMMANDS)
        gcode = k.printer.lookup_object("gcode").ready_gcode_handlers
        assert {n for n in gcode if n.startswith("KILN_")} == {
            f"KILN_{n.upper()}" for n in shapes.FIRING_COMMANDS
        }

    rig.run(go)


JUNK: list[dict[str, Any]] = [
    {},
    {"id": None, "program": None, "rev": None, "unix": None, "target_c": None},
    {"id": [], "program": {"segments": 5}, "rev": {}, "unix": "now"},
    {"program": 7},
    {"id": -1},
    {"target_c": float("nan")},
    {"target_c": 10**400, "unix": 10**400},
    {"unix": True},
    {"delta_s": float("inf")},
    {"delta_c": "\ud800"},
    {"id": "../../etc/passwd", "rev": 0},
    {"expect_change": "1"},
    {"": 1},
]


def test_no_command_lets_an_error_out(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """One that got out would shut Klipper down and end the firing"""

    def go(k: Any) -> None:
        for name in shapes.COMMANDS:
            if name == "abort":
                continue
            for params in JUNK:
                reply = k.web("kiln/" + name, **params)
                assert isinstance(reply["change"], int)
                if not reply["ok"]:
                    assert reply["error"]["code"] in shapes.ERROR_CODES - {"internal"}
        assert k.state == "ready"
        k.ok("abort")
        k.ok("manual", target_c=500)

        def broken(*args: Any, **kw: Any) -> Any:
            raise RuntimeError("a bug")

        with monkeypatch.context() as patch:
            for name in shapes.COMMANDS:
                patch.setattr(k.kiln, f"_do_{name}", broken, raising=False)
            for name in set(shapes.COMMANDS) - {"abort"}:
                params = {"program": "x", "id": 1, "target_c": 50, "delta_s": 1, "delta_c": 1}
                required = shapes.COMMANDS[name][0]
                filled = {**dict.fromkeys(required, 0), **params}
                if name in ("program_get", "program_delete"):
                    filled["id"] = "x"
                reply = k.web("kiln/" + name, **{key: filled[key] for key in required})
                assert reply["error"]["code"] == "internal", name
        assert k.status()["state"] == "ramp" and k.state == "ready"

    rig.firing(go)


@pytest.mark.parametrize("params", [{}, {"expect_change": 1}, {"x": [None], "expect_change": "?"}])
def test_abort_is_always_accepted(rig: Rig, params: dict[str, Any]) -> None:
    def go(k: Any) -> None:
        k.ok("abort", **params)
        assert k.status()["ended_by"] == "web"
        k.ok("abort", **params)
        rig.world.heatsink = 95
        k.wait(5)
        k.ok("abort", **params)

    rig.firing(go)


def test_abort_that_goes_wrong_still_turns_the_heat_off(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any) -> None:
        raise RuntimeError("a bug")

    def go(k: Any) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(k.kiln.core, "abort", broken)
            k.ok("abort")
        assert k.status()["fault"]["code"] == "internal"
        k.wait(0.3)
        assert not rig.world.contactor and k.state == "ready"

    rig.firing(go)


def test_a_bug_in_the_control_loop_is_a_fault(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: Any) -> None:
        raise RuntimeError("a bug")

    def go(k: Any) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(k.kiln, "_publish", broken)
            k.wait(3)
            assert not rig.world.contactor
        k.wait(2)
        assert k.status()["fault"]["code"] == "internal" and k.state == "ready"

    rig.firing(go)


def test_a_core_status_that_keeps_raising(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: Any) -> None:
        raise RuntimeError("a bug")

    def go(k: Any) -> None:
        before = k.status()
        with monkeypatch.context() as patch:
            patch.setattr(k.kiln.core, "status", broken)
            k.wait(3)
            s = k.status()
            assert (s["state"], s["fault"]["code"]) == ("fault", "internal")
            assert not shapes.mismatches(s, shapes.STATUS)
            assert s["events"][-1]["event"] == "faulted" and s["change"] > before["change"]
            assert not s["contactor"] and not s["duty"]
            assert not rig.world.contactor and not rig.world.ssr
            assert json.loads((rig.folder / "fault").read_text())["code"] == "internal"
            ticked = k.kiln.next_tick
            k.wait(3)
            assert k.kiln.next_tick > ticked and k.state == "ready"  # the timer still runs
        k.wait(2)
        assert k.status()["fault"]["code"] == "internal"
        assert rig.world.now - k.status()["tick_mono_s"] < 1.1

    rig.firing(go)
    assert rig.named().count("faulted") == 1


@pytest.mark.parametrize("state", ["ramp", "idle"])
@pytest.mark.parametrize("part", ["sensor.take", "heatsink.get_temp"])
def test_a_reading_that_raises(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, part: str, state: str
) -> None:
    """The second one breaks the status too"""

    def broken(*args: Any) -> None:
        raise RuntimeError("a bug")

    def go(k: Any) -> None:
        k.wait(3)
        before, (owner, name) = k.status(), part.split(".")
        assert before["state"] == state
        with monkeypatch.context() as patch:
            patch.setattr(getattr(k.kiln, owner), name, broken)
            k.wait(1.2)
            s = k.status()
            assert (s["state"], s["fault"]["code"]) == ("fault", "internal")
            assert s["events"][-1]["event"] == "faulted" and s["change"] > before["change"]
            assert not s["contactor"] and not rig.world.contactor
            assert json.loads((rig.folder / "fault").read_text())["code"] == "internal"
            k.wait(5)
            assert rig.world.now - k.status()["tick_mono_s"] > 5  # so screens say it is old
        k.wait(2)
        assert k.state == "ready" and rig.world.now - k.status()["tick_mono_s"] < 1.1

    (rig.firing if state == "ramp" else rig.run)(go)
    if state == "ramp":
        assert rig.named().count("faulted") == 1


# ---- the card


class SlowCard:
    """Holds the module's disk thread at one job"""

    def __init__(self, rig: Rig, k: Any) -> None:
        self.gate = threading.Event()
        rig.world.wait_for_card = False
        k.kiln.worker.submit(lambda: self.gate.wait(20))


def test_a_stalled_card_never_holds_up_the_firing(rig: Rig) -> None:
    def go(k: Any) -> None:
        card = SlowCard(rig, k)
        now = rig.world.now
        reply = k.web("kiln/programs")
        assert reply["error"]["code"] == "internal" and "card" in reply["error"]["text"]
        assert 2 < rig.world.now - now < 3
        assert rig.world.now - k.status()["tick_mono_s"] < 1.1
        k.wait(20)
        assert k.status()["state"] == "ramp" and rig.world.contactor
        card.gate.set()
        rig.world.wait_for_card = True
        k.ok("programs")

    rig.firing(go)


def test_a_late_save_belongs_to_its_own_firing(rig: Rig) -> None:
    def go(k: Any) -> None:
        k.wait(3)
        k.ok("start", program="glaze_6_durable")
        k.ok("adjust_hold", delta_s=600)
        card = SlowCard(rig, k)
        assert k.web("kiln/save_changes")["error"]["code"] == "internal"
        assert k.web("kiln/save_changes")["error"]["code"] == "refused"
        k.ok("abort")
        k.ok("manual", target_c=100)
        k.ok("adjust_hold", delta_s=-600)
        card.gate.set()
        rig.world.wait_for_card = True
        k.wait(5)
        s = k.status()
        assert (s["name"], s["rev"], s["changed"]) == ("Manual", None, True)
        saved = json.loads((rig.programs / "glaze_6_durable.json").read_text())
        assert saved["rev"] == 2  # it did reach the file

    rig.run(go)


@pytest.mark.parametrize("what", ["stop", "off", "front", "fault", "change"])
def test_a_start_waiting_for_the_card_looks_again(rig: Rig, what: str) -> None:
    replies: list[Any] = []
    rig.panel = what == "front"

    def go(k: Any) -> None:
        k.wait(3)
        card = SlowCard(rig, k)
        expect = {} if what == "fault" else {"expect_change": k.status()["change"]}
        k.reactor.register_callback(
            lambda e: replies.append(k.web("kiln/start", program="bisque_06", **expect))
        )
        k.wait(0.2)
        if what == "stop":
            k.ok("abort")
        elif what == "off":
            k.gcode("TURN_OFF_HEATERS")
        elif what == "front":
            for level in (0, 1):
                rig.world.boards["menu"].set_pin("PF0", level)
                k.wait(0.2)
        elif what == "fault":
            k.kiln.core.fault("internal", "A bug")
            k.wait(1)
            k.ok("clear_fault")
        else:
            k.ok("manual", target_c=100)
            k.ok("skip")
        card.gate.set()
        rig.world.wait_for_card = True
        k.wait(2)
        assert k.status()["program"] is None
        assert not rig.world.contactor or what == "change"

    rig.run(go)
    assert [r["error"]["code"] for r in replies] == ["stale" if what == "change" else "refused"]


def test_notes_and_deleting(rig: Rig) -> None:
    notes = {
        "rev": 0,
        "title": "Tiles",
        "load": "",
        "notes": "",
        "started": None,
        "cones": [],
        "exclude": False,
    }

    def go(k: Any) -> None:
        assert k.ok("record_notes", id=1, **notes)["rev"] == 1
        assert k.web("kiln/record_delete", id=1)["error"]["code"] == "refused"
        k.ok("abort")
        k.wait(30)
        assert k.status()["record"]["id"] is None  # below 60 °C, so it is closed
        k.ok("record_delete", id=1)

    rig.firing(go)
    assert json.loads((rig.records / "index.json").read_text())["records"] == []
    assert sorted(p.name for p in (rig.records / "deleted").iterdir()) == [
        "0001.jsonl",
        "0001.notes.json",
    ]


def test_programs_edited_outside_are_seen(rig: Rig) -> None:
    def go(k: Any) -> None:
        k.wait(3)
        path = Path(rig.programs / "bisque_06.json")
        shown = k.ok("program_get", id="bisque_06")
        path.write_text(json.dumps({**shown["program"], "name": "Edited"}))
        change = k.status()["change"]
        reply = k.web(
            "kiln/start", program="bisque_06", rev=1, digest=shown["digest"], expect_change=change
        )
        assert reply["error"]["code"] == "conflict"
        fresh = k.ok("program_get", id="bisque_06")
        assert fresh["digest"] == digest(fresh["program"]) != shown["digest"]
        k.ok("start", program="bisque_06", rev=1, digest=fresh["digest"], expect_change=change)
        assert k.status()["name"] == "Edited"

    rig.run(go)


def test_a_recorder_that_fails_does_not_matter(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    rig.records.write_text("not a folder")
    caplog.set_level(logging.CRITICAL)

    def go(k: Any) -> None:
        s = k.status()
        assert s["state"] == "ramp" and s["record"]["id"] is None and s["record"]["error"]
        k.ok("abort")

    rig.firing(go)
