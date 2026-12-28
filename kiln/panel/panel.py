"""Klipper boundary. Construct KilnPanel(config, controller) before klippy:ready.

The controller supplies get_status(eventtime), command(name, params) returning
contract replies, and abort(reason="panel"). Check panel.front_down in the common
start/manual path and call panel.notify() after publishing events. The LCD config
has spi_bus, cs_pin, a0_pin, rst_pin and contrast as on the existing display.
Keep the three-pixel neopixel section with initial RGB zero. No other PF1 owner.
"""

import logging
from dataclasses import replace
from importlib import import_module
from typing import Any

from .buzzer import NOTES, Buzzer
from .leds import LEDs
from .menu import CONFIRM, Data, Event, Model, Version, choices, fault_id, reduce, select, stale
from .screens import Screen

CUES = {
    "started": "start",
    "segment_started": "chirp",
    "cool_enough": "complete",
    "aborted": "abort",
}


class KilnPanel:
    def __init__(self, config: Any, controller: Any, *, lcd: Any = None, pwm: Any = None):
        printer = config.get_printer()
        self.reactor = printer.get_reactor()
        self.controller = controller
        if lcd is None:
            lcd = import_module("extras.display.uc1701").UC1701(config)
        self.lcd = lcd
        self.screen = Screen(lcd.vram)
        pin = printer.lookup_object("pins").lookup_pin("menu:PF1", can_invert=True)
        if pwm is None:
            pwm = import_module("extras.pwm_cycle_time").MCU_pwm_cycle(pin, 0.001, 0.0, 0.0)
        self.buzzer = Buzzer(pin["chip"], pwm)
        self.leds = LEDs(printer.load_object(config, "neopixel fysetc_mini12864").led_helper)
        self.model = Model()
        self.programs: list[Data] = []
        self.seen: Version | None = None
        self.ready = False
        self.front_down = False
        self.enabled_at = float("inf")
        self.visible_at = float("inf")
        self.last_draw = -1.0
        self.lcd_initialized = False
        self.failed = False
        self.sound_failed = False
        self.led_failed = False
        self.paint_timer = self.reactor.register_timer(self._paint)
        self.sound_timer = self.reactor.register_timer(self._play)
        buttons = printer.load_object(config, "buttons")
        buttons.register_rotary_encoder(
            "^menu:PA1",
            "^menu:PA0",
            lambda t: self._input("cw", t),
            lambda t: self._input("ccw", t),
            4,
        )
        buttons.register_buttons(["^!menu:PB1"], lambda t, v: self._input("down" if v else "up", t))
        buttons.register_buttons(["^!menu:PF0"], self._front)
        printer.register_event_handler("klippy:ready", self._ready)
        printer.register_event_handler("klippy:shutdown", self._shutdown)

    def _ready(self) -> None:
        now: float = self.reactor.monotonic()
        self.ready = True
        self.enabled_at = now + 0.5
        self.buzzer.ready(now)
        try:
            self.lcd.init()
            self.lcd_initialized = True
        except Exception:
            logging.exception("Kiln display initialization failed")
            self.failed = True
        self.notify()

    def _shutdown(self) -> None:
        self.ready = False
        for timer in (self.paint_timer, self.sound_timer):
            self.reactor.update_timer(timer, self.reactor.NEVER)

    def notify(self) -> None:
        """Invalidate immediately without ever rendering in the controller's tick."""
        if self.ready:
            self.reactor.update_timer(self.paint_timer, self.reactor.NOW)

    def _front(self, received: float, value: int) -> None:
        if self.front_down == bool(value):
            return
        self.front_down = bool(value)
        if self.front_down and self.ready:
            self.model = self.model.home()
            try:
                self.controller.abort(reason="panel")
            except Exception:
                logging.exception("No reply to panel stop")
                self._message("Stop unknown")
            self.notify()

    def _message(self, text: str) -> None:
        self.model = replace(
            self.model.home(), view="message", message=text, last_input=self.reactor.monotonic()
        )

    def _command(self, name: str, params: Data) -> Data | None:
        result: Data | None = self.controller.command(name, params)
        if not result:
            self._message("Result unknown")
        elif not result["ok"]:
            self._message(result["error"]["text"])
        else:
            return result
        return None

    def _library(self, s: Data) -> None:
        # Read only on navigation, never during a periodic repaint or tick.
        if self.model.view == "programs":
            self.programs = []
            if "start" in s["actions"]:
                reply = self._command("programs", {})
                if reply is None:
                    return
                self.programs = reply["programs"]
            items = choices("programs", s, self.programs)
            key = "p:" + str(s["program"])
            self.model = select(self.model, items, items.index(key) if key in items else 0)
        elif self.model.view == "start":
            m = self.model
            reply = self._command("program_get", {"id": m.program})
            if reply is None or self.model != m:
                return
            p = reply["program"]
            if (p["id"], p["rev"], reply["digest"]) != (m.program, m.rev, m.digest):
                self._message("Program changed")
                return
            self.programs = [
                dict(row, plan=p["segments"]) if row["id"] == m.program else row
                for row in self.programs
            ]

    def _input(self, event: Event, received: float) -> None:
        if not self.ready or self.failed or self.front_down or received < self.enabled_at:
            return
        if event == "down" and received < self.visible_at:
            return
        now: float = self.reactor.monotonic()
        try:
            s = self.controller.get_status(now)
            old = self.model
            self.model, intent = reduce(old, s, self.programs, event, now, received=received)
            if self.model.version != old.version:
                self.notify()
            if self.model.view != old.view:
                self.visible_at = float("inf")
                self._library(s)
            if old.muted != self.model.muted:
                self.buzzer.update(now, None)
            if intent:
                if intent[0] == "abort":
                    self.controller.abort(reason="panel")
                else:
                    self._command(*intent)
                self.notify()
                return
        except Exception:
            logging.exception("Kiln panel input failed")
            self._message("Result unknown")
        # Do not postpone a pending fault/abort notification.
        self.reactor.update_timer(
            self.paint_timer, min(self.paint_timer.waketime, max(now, self.last_draw + 0.1))
        )

    def _play(self, eventtime: float) -> float:
        if self.ready and not self.sound_failed:
            try:
                return self.buzzer.play(self.reactor.monotonic())
            except Exception:
                # After an incomplete pair of writes the queue state is unknown.
                self.sound_failed = True
                logging.exception("Kiln buzzer failed")
        return float(self.reactor.NEVER)

    def _feedback(self, s: Data, now: float) -> None:
        cue = ""
        if s:
            if self.seen and self.seen[0] == s["boot_id"] and not stale(s, now):
                cues = {CUES.get(e["event"]) for e in s["events"] if e["change"] > self.seen[1]}
                cue = next((key for key in reversed(NOTES) if key in cues), "")
            self.seen = s["boot_id"], s["change"]
        alarm = fault_id(s)
        self.buzzer.update(
            now, None if alarm == self.model.muted else alarm, cue, self.model.chimes
        )
        self.reactor.update_timer(self.sound_timer, self.reactor.NOW)
        try:
            self.leds.update(s, now, self.model.night, cue == "abort")
            self.led_failed = False
        except Exception:
            if not self.led_failed:
                logging.exception("Kiln LED update failed")
            self.led_failed = True

    def _paint(self, eventtime: float) -> float:
        if not self.ready:
            return float(self.reactor.NEVER)
        now: float = self.reactor.monotonic()
        self.last_draw = now
        try:
            s = self.controller.get_status(now)
            was_armed = self.model.armed_at is not None
            self.model, _ = reduce(self.model, s, self.programs, "tick", now)
            self._feedback(s, now)
            if not self.lcd_initialized:
                return now + 1.0
            self.screen.render(s, now, self.model, self.programs, flash=now < self.leds.until)
            self.lcd.flush()
            if not was_armed and self.model.armed_at is not None:
                self.model = replace(self.model, armed_at=self.reactor.monotonic())
            if self.visible_at == float("inf"):
                self.visible_at = self.reactor.monotonic()
            self.failed = False
        except Exception:
            if not self.failed:
                logging.exception("Kiln panel redraw failed")
            self.failed = True
            self.model = self.model.home()
            # Never flush a partially drawn frame. Stop is independent of this path.
            try:
                self.screen.clear()
                self.screen.blink = bool(int(now) % 2)
                self.screen.card(
                    "Panel error", "", "OFFLINE", "Check the kiln", "Use front stop", True
                )
                self.lcd.flush()
            except Exception:
                self.screen.clear()
            return now + 1.0
        wake = now + 1.0
        if s and not stale(s, now):
            # Stop showing a cached reading or state at its own age boundary.
            expiry = s["tick_mono_s"] + 3.001
            wake = min(wake, expiry)
            age = s["sensor"]["age_s"]
            if age is not None and now < expiry - age:
                wake = min(wake, expiry - age)
        m = self.model
        if m.down is not None and m.view in CONFIRM:
            wake = min(wake, m.down + (0.8 if m.armed_at is None else 3.001))
        if m.view != "status":
            wake = min(wake, m.last_input + 30)
        if now < self.leds.until:
            wake = min(wake, self.leds.until)
        return wake
