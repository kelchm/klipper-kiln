"""128x64 views over immutable contract snapshots. No clock or hardware access."""

from .bitmap import Bitmap, fit, width
from .menu import (
    CHANGES,
    CONFIRM,
    Data,
    Model,
    Programs,
    choices,
    fahrenheit,
    fault_id,
    program,
    reading,
    segment,
    stale,
)

FAULTS = {
    "no_reading": "No thermocouple signal",
    "jumped": "Temperature jumped",
    "frozen": "Reading frozen",
    "too_hot": "Kiln too hot",
    "over_setpoint": "Above setpoint",
    "not_heating": "Not heating",
    "not_cooling": "Not cooling",
    "heatsink": "Heatsink too hot",
    "run_time": "Time limit reached",
    "internal": "Controller error",
}
Row = tuple[str, str]


def temp(c: float | None) -> str:
    return "—" if c is None else f"{fahrenheit(c)}°F"


def duration(seconds: int) -> str:
    h, seconds = divmod(seconds, 3600)
    m, s = divmod(seconds, 60)
    if h:
        return f"{h}h {m:02}m"
    return f"{m}m {s:02}s" if s else f"{m} min"


def name(p: Data) -> str:
    prefix = f"▲{p['cone']} " if p["cone"] else ""
    return prefix + str(p["name"] or "Kiln")


def labels(programs: Programs) -> dict[str, str]:
    # Reserve duration space. Number ambiguous visible names in stable ID order.
    result = {p["id"]: fit(name(p), 80) for p in programs}
    if len(set(result.values())) < len(result):
        for i, key in enumerate(sorted(result), 1):
            suffix = f" #{i}"
            result[key] = fit(result[key], 80 - width(suffix) - 1) + suffix
    return result


def schedule(b: Bitmap, s: Data, plot: bool) -> str:
    """The schedule is in nominal seconds. Split it at credited progress."""
    start = s["start_segment"]
    t = 0.0
    c = s["start_c"]
    points = [(t, c)]
    cursor = (t, c)
    for i, step in enumerate(s["plan"][start - 1 :], start):
        target, hold = step["target_c"], step["hold_s"]
        if i == s["segment"] and i > start and s["segment_start_c"] is not None:
            # A skip can start this ramp well short of the previous target.
            c = s["segment_start_c"]
            if c != points[-1][1]:
                points.append((t, c))
        ramp = 3600 * abs(target - c) / (step["rate_c_per_h"] or 200)
        if i == s["segment"]:
            if s["state"] == "hold":
                cursor = (t + ramp + hold - s["hold_left_s"], target)
            else:
                f = (s["setpoint_c"] - c) / (target - c) if target != c else 0
                f = min(1, max(0, f))
                cursor = (t + f * ramp, c + f * (target - c))
        t += ramp
        points.append((t, target))
        if hold:
            t += hold
            points.append((t, target))
        c = target
    low = min(p[1] for p in points)
    high = max(p[1] for p in points)
    remaining = t - cursor[0]
    eta = f"~{round(remaining / 3600)}h" if remaining >= 3600 else f"~{round(remaining / 60)}m"
    if not plot or not t or high == low:
        return eta

    def xy(p: tuple[float, float]) -> tuple[int, int]:
        return 2 + round(123 * p[0] / t), 62 - round(10 * (p[1] - low) / (high - low))

    points.append(cursor)
    b.plot([xy(p) for p in sorted(points, key=lambda p: p[0])], xy(cursor))
    return eta


class Screen(Bitmap):
    def pair(
        self, y: int, left: str, right: str = "", inverse: bool = False, x: int = 2, end: int = 126
    ) -> None:
        limit = end - x - width(right) - (4 if right else 0)
        self.text(x, y, fit(left, limit), inverse=inverse)
        self.text(end, y, right, align="right", inverse=inverse)

    def head(self, left: str, right: str = "", warn: bool = False) -> None:
        if warn:
            self.rect(0, 0, 128, 12)
        else:
            self.line(0, 11, 127, 11)
        self.pair(2, left, right, warn, end=116)
        if self.blink:
            self.rect(122, 2, 3, 7, not warn)
        else:
            self.rect(120, 4, 7, 3, not warn)

    def center(self, y: int, s: str, inverse: bool = False) -> None:
        self.text(64, y, fit(s, 126), align="center", inverse=inverse)

    def strip(self, s: str) -> None:
        self.rect(0, 52, 128, 12)
        self.center(54, s, True)

    def card(
        self, left: str, right: str, title: str, detail: str, footer: str, warn: bool = False
    ) -> None:
        self.head(left, right, warn)
        self.large(title)
        self.center(42, detail)
        self.strip(footer)

    def form(self, left: str, right: str, rows: list[Row], footer: str, warn: bool = False) -> None:
        self.head(left, right, warn)
        for i, (label, value) in enumerate(rows):
            self.pair(16 + 12 * i, label, value)
        self.strip(footer)

    def listing(self, rows: list[Row], top: int = 0, selected: int = -1) -> None:
        for i, (label, value) in enumerate(rows[top : top + 5]):
            y = i * 13
            active = top + i == selected
            if active:
                self.rect(0, y, 128, 12)
            self.pair(y + 2, label, value, active)

    def firing(self, s: Data, c: float | None, layout: str) -> None:
        sp = s["setpoint_c"]
        gap = (sp - c) * 1.8 if c is not None else None
        hold = s["state"] == "hold"
        lag = not hold and gap is not None and abs(gap) > 100
        level = s["levelled_off_c"] is not None
        target = temp(segment(s)["target_c"])
        clock = duration(s["hold_left_s"])
        if hold:
            phase = "Hold waits" if s["waiting"] else "Hold"
            detail = clock
        elif s["waiting"]:
            phase = "Waiting"
            detail = (
                "—" if gap is None else f"{round(abs(gap))}°F " + ("low" if gap > 0 else "high")
            )
        else:
            phase, detail = ("Cool ↓" if s["cooling_ramp"] else "Ramp ↑"), target
        if level:
            phase = "Levelled off"
            detail = "<" + target
        warn = s["waiting"] or level or lag or s["heatsink_warn"] or c is None
        compact = layout == "compact"
        secondary = schedule(self, s, not compact)
        if s["paused"]:
            phase, detail = "PAUSED", "Auto " + duration(s["pause_left_s"])
            secondary = "Heat on"
            warn = True
        if c is None and not s["paused"]:
            secondary = "No data"
        elif s["waiting"] and not s["paused"]:
            secondary = "Timer off" if hold else "ETA —"
        if level:
            secondary = clock
        if s["heatsink_warn"]:
            secondary = "Sink " + temp(s["heatsink_c"])
        if compact:
            heading = name(s)
            if s["heatsink_warn"]:
                heading = "! " + secondary
            if level and not s["paused"]:
                if not s["heatsink_warn"]:
                    heading = "Hold " + clock
            elif hold and not s["paused"]:
                phase = ("Wait " if s["waiting"] else "Hold ") + clock
                detail = temp(sp)
            elif not s["waiting"] and not s["paused"]:
                phase += " " + target
                detail = secondary if not s["heatsink_warn"] else ""
            self.head(heading, self.step, warn)
            self.large(temp(c), top=18, giant=True)
            y = 54
            if warn:
                self.rect(0, 51, 128, 13)
        else:
            self.head("PAUSED" if s["paused"] else name(s), self.step, warn)
            self.large("—" if c is None else str(fahrenheit(c)), 72)
            self.text(127, 16, "Set " + temp(sp), align="right")
            self.text(127, 29, secondary, align="right")
            if level and s["heatsink_warn"]:
                self.rect(0, 51, 128, 13, False)
                self.pair(54, "Hold left", clock)
            y = 42
        inverse = compact and warn
        self.disc(1, y, s["duty"] > 0, not inverse)
        self.pair(y, phase, detail, inverse, x=12, end=113 if lag else 127)
        if lag:
            self.rect(116, y - 2, 12, 11, self.blink)
            self.text(122, y, "!!", align="center", inverse=self.blink)

    def status(self, s: Data, m: Model, c: float | None, layout: str, flash: bool) -> None:
        actual = temp(c)
        state = s["state"]
        if s["fault"]:
            muted = m.muted == fault_id(s)
            self.card(
                "Now " + actual,
                "Muted" if muted else "Heat off",
                "FAULT",
                self.cause,
                "Click to review" if muted else "Click to silence",
                True,
            )
        elif (old := s["interrupted"]) and m.page == 0:
            self.card(
                name(old),
                f"Step {old['segment']}",
                "STOPPED",
                "Heat off   Now " + actual,
                "Click for options",
                True,
            )
        elif flash and s["outcome"] == "aborted":
            self.card(name(s), self.step, "ABORTED", "Heat off", "Now " + actual, True)
        elif m.page == 2:
            self.diagnostics(s, c, 0)
        elif m.page == 1 and state not in ("ramp", "hold"):
            rows = [("Now", actual)]
            if s["peak_c"] is not None:
                rows.append(("Peak", temp(s["peak_c"])))
            rows.append(("Elapsed", duration((old or s)["elapsed_s"])))
            self.form(name(old or s), "Stopped" if old else state.title(), rows, "Heat off")
        elif state in ("ramp", "hold"):
            self.firing(s, c, layout)
        elif state == "idle":
            self.card(
                "Ready" if c is not None else "No reading",
                "Heat off",
                actual,
                "Turn for details",
                self.picker,
            )
        else:
            short = s["short"]
            detail = "Peak " + temp(s["peak_c"])
            if short:
                miss = short[-1]
                detail = temp(miss["reached_c"]) + " of " + temp(miss["wanted_c"])
            if state == "complete" and s["outcome"] == "finished":
                self.card(
                    "! Shortfall" if short else name(s),
                    "Now " + actual,
                    "COMPLETE",
                    detail,
                    "Click for options",
                    bool(short),
                )
            else:
                title = {"aborted": "Aborted", "fault": "Stopped"}.get(s["outcome"], name(s))
                self.card(
                    "! Shortfall" if short and s["outcome"] == "finished" else title,
                    "Heat off",
                    actual,
                    "Cooling to " + temp(s["cool_to_c"]),
                    detail if short else self.picker,
                    bool(short) or s["outcome"] != "finished",
                )

    def lists(self, m: Model, s: Data, programs: Programs, items: list[str]) -> None:
        options = {k: (v, ">") for k, v in CHANGES.items()}
        options.update(
            {
                "back": ("Back", "<"),
                "manual_target": ("Manual hold", ">"),
                "acknowledge": ("Acknowledge", ">"),
                "programs": ("Programs", ">"),
                "night": ("Brightness", "Night" if m.night else "Day"),
                "chimes": ("Chimes", "On" if m.chimes else "Off"),
                "diagnostics": ("Diagnostics", ">"),
            }
        )
        if m.view == "programs":
            titles = labels(programs)
            for p in programs:
                t = p["nominal_s"]
                eta = f"~{round(t / 3600)}h" if t >= 3600 else f"~{round(t / 60)}m"
                options["p:" + p["id"]] = (titles[p["id"]], eta)
        if m.view == "changes":
            options["adjust_target"] = ("Change target", temp(segment(s)["target_c"]))
            options["adjust_hold"] = ("Change hold", "+/- min")
        self.listing([options[k] for k in items], m.top, items.index(m.selected))

    def diagnostics(self, s: Data, c: float | None, page: int) -> None:
        sp = s["setpoint_c"]
        gap = "—" if sp is None or c is None else f"{round((c - sp) * 1.8):+}°F"
        if page:
            sensor = s["sensor"]
            self.listing(
                [
                    ("Sensor", str(sensor["bad_readings"]) + " bad"),
                    (sensor["problem"] or "OK", ""),
                    ("Rewrites", str(sensor["rewrites"])),
                    ("Record", "Error" if s["record"]["error"] else "OK"),
                    (s["record"]["error"] or "Click to return", ""),
                ]
            )
        else:
            sensor = s["sensor"]
            issue = sensor["problem"] or f"{sensor['bad_readings']} bad"
            if issue == "thermocouple open":
                issue = "TC open"
            rows = [
                ("Chamber", temp(c)),
                ("Heatsink", temp(s["heatsink_c"])),
                ("Set " + temp(sp), gap),
                (f"SSR {round(s['duty'] * 100)}%", "Coil on" if s["contactor"] else "Coil off"),
                ("Paused" if s["paused"] else s["state"].title(), duration(s["elapsed_s"])),
                (issue, "Log error" if s["record"]["error"] else "Log OK"),
            ]
            for i, (label, value) in enumerate(rows):
                self.pair(1 + i * 10, label, value)

    def review(self, m: Model, s: Data, programs: Programs, actual: str) -> None:
        view = m.view
        armed = m.armed_at is not None
        footer = ("Release to " if armed else "Hold to ") + CONFIRM.get(view, "")
        if view in ("segment", "start"):
            p = program(m, programs)
            assert p is not None
            step = f"{m.step}/{p['segments']}"
            skip = "Skip 1-" + str(m.step - 1) if m.step > 2 else "Skip 1"
            plan = p.get("plan")
            target = temp(plan[m.step - 1]["target_c"]) if plan else "—"
            rows = [
                ("First target", target),
                ("Peak", temp(p["peak_c"])),
                (skip if m.step > 1 else "Turn: step", "Now " + actual),
            ]
            if armed and m.step == 1:
                rows[-1] = ("Turn to cancel", "")
            if view == "segment":
                footer = "Click to review"
            self.form(labels(programs)[m.program], step, rows, footer, m.step > 1 or armed)
        elif view == "manual_target":
            self.card(
                "Manual hold", "1/2", f"{m.target_f}°F", "Turn to set target", "Click for time"
            )
        elif view == "manual_time":
            self.card(
                "Manual hold",
                "2/2",
                f"{m.seconds // 3600}:{m.seconds // 60 % 60:02}:{m.seconds % 60:02}",
                f"At {m.target_f}°F   h:m:s",
                "Click to review",
            )
        elif view == "manual":
            self.form(
                "Manual hold",
                "",
                [("Chamber", actual), ("Target", f"{m.target_f}°F"), ("Hold", duration(m.seconds))],
                footer,
                armed,
            )
        elif view == "clear_fault":
            self.form(
                "Clear fault?",
                "Heat off",
                [
                    (self.cause, ""),
                    ("Now", actual),
                    (s["sensor"]["problem"] or "Check kiln first", ""),
                ],
                footer,
                True,
            )
        elif view == "adjust_target":
            self.card(
                "Change target",
                self.step,
                f"{m.target_f}°F",
                "Was " + temp(segment(s)["target_c"]),
                "Click to apply",
            )
        elif view == "adjust_hold":
            left = s["hold_left_s"]
            unit = "sec" if m.seconds % 60 else "min"
            value = m.seconds if m.seconds % 60 else m.seconds // 60
            self.card(
                "Hold " + unit,
                self.step,
                f"{value:+}",
                duration(left) + " → " + duration(max(0, left + m.seconds)),
                "Click to apply",
            )
        elif view == "skip":
            i = s["segment"]
            rows = [("Now", actual)]
            if i < len(s["plan"]):
                step_data = s["plan"][i]
                rows.extend(
                    [
                        ("Next target", temp(step_data["target_c"])),
                        ("Next hold", duration(step_data["hold_s"])),
                    ]
                )
            else:
                rows.append(("Last step", "Heat off"))
            self.form(f"Skip step {i}?", self.step, rows, footer, True)
        elif view == "pause":
            self.form(
                "Pause firing?",
                self.step,
                [
                    ("Heat", "Stays on"),
                    ("Step clock", "Stops"),
                    ("Auto resume", duration(s["limits"]["pause_max_s"])),
                ],
                "Click to pause",
            )
        elif view == "abort":
            self.form(
                "Abort firing?",
                self.step,
                [(name(s), actual), ("Heat", "Will stop"), ("Resume", "No")],
                footer,
                True,
            )
        elif view == "save_changes":
            self.form(
                "Save changes?",
                "",
                [(name(s), ""), ("Update program file", ""), ("For future firings", "")],
                "Click to save",
                True,
            )

    def render(
        self,
        s: Data,
        now: float,
        m: Model | None = None,
        programs: Programs = (),
        *,
        layout: str | None = None,
        flash: bool = False,
    ) -> None:
        m = m or Model()
        self.clear()
        self.blink = bool(int(now) % 2)
        if stale(s, now):
            self.card("No fresh data", "", "OFFLINE", "Check the kiln", "Use front stop", True)
            return
        c = reading(s, now)
        self.step = f"{s['segment']}/{len(s['plan'])}" if s["segment"] else ""
        self.picker = (
            "Click for programs" if {"start", "manual"}.intersection(s["actions"]) else "—"
        )
        fault = s["fault"]
        self.cause = FAULTS.get(fault["code"], fault["text"]) if fault else ""
        if m.view == "status" or (
            fault and m.view not in ("clear_fault", "diagnostics", "message")
        ):
            self.status(s, m, c, layout or ("full" if m.page == 1 else "compact"), flash)
        elif m.view == "message":
            lines = []
            text = m.message
            for _ in range(3):
                if width(text) <= 124:
                    lines.append((text, ""))
                    break
                line = fit(text, 124).removesuffix("…")
                index = line.rfind(" ")
                if index > 0:
                    line = line[:index]
                lines.append((line, ""))
                text = text[len(line) :].lstrip()
            self.form("Command result", "", lines, "Click for status", True)
        elif m.view == "diagnostics":
            self.diagnostics(s, c, m.top)
        elif items := choices(m.view, s, programs):
            self.lists(m, s, programs, items)
        else:
            self.review(m, s, programs, temp(c))
