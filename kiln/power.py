"""The contactor and the heater target. Nothing else in Klipper may set either.

Heat waits until the contactor has settled, and is off before it opens, so its contacts never
switch the load. Only a fault opens it at once. Once opening has begun it always finishes.
"""

import logging
from collections.abc import Callable
from typing import Any

DEADMAN_S = 5.0  # the Expander opens the contactor by itself if it isn't refreshed for this long
SETTLE_S = 1.0  # between the contactor closing and heat, and between heat off and it opening
# The SSR itself waits for the mains to cross zero, and the board may be a little late
OFF_FIRST_S = SETTLE_S + 0.05
MIN_OPEN_S = 2.0
LEAD_S = 0.1  # commands are sent this far ahead
# Klipper holds a command back until the time of the one before it. Closer together than this, the
# second could reach the board too late, and the board would shut down
GAP_S = 0.1


class Power:
    def __init__(self, printer: Any, heater: Any, pin: str, turned_off: Callable[[], None]) -> None:
        """`turned_off` is called when something else in Klipper turns the heater off"""
        self.printer, self.heater, self.turned_off = printer, heater, turned_off
        self.reactor = printer.get_reactor()
        self.changed: Callable[[], None] = lambda: None  # the contactor moved
        self._set_heater, heater.set_temp = heater.set_temp, self._from_outside
        self._set_ssr, heater.mcu_pwm.set_pwm = heater.mcu_pwm.set_pwm, self._ssr
        self.ssr_at = 0.0  # print time of the last SSR command. Klipper sends them well ahead
        self.coil = printer.lookup_object("pins").setup_pin("digital_out", pin)
        self.coil.setup_max_duration(DEADMAN_S)
        self.coil.setup_start_value(0, 0)
        self.closed = False
        self.dead = False  # Klipper has shut down, so the boards have let go of everything
        self.opening = False  # waiting for the SSR to have been off for long enough
        self.heat_from = self.close_from = 0.0
        self.target, self.wanted = 0.0, False
        self.sent_for = self.sent_at = 0.0  # print time of the last command, and when it was sent
        self.timer = self.reactor.register_timer(self._due)
        printer.register_event_handler("klippy:ready", self._ready)

    @property
    def duty(self) -> float:
        return float(self.heater.last_pwm_value) if self.closed else 0.0

    def _ready(self) -> None:
        """Klipper opened the contactor as it connected, maybe just now. After a crash the SSR can
        still be on for a moment, from a command that the last klippy sent."""
        self.close_from = self.reactor.monotonic() + LEAD_S + MIN_OPEN_S

    def apply(self, target_c: float, contactor: bool, at_once: bool = False) -> None:
        """What the core wants now. `at_once`: open without waiting for the SSR."""
        now = self.reactor.monotonic()
        self.target, self.wanted = target_c, contactor
        if self.closed and not contactor:
            self.opening = True
        self._step(now, at_once and not contactor)

    def refresh(self) -> None:
        """Once a second, or the Expander opens the contactor"""
        if self.closed and self.reactor.monotonic() - self.sent_at > 0.5:
            self._send()

    def shut_down(self) -> None:
        self.dead, self.closed, self.opening = True, False, False

    def _due(self, eventtime: float) -> float:
        self._step(self.reactor.monotonic())
        return float(self.timer.waketime)  # `_step` may have set it

    def _step(self, now: float, at_once: bool = False) -> None:
        if self.dead:
            return
        before, wake, at = self.closed, self.reactor.NEVER, 0.0
        if self.opening:
            at = self._ssr_off(now) + OFF_FIRST_S
            early = at - LEAD_S - self._print_time(now)
            if at_once or early <= 0:
                self.closed = self.opening = False
                self.close_from = now + LEAD_S + MIN_OPEN_S
            else:
                wake = now + early
        if not self.closed and self.wanted:
            if now >= self.close_from:
                self.closed = True
                self.heat_from = now + LEAD_S + SETTLE_S
            else:
                wake = self.close_from
        if self.closed and not self.opening and now >= self.heat_from:
            self._set_heater(self.target)
        else:
            self._ssr_off(now)
            if self.closed and not self.opening:
                wake = self.heat_from
        self.reactor.update_timer(self.timer, wake)
        if self.closed != before:
            self._send(0.0 if at_once else at)
            try:
                self.changed()
            except Exception:  # only the status. The contactor has its command
                logging.exception("kiln: contactor moved")

    def _print_time(self, now: float) -> float:
        return float(self.coil.get_mcu().estimated_print_time(now))

    def _ssr_off(self, now: float) -> float:
        """Doesn't wait for a reading, as Klipper does. Gives the print time from which it is off"""
        self._set_heater(0.0)
        heater = self.heater
        with heater.lock:
            if heater.last_pwm_value:
                heater.last_pwm_value = 0.0
                self._ssr(max(self._print_time(now) + LEAD_S, self.ssr_at + GAP_S), 0.0)
            return self.ssr_at

    def _ssr(self, print_time: float, value: float) -> None:
        """Every SSR command goes through here, on whichever thread, with the heater's lock held"""
        self.ssr_at = print_time
        self._set_ssr(print_time, value)

    def _send(self, not_before: float = 0.0) -> None:
        self.sent_at = self.reactor.monotonic()
        at = self._print_time(self.sent_at) + LEAD_S
        self.sent_for = max(at, not_before, self.sent_for + GAP_S)
        self.coil.set_digital(self.sent_for, self.closed)

    def _from_outside(self, degrees: float) -> None:
        if degrees:
            raise self.printer.command_error(
                "Only the kiln module sets this heater. Use KILN_START or KILN_MANUAL"
            )
        self.turned_off()
