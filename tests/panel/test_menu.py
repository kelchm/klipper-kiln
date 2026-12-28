from dataclasses import replace

import pytest

from kiln.panel.menu import Event, Intent, Model, celsius, choices, fault_id, reduce

from . import library, status


class Knob:
    def __init__(self, key: str = "idle"):
        self.s, self.now = status(key)
        self.m = Model()
        self.programs = library()
        self.send("tick")

    def send(self, event: Event, dt: float = 0.05, delay: float = 0.0) -> Intent | None:
        self.now += dt
        self.s["tick_mono_s"] = self.now
        self.m, intent = reduce(
            self.m, self.s, self.programs, event, self.now, received=self.now - delay
        )
        return intent

    def click(self) -> Intent | None:
        self.send("down")
        return self.send("up")

    def hold(self) -> Intent | None:
        self.send("down")
        self.send("tick", 0.8)
        assert self.m.armed_at == self.now
        return self.send("up")

    def choose(self, item: str) -> Intent | None:
        self.click()
        for _ in range(10):
            if self.m.selected == item:
                return self.click()
            self.send("cw")
        raise AssertionError(item)


def review() -> Knob:
    k = Knob()
    k.click()
    assert k.m.view == "programs"
    k.click()
    assert k.m.view == "start"
    return k


def test_start_review_and_later_step() -> None:
    k = review()
    k.send("cw")
    k.send("cw")
    assert k.m.view == "segment" and k.m.step == 3
    k.click()
    assert k.m.view == "start" and k.m.down is None
    assert k.hold() == (
        "start",
        {
            "program": "glaze_6_slow_cool",
            "rev": 3,
            "digest": "e50d2ecf6f293395",
            "segment": 3,
            "expect_change": 52000,
        },
    )
    assert k.send("up") is None


@pytest.mark.parametrize(
    "cause",
    [
        "cw",
        "ccw",
        "front",
        "change",
        "boot_id",
        "digest",
        "rev",
        "deleted",
        "expired",
        "early",
        "delayed",
        "invalid",
        "stale",
        "action",
    ],
)
def test_cancellation(cause: str) -> None:
    k = review()
    k.send("down")
    k.send("tick", 0.799)
    assert k.m.armed_at is None
    if cause != "early":
        k.send("tick", 0.01)
        assert k.m.armed_at is not None
    if cause in ("cw", "ccw", "front"):
        k.send("cw" if cause == "cw" else "ccw" if cause == "ccw" else "front")
    elif cause == "change":
        k.s["change"] += 1
    elif cause == "boot_id":
        k.s["boot_id"] = "new"
    elif cause in ("digest", "rev"):
        k.programs[0][cause] = 0
    elif cause == "deleted":
        k.programs.clear()
    elif cause == "invalid":
        k.s["sensor"]["valid"] = False
    elif cause == "action":
        k.s["actions"] = ["manual"]
    elif cause == "stale":
        k.m, intent = reduce(k.m, k.s, k.programs, "up", k.now + 3.1)
        assert intent is None
    assert (
        k.send("up", 2.2 if cause == "expired" else 0.05, 0.06 if cause == "delayed" else 0) is None
    )
    assert k.m.view in ("status", "message")
    assert k.send("up") is None


def test_fault_preempts_hold_and_requires_separate_silence_review_clear() -> None:
    k = review()
    k.send("down")
    k.send("tick", 0.81)
    k.s, _ = status("fault")
    assert k.send("up") is None
    assert k.m.view == "status" and k.m.muted is None
    assert k.click() is None and k.m.muted == fault_id(k.s)
    assert k.click() is None and k.m.view == "clear_fault"
    k.send("front")
    assert k.m.view == "status" and k.m.muted
    k.click()
    assert k.hold() == ("clear_fault", {"expect_change": 52005})
    k.s["change"] += 2
    k.s["events"][-1]["change"] += 2
    k.send("tick")
    assert k.m.muted is None


@pytest.mark.parametrize(
    ("state", "menu"),
    [
        ("idle", "programs"),
        ("cooling", "programs"),
        ("complete", "result"),
        ("interrupted", "result"),
        ("hold", "changes"),
        ("ramp", "changes"),
    ],
)
@pytest.mark.parametrize("page", range(3))
def test_pages_and_timeout(state: str, menu: str, page: int) -> None:
    k = Knob(state)
    for _ in range(page):
        k.send("cw")
    assert k.m.page == page and k.m.view == "status"
    k.send("tick", 60)
    assert k.m.page == page
    assert k.click() is None and k.m.view == menu
    assert k.send("tick", 30) is None
    assert k.m.page == page and k.m.view == "status"


def test_page_cycle_and_no_list_wrap() -> None:
    k = Knob("ramp")
    for expected in (1, 2, 0):
        k.send("cw")
        assert k.m.page == expected
    k.send("ccw")
    assert k.m.page == 2
    k.click()
    k.send("ccw")
    assert k.m.selected == "adjust_hold"
    for _ in range(9):
        k.send("cw", 0.02)
    assert k.m.selected == "back" and k.m.top == 1
    k.click()
    assert k.m.page == 2


def test_selection_by_id_and_one_detent_per_row() -> None:
    k = Knob()
    k.programs = [dict(k.programs[0], id=str(i)) for i in range(10)]
    k.click()
    for i in range(1, 8):
        k.send("cw", 0.02)
        assert k.m.selected == f"p:{i}"
    assert k.m.top == 3
    k.programs.reverse()
    k.send("tick")
    assert k.m.selected == "p:7" and k.m.top == 2
    assert choices("programs", k.s, k.programs)[-2:] == ["manual_target", "back"]


def test_manual_speed_reset_and_default() -> None:
    k = Knob()
    k.programs = []
    k.choose("manual_target")
    assert k.m.target_f == 71
    for expected in (72, 73, 123, 133):
        k.send("cw", 0.03 if expected != 133 else 0.08)
        assert k.m.target_f == expected
    for dt in (0.01, 0, 0.02, 0.2):
        k.send("ccw", dt)
    assert k.m.target_f == 129
    k.click()
    assert k.m.seconds == 14400
    for _ in range(3):
        k.send("cw", 0.04)
    assert k.m.seconds == 14400 + 420
    k.click()
    assert k.hold() == (
        "manual",
        {"expect_change": 52000, "hold_s": 14820, "target_c": celsius(129)},
    )


def test_adjust_target_clamp_and_no_drift() -> None:
    k = Knob("hold")
    k.choose("adjust_target")
    assert k.click() is None
    k.choose("adjust_target")
    for _ in range(20):
        k.send("cw", 0.03)
    assert k.m.target_f == 2190
    assert k.click() == ("adjust_target", {"delta_c": 50.0, "expect_change": 52006})
    k.choose("adjust_target")
    k.send("ccw")
    k.send("ccw")
    assert k.click() == ("adjust_target", {"delta_c": -1.11, "expect_change": 52006})


@pytest.mark.parametrize(("event", "delta"), [("cw", 60), ("ccw", -60)])
def test_hold_delta(event: Event, delta: int) -> None:
    k = Knob("hold")
    k.choose("adjust_hold")
    k.send(event)
    assert k.click() == ("adjust_hold", {"delta_s": delta, "expect_change": 52006})


@pytest.mark.parametrize(
    ("state", "action"),
    [
        ("hold", "pause"),
        ("paused", "resume"),
        ("ramp", "skip"),
        ("hold", "abort"),
        ("complete", "acknowledge"),
        ("interrupted", "acknowledge"),
        ("hold", "save_changes"),
    ],
)
def test_actions(state: str, action: str) -> None:
    k = Knob(state)
    result = k.choose(action)
    if action in ("abort", "skip"):
        assert k.click() is None
        k.choose(action)
        result = k.hold()
    elif action in ("pause", "save_changes"):
        result = k.click()
    assert result == (action, {} if action == "abort" else {"expect_change": k.s["change"]})


def test_timeout_during_edit_and_action_filter() -> None:
    k = Knob("hold")
    k.s["actions"] = ["adjust_hold"]
    assert choices("changes", k.s, []) == ["adjust_hold", "back"]
    k.choose("adjust_hold")
    k.send("cw")
    assert k.send("tick", 30) is None
    assert k.m.view == "status" and k.m.seconds == 0
    k.m = replace(k.m, view="adjust_hold", seconds=60, last_input=k.now)
    k.s["actions"] = []
    assert k.click() is None
