"""Pure knob reducer. Times are Klipper monotonic seconds, including packet receive times."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

Data = dict[str, Any]
Programs = Sequence[Data]
Intent = tuple[str, Data]
Event = Literal["tick", "down", "up", "cw", "ccw", "front"]
Version = tuple[str, int]
CONFIRM = {
    "start": "start",
    "manual": "start",
    "abort": "abort",
    "clear_fault": "clear",
    "skip": "skip",
}
CHANGES = {
    "adjust_hold": "Change hold",
    "adjust_target": "Change target",
    "pause": "Pause",
    "resume": "Resume",
    "skip": "Skip step",
    "abort": "Abort firing",
    "save_changes": "Save to program",
}
MANUAL = ("manual_target", "manual_time", "manual")


def fahrenheit(c: float) -> int:
    return round(c * 9 / 5 + 32)


def celsius(f: int) -> float:
    return round((f - 32) * 5 / 9, 2)


def stale(s: Data, now: float) -> bool:
    return not s or now - s["tick_mono_s"] > 3


def reading(s: Data, now: float) -> float | None:
    if stale(s, now):
        return None
    sensor = s["sensor"]
    age = sensor["age_s"]
    if sensor["valid"] and age is not None and age + (now - s["tick_mono_s"]) <= 3:
        value: float | None = s["temp_c"]
        return value
    return None


def fault_id(s: Data) -> Version | None:
    if not s.get("fault"):
        return None
    for event in reversed(s["events"]):
        if event["event"] == "faulted":
            return s["boot_id"], event["change"]
    return s["boot_id"], s["change"]


def segment(s: Data) -> Data:
    step: Data = s["plan"][s["segment"] - 1]
    return step


@dataclass(frozen=True)
class Model:
    view: str = "status"
    page: int = 0
    version: Version | None = None
    muted: Version | None = None
    night: bool = False
    chimes: bool = True
    selected: str = ""
    top: int = 0
    program: str = ""
    rev: int = 0
    digest: str = ""
    step: int = 1
    target_f: int = 0
    seconds: int = 0
    down: float | None = None
    armed_at: float | None = None
    last_input: float = 0
    direction: int = 0
    interval: float = 0
    message: str = ""

    def home(self) -> "Model":
        return Model(
            page=self.page,
            version=self.version,
            muted=self.muted,
            night=self.night,
            chimes=self.chimes,
        )

    def open(self, view: str) -> "Model":
        return replace(self, view=view, down=None, armed_at=None, direction=0, interval=0)


def choices(view: str, s: Data, programs: Programs) -> list[str]:
    actions = s["actions"]
    if view == "programs":
        items = ["p:" + p["id"] for p in programs] if "start" in actions else []
        if "manual" in actions:
            items.append("manual_target")
        if "save_changes" in actions:
            items.append("save_changes")
    elif view == "result":
        items = ["acknowledge"] if "acknowledge" in actions else []
        if "start" in actions or "manual" in actions:
            items.append("programs")
        if "save_changes" in actions:
            items.append("save_changes")
    elif view == "changes":
        items = [k for k in CHANGES if k in actions]
    elif view == "settings":
        items = ["night", "chimes", "diagnostics"]
    else:
        return []
    return [*items, "back"]


def select(m: Model, items: list[str], index: int) -> Model:
    index = min(len(items) - 1, max(0, index))
    top = max(0, min(len(items) - 5, index, max(m.top, index - 4)))
    return replace(m, selected=items[index], top=top)


def program(m: Model, programs: Programs) -> Data | None:
    return next((p for p in programs if p["id"] == m.program), None)


def _turn(m: Model, s: Data, programs: Programs, direction: int, dt: float) -> Model:
    items = choices(m.view, s, programs)
    if items:
        return select(m, items, items.index(m.selected) + direction)
    if m.view == "status":
        return m if s["fault"] else replace(m, page=(m.page + direction) % 3)
    if m.view == "diagnostics":
        return replace(m, top=min(1, max(0, m.top + direction)))
    if m.view in ("start", "segment"):
        p = program(m, programs)
        assert p is not None
        return replace(m.open("segment"), step=min(p["segments"], max(1, m.step + direction)))

    # Require two successive short intervals in the same direction.
    interval = dt if direction == m.direction and dt > 0 else 0
    fast = 0 < interval < 0.1 and 0 < m.interval < 0.1
    m = replace(m, direction=direction, interval=interval)
    limits = s["limits"]
    if m.view in ("manual_time", "adjust_hold"):
        low, high = 1, limits["max_hold_s"]
        if m.view == "adjust_hold":
            low = -segment(s)["hold_s"]
            high += low
        delta = direction * (300 if fast else 60)
        return replace(m, seconds=max(low, min(high, m.seconds + delta)))
    if m.view in ("manual_target", "adjust_target"):
        lo, hi = (limits["min_target_c"], limits["max_target_c"])
        scale = 10 if fast else 1
        if m.view == "adjust_target":
            lo, hi = s["target_range_c"]
        elif fast and max(interval, m.interval) < 0.04:
            scale = 50
        # An endpoint rounded outward to whole °F can be outside the core's range.
        first, last = fahrenheit(lo), fahrenheit(hi)
        first += int(celsius(first) < lo)
        last -= int(celsius(last) > hi)
        if first <= last:
            return replace(m, target_f=max(first, min(last, m.target_f + direction * scale)))
    return m


def _click(m: Model, s: Data, programs: Programs, now: float) -> tuple[Model, Intent | None]:
    view = m.view

    def send(name: str, **params: Any) -> tuple[Model, Intent | None]:
        if name not in s["actions"]:
            return m.home(), None
        if name != "abort":
            params["expect_change"] = s["change"]
        return m.home(), (name, params)

    def listing(name: str, selected: str = "") -> Model:
        items = choices(name, s, programs)
        return select(
            replace(m.open(name), top=0), items, items.index(selected) if selected in items else 0
        )

    if view == "status":
        if s["fault"]:
            if m.muted != fault_id(s):
                return replace(m, muted=fault_id(s)), None
            if "clear_fault" in s["actions"]:
                return m.open("clear_fault"), None
            return m, None
        if s["state"] in ("hold", "ramp"):
            return listing("changes"), None
        if "acknowledge" in s["actions"]:
            return listing("result"), None
        return listing("programs", "p:" + str(s["program"])), None

    if choices(view, s, programs):
        key = m.selected
        if key == "back":
            return m.home(), None
        if key == "programs":
            return listing(key, "p:" + str(s["program"])), None
        if key.startswith("p:"):
            p = next(p for p in programs if p["id"] == key[2:])
            return replace(
                m.open("start"), program=p["id"], rev=p["rev"], digest=p["digest"], step=1
            ), None
        if key == "manual_target":
            temp = reading(s, now)
            if temp is None:
                return m.home(), None
            limits = s["limits"]
            f = fahrenheit(max(limits["min_target_c"], min(temp, limits["max_target_c"])))
            return replace(m.open(key), target_f=f, seconds=limits["manual_hold_s"]), None
        if key == "adjust_target":
            return replace(m.open(key), target_f=fahrenheit(segment(s)["target_c"])), None
        if key in ("acknowledge", "resume"):
            return send(key)
        if key == "night":
            return replace(m, night=not m.night), None
        if key == "chimes":
            return replace(m, chimes=not m.chimes), None
        return replace(m.open(key), top=0, seconds=0), None

    if view == "segment":
        return m.open("start"), None
    if view == "manual_target":
        return m.open("manual_time"), None
    if view == "manual_time":
        return m.open("manual"), None
    if view == "start":
        return send("start", program=m.program, segment=m.step, rev=m.rev, digest=m.digest)
    if view == "manual":
        return send("manual", target_c=celsius(m.target_f), hold_s=m.seconds)
    if view == "adjust_hold" and m.seconds:
        return send(view, delta_s=m.seconds)
    if view == "adjust_target":
        old = segment(s)["target_c"]
        if m.target_f != fahrenheit(old):
            return send(view, delta_c=round(celsius(m.target_f) - old, 2))
    if view in ("pause", "skip", "abort", "clear_fault", "save_changes"):
        return send(view)
    return m.home(), None


def reduce(
    m: Model,
    s: Data,
    programs: Programs,
    event: Event,
    now: float,
    *,
    received: float | None = None,
) -> tuple[Model, Intent | None]:
    """Only a tick while down arms a confirmation. Never infer arming from release."""
    at = now if received is None else received
    if stale(s, now) or event == "front":
        return m.home(), None
    version = (s["boot_id"], s["change"])
    if m.version != version:
        changed = m.version is not None
        if m.version and m.version[0] != version[0]:
            m = Model()
        muted = m.muted if m.muted == fault_id(s) else None
        # A command can advance change before its error reaches the screen.
        if m.view != "message" or s["fault"]:
            m = m.home()
        m = replace(m, version=version, muted=muted)
        if changed and m.view != "message":
            return m, None
    if m.view != "status" and now - m.last_input >= 30:
        return m.home(), None
    if m.view in ("start", "segment"):
        p = program(m, programs)
        if not p or (m.rev, m.digest) != (p["rev"], p["digest"]):
            return replace(
                m.home(), view="message", message="Program changed", last_input=now
            ), None
    if m.view in (*MANUAL, "start", "segment"):
        action = "manual" if m.view in MANUAL else "start"
        if action not in s["actions"] or reading(s, now) is None:
            return m.home(), None
    items = choices(m.view, s, programs)
    if items:
        if m.selected not in items:
            return m.home(), None
        m = select(m, items, items.index(m.selected))
    if m.down is not None and (now > m.down + 3 or event in ("cw", "ccw")):
        return m.home(), None
    if event == "tick":
        if m.view in CONFIRM and m.down is not None and now >= m.down + 0.8 and m.armed_at is None:
            m = replace(m, armed_at=now)
        return m, None
    if at < m.last_input:
        return m.home(), None
    dt = at - m.last_input
    m = replace(m, last_input=at)
    if event in ("cw", "ccw"):
        return _turn(m, s, programs, 1 if event == "cw" else -1, dt), None
    if event == "down":
        return replace(m, down=at, direction=0), None
    if m.down is None:
        return m, None
    long = at >= m.down + 0.8
    if m.view in CONFIRM:
        if m.armed_at is None or at < m.armed_at or not long:
            return m.home(), None
    elif long:
        if m.view == "status" and not s["fault"]:
            return select(m.open("settings"), choices("settings", s, programs), 0), None
        return m.home(), None
    return _click(replace(m, down=None, armed_at=None), s, programs, now)
