"""One PF1 owner. Never change the period while the MCU has queued edges."""

from typing import Any

from .menu import Version

# Low to high priority. Frequencies and milliseconds from config/feedback.cfg.
NOTES = {
    "chirp": ((784, 150),),
    "start": ((523, 120), (659, 120), (784, 150)),
    "complete": ((523, 100), (659, 100), (784, 100), (1047, 250)),
    "abort": ((1500, 120), (800, 120), (350, 200)),
    "fault": ((1200, 120), (700, 120), (1200, 120), (700, 200)),
}


class Buzzer:
    def __init__(self, mcu: Any, pwm: Any):
        self.mcu = mcu
        self.pwm = pwm
        self.off = 0.0
        self.alarm: Version | None = None
        self.repeat = 0.0
        self.pending = ""
        self.index = 0
        self.requested = 0.0

    def ready(self, now: float) -> None:
        # MCU_pwm_cycle queues an initial zero at config time + 200 ms.
        self.off = self.mcu.estimated_print_time(now) + 0.2

    def update(self, now: float, alarm: Version | None, cue: str = "", chimes: bool = True) -> None:
        if alarm != self.alarm:
            self.alarm = alarm
            self.pending = ""
            self.repeat = now
        if alarm:
            return
        if not chimes:
            if self.pending != "abort":
                self.pending = ""
            if cue != "abort":
                return
        if cue and (not self.pending or list(NOTES).index(cue) >= list(NOTES).index(self.pending)):
            self.pending, self.index, self.requested = cue, 0, now

    def play(self, now: float) -> float:
        """Return the next reactor deadline. Cancellation only drops unscheduled notes."""
        if self.alarm and now >= self.repeat:
            self.pending, self.index = "fault", 0
            self.repeat = now + 10
        if self.pending not in ("abort", "fault") and now - self.requested > 2:
            self.pending = ""
        if self.pending:
            clock: float = self.mcu.estimated_print_time(now)
            if clock < self.off + 0.03:
                return now + max(0.001, self.off + 0.03 - clock)
            notes = NOTES[self.pending]
            hz, ms = notes[self.index]
            period = 1 / hz
            start = clock + 0.12
            self.off = start + ms / 1000
            self.pwm.set_pwm_cycle(start, 0.5, period)
            self.pwm.set_pwm_cycle(self.off, 0.0, period)
            self.index += 1
            if self.index < len(notes):
                return now + (self.off - clock) + 0.03
            self.pending = ""
        return self.repeat if self.alarm else float("inf")
