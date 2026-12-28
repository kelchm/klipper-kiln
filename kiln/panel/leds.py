"""All three Mini12864 pixels share the same state colour."""

from typing import Any

from .menu import Data, stale

DAY = {
    "idle": (0.0, 0.30, 0.0),
    "ramp": (0.60, 0.20, 0.0),
    "hold": (0.60, 0.15, 0.0),
    "cooling": (0.0, 0.25, 0.25),
    "complete": (0.0, 0.60, 0.0),
    "fault": (0.80, 0.0, 0.0),
    "abort": (0.45, 0.45, 0.45),
    "dark": (0.0, 0.0, 0.0),
}


class LEDs:
    def __init__(self, helper: Any):
        self.helper = helper
        self.last: tuple[float, ...] | None = None
        self.until = 0.0

    def update(self, s: Data, now: float, night: bool = False, aborted: bool = False) -> None:
        state = "dark" if stale(s, now) else s["state"]
        if state in ("dark", "fault", "ramp", "hold") or s["outcome"] != "aborted":
            self.until = 0.0
        elif aborted and not s["contactor"] and not s["duty"]:
            self.until = now + 1.5
        if now < self.until:
            state = "abort"
        elif state not in ("fault", "dark"):
            if s["paused"]:
                state = "hold"
            if state == "complete" and s["outcome"] != "finished":
                state = "cooling"
            if state != "idle" and s["short"] and int(now) % 2:
                state = "ramp"
        rgb: tuple[float, ...] = DAY[state]
        if night:
            rgb = (0.25, 0.0, 0.0) if state == "fault" else tuple(v * 0.15 for v in rgb)
        if rgb != self.last:
            self.helper._set_color(None, (*rgb, 0.0))
            self.helper._check_transmit()
            self.last = rgb
