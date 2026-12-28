"""The contactor and the heater target. Nothing else in Klipper may set either.

Heat waits until the contactor has settled, and is off before it opens, so its contacts never
switch the load. Only a fault opens it at once. Once opening has begun it always finishes.
"""

from collections.abc import Callable
from typing import Any

DEADMAN_S = 5.0  # the Expander opens the contactor by itself if it isn't refreshed for this long
SETTLE_S = 1.0  # between the contactor closing and heat, and between heat off and it opening
MIN_OPEN_S = 2.0
LEAD_S = 0.1  # commands are sent this far ahead
# Klipper holds a command back until the time of the one before it. Closer together than this, the
# second could reach the board too late, and the board would shut down
GAP_S = 0.1
SSR_WAIT_S = 0.6  # two readings


class Power:
    def __init__(self, printer: Any, heater: Any, pin: str, turned_off: Callable[[], None]) -> None:
        """`turned_off` is called when something else in Klipper turns the heater off"""
        self.printer, self.heater, self.turned_off = printer, heater, turned_off
        self.reactor = printer.get_reactor()
        self.changed: Callable[[], None] = lambda: None  # the contactor moved
        self._set_heater, heater.set_temp = heater.set_temp, self._from_outside
        self.coil = printer.lookup_object("pins").setup_pin("digital_out", pin)
        self.coil.setup_max_duration(DEADMAN_S)
        self.coil.setup_start_value(0, 0)
        self.closed = False
        self.dead = False  # Klipper has shut down, so the boards have let go of everything
        self.opening: float | None = None  # since when heat has been off, ready to open
        self.heat_from = self.close_from = 0.0
        self.target, self.wanted = 0.0, False
        self.sent_for = self.sent_at = 0.0  # print time of the last command, and when it was sent
        self.ssr_off_by = 0.0
        self.timer = self.reactor.register_timer(self._due)

    @property
    def duty(self) -> float:
        return float(self.heater.last_pwm_value) if self.closed else 0.0

    def apply(self, target_c: float, contactor: bool, at_once: bool = False) -> None:
        """What the core wants now. `at_once`: open without waiting for the SSR."""
        now = self.reactor.monotonic()
        self.target, self.wanted = target_c, contactor
        if self.closed and not contactor and self.opening is None:
            self.opening = now
        self._step(now, at_once and not contactor)

    def refresh(self) -> None:
        """Once a second, or the Expander opens the contactor"""
        if self.closed and self.reactor.monotonic() - self.sent_at > 0.5:
            self._send()

    def shut_down(self) -> None:
        self.dead, self.closed, self.opening = True, False, None

    def _due(self, eventtime: float) -> float:
        self._step(self.reactor.monotonic())
        return float(self.timer.waketime)  # `_step` may have set it

    def _step(self, now: float, at_once: bool = False) -> None:
        if self.dead:
            return
        before, wake = self.closed, self.reactor.NEVER
        if self.closed and self.opening is not None:
            if at_once or now >= self.opening + SETTLE_S:
                self.closed, self.opening = False, None
                self.close_from = now + LEAD_S + MIN_OPEN_S
            else:
                wake = self.opening + SETTLE_S
        if not self.closed and self.wanted:
            if now >= self.close_from:
                self.closed = True
                self.heat_from = now + LEAD_S + SETTLE_S
            else:
                wake = self.close_from
        heat = self.closed and self.opening is None and now >= self.heat_from
        if self.closed and self.opening is None and not heat:
            wake = self.heat_from
        if heat:
            self.ssr_off_by = now + SSR_WAIT_S
        self._set_heater(self.target if heat else 0.0)
        if not heat and self.heater.last_pwm_value:
            if now >= self.ssr_off_by:
                self._ssr_off(now)
            else:
                wake = min(wake, self.ssr_off_by)
        self.reactor.update_timer(self.timer, wake)
        if self.closed != before:
            self._send()
            self.changed()

    def _ssr_off(self, now: float) -> None:
        """Klipper turns the SSR off when the next reading arrives. None did."""
        at = self.coil.get_mcu().estimated_print_time(now)
        with self.heater.lock:
            self.heater.set_pwm(at, 0.0)

    def _send(self) -> None:
        self.sent_at = self.reactor.monotonic()
        at = self.coil.get_mcu().estimated_print_time(self.sent_at) + LEAD_S
        self.sent_for = max(at, self.sent_for + GAP_S)
        self.coil.set_digital(self.sent_for, self.closed)

    def _from_outside(self, degrees: float) -> None:
        if degrees:
            raise self.printer.command_error(
                "Only the kiln module sets this heater. Use KILN_START or KILN_MANUAL"
            )
        self.turned_off()
