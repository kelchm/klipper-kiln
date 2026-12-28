"""Real UC1701 on a simulated four-wire bus, plus board-independent timing checks."""

import os
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from kiln.panel import KilnPanel
from kiln.panel.buzzer import Buzzer
from kiln.panel.leds import DAY, LEDs
from kiln.panel.menu import Data, Model
from kiln.panel.screens import Screen

from . import library, status
from .png1bit import pixels, read
from .test_screens import GOLDEN, STATUSES


class Glass:
    """Reconstruct pixels solely from page/column commands and following data."""

    def __init__(self) -> None:
        self.pages = [bytearray(128) for _ in range(8)]
        self.position: tuple[int, int] | None = None
        self.data = False
        self.writes = 0

    def dc(self, value: bool, **kw: Any) -> None:
        self.data = value

    def send(self, buf: bytes | bytearray, **kw: Any) -> None:
        if not self.data:
            if len(buf) != 3:
                # Initialization commands before first page.
                assert not self.writes and buf[0] in (0xE2, 0xA5, 0xA4)
                return
            page, hi, lo = buf
            assert 0xB0 <= page <= 0xB7 and 0x10 <= hi <= 0x17 and 0 <= lo < 16
            assert self.position is None
            self.position = page & 7, (hi & 15) * 16 + lo
        else:
            assert self.position is not None
            page, x = self.position
            assert 0 < len(buf) <= 128 - x
            self.pages[page][x : x + len(buf)] = buf
            self.position = None
            self.writes += 1


class LCD:
    """Hold the original references even if a renderer incorrectly replaces a page."""

    def __init__(self, glass: Glass):
        self.glass = glass
        self.vram = [bytearray(128) for _ in range(8)]
        self.sent = [bytearray(b"\xff" * 128) for _ in self.vram]  # so a blank page is sent too
        self.flushes = 0

    def init(self) -> None:
        self.flush()

    def flush(self) -> None:
        self.flushes += 1
        for i, (new, old) in enumerate(zip(self.vram, self.sent, strict=True)):
            for x in range(0, 128, 16):
                chunk = new[x : x + 16]
                if chunk != old[x : x + 16]:
                    self.glass.dc(False)
                    self.glass.send(bytes([0xB0 + i, 0x10 + x // 16, 0]))
                    self.glass.dc(True)
                    self.glass.send(chunk)
            old[:] = new


def replay(lcd: Any, glass: Glass) -> None:
    refs = list(map(id, lcd.vram))
    lcd.init()
    assert glass.writes > 0
    screen = Screen(lcd.vram)
    for key in STATUSES:
        s, now = status(key)
        for page in range(3):
            screen.render(s, now, Model(page=page))
            lcd.flush()
            assert list(map(id, lcd.vram)) == refs
            assert glass.position is None and glass.pages == lcd.vram
            if page == 0:
                assert pixels(glass.pages) == read(GOLDEN / f"{key}.png")
            count = glass.writes
            lcd.flush()
            assert glass.writes == count


def test_strict_fake() -> None:
    glass = Glass()
    replay(LCD(glass), glass)


def test_real_uc1701(monkeypatch: pytest.MonkeyPatch) -> None:
    root = os.environ.get("KLIPPER_DIR")
    if not root or not (Path(root) / "klippy/extras/display/uc1701.py").is_file():
        pytest.skip("mise run klipper fetches the pinned driver")
    monkeypatch.syspath_prepend(str(Path(root) / "klippy"))
    driver = import_module("extras.display.uc1701")
    assert driver.__file__ is not None
    assert (
        Path(driver.__file__).resolve()
        == (Path(root) / "klippy/extras/display/uc1701.py").resolve()
    )
    glass = Glass()
    spi = Mock()
    spi.spi_send = glass.send
    dc = Mock()
    dc.update_digital_out = glass.dc
    monkeypatch.setattr(driver.bus, "MCU_SPI_from_config", Mock(return_value=spi))
    monkeypatch.setattr(driver.bus, "MCU_bus_digital_out", Mock(return_value=dc))
    config = Mock()
    config.get.side_effect = {"a0_pin": "menu:PA2"}.get
    config.getint.return_value = 63
    lcd = driver.UC1701(config)
    replay(lcd, glass)


class Pin:
    def __init__(self) -> None:
        self.now = 0.0
        self.off = 0.0
        self.edges: list[tuple[float, float, float]] = []

    def estimated_print_time(self, now: float) -> float:
        self.now = now + 100
        return self.now

    def set_pwm_cycle(self, at: float, duty: float, period: float) -> None:
        if duty:
            assert duty == 0.5 and len(self.edges) % 2 == 0
            assert self.now >= self.off + 0.03
            assert at == pytest.approx(self.now + 0.12)
        else:
            assert self.edges[-1][2] == period
            assert at >= self.edges[-1][0] + 0.1 - 1e-10
            self.off = at
        self.edges.append((at, duty, period))

    def pitches(self) -> list[int]:
        return [round(1 / p) for _, v, p in self.edges if v]


def test_buzzer_priorities_and_silence() -> None:
    pin = Pin()
    b = Buzzer(pin, pin)
    b.ready(0)
    b.update(0, None, "start", False)
    b.play(0.3)
    assert not pin.edges
    for cue in ("chirp", "start", "complete", "abort", "start"):
        b.update(0.3, None, cue)
    wake = b.play(0.3)
    assert pin.pitches() == [1500]
    b.update(0.31, ("boot", 5), "abort", False)
    b.play(0.31)
    assert pin.pitches() == [1500]
    for _ in range(6):
        wake = b.play(wake)
        if wake > 10:
            break
    assert pin.pitches() == [1500, 1200, 700, 1200, 700]
    assert wake == pytest.approx(10.31)
    b.play(wake)
    assert pin.pitches()[-1] == 1200
    b.update(wake, None)
    assert b.play(wake + 10) == float("inf")
    assert len(pin.edges) == 12
    b.update(wake + 10, ("boot", 6))
    b.play(wake + 10)
    assert len(pin.edges) == 14


@pytest.mark.parametrize(
    ("cue", "pitches"),
    [
        ("start", [523, 659, 784]),
        ("abort", [1500, 800, 350]),
        ("complete", [523, 659, 784, 1047]),
        ("chirp", [784]),
    ],
)
def test_one_note_per_wake(cue: str, pitches: list[int]) -> None:
    pin = Pin()
    b = Buzzer(pin, pin)
    b.ready(0)
    b.update(0, None, cue, chimes=cue != "abort")
    now = b.play(0)
    assert not pin.edges
    for _ in range(12):
        before = len(pin.edges)
        now = b.play(now)
        assert len(pin.edges) - before in (0, 2)
        if now == float("inf"):
            break
    assert pin.pitches() == pitches


@pytest.mark.parametrize(
    ("key", "color"),
    [
        ("idle", "idle"),
        ("ramp", "ramp"),
        ("controlled_cooling", "ramp"),
        ("paused", "hold"),
        ("hold", "hold"),
        ("manual", "hold"),
        ("cooling", "cooling"),
        ("complete", "complete"),
        ("fault", "fault"),
    ],
)
def test_led_states(key: str, color: str) -> None:
    helper = Mock()
    leds = LEDs(helper)
    s, _ = status(key)
    for _ in range(2):
        leds.update(s, 734210.5)
    helper._set_color.assert_called_once_with(None, (*DAY[color], 0.0))
    helper._check_transmit.assert_called_once_with()
    leds.update(s, 734210.5, night=True)
    expected = (0.25, 0.0, 0.0) if key == "fault" else tuple(v * 0.15 for v in DAY[color])
    assert leds.last == expected


def test_abort_flash_rechecks_fault_and_shortfall() -> None:
    helper = Mock()
    leds = LEDs(helper)
    leds.update({}, 0)
    assert leds.last == DAY["dark"]
    s, now = status("aborted_cooling")
    leds.update(s, now, aborted=True)
    assert leds.last == DAY["abort"]
    leds.update(s, now + 1.5)
    assert leds.last == DAY["cooling"]
    leds.update(s, now, aborted=True)
    s, _ = status("fault")
    for dt in (0.1, 1.5):
        leds.update(s, now + dt)
        assert leds.last == DAY["fault"]
    s, _ = status("complete")
    leds.update(s, 734211.5)
    assert leds.last == DAY["ramp"]


class Board:
    NOW = 0.0
    NEVER = 1e16

    def __init__(self, key: str = "idle"):
        self.s, self.now = status(key)
        self.lcd = LCD(Glass())
        self.pin = Pin()
        self.keys: dict[str, Callable[[float, int], None]] = {}
        self.timers: list[SimpleNamespace] = []
        self.handlers: dict[str, Callable[[], None]] = {}
        self.led_helper = Mock()
        self.controller = Mock()
        self.controller.get_status.side_effect = lambda t: self.s
        self.controller.command.side_effect = self.command
        self.panel = KilnPanel(self, self.controller, lcd=self.lcd, pwm=self.pin)

    def command(self, name: str, params: Data) -> Data:
        row = library()[0]
        plan = row.pop("plan")
        return {
            "ok": True,
            "programs": [row],
            "program": dict(row, segments=plan),
            "digest": row["digest"],
        }

    def get_printer(self) -> "Board":
        return self

    def get_reactor(self) -> "Board":
        return self

    def lookup_object(self, name: str) -> "Board":
        assert name == "pins"
        return self

    def lookup_pin(self, pin: str, can_invert: bool) -> Data:
        assert pin == "menu:PF1"
        return {"chip": self.pin}

    def load_object(self, config: Any, name: str) -> "Board":
        assert name in ("buttons", "neopixel fysetc_mini12864")
        return self

    def register_rotary_encoder(
        self, a: str, b: str, cw: Callable[[float], None], ccw: Callable[[float], None], edges: int
    ) -> None:
        assert (a, b, edges) == ("^menu:PA1", "^menu:PA0", 4)
        self.cw, self.ccw = cw, ccw

    def register_buttons(self, pins: list[str], fn: Callable[[float, int], None]) -> None:
        self.keys[pins[0]] = fn

    def register_event_handler(self, event: str, fn: Callable[[], None]) -> None:
        self.handlers[event] = fn

    def register_timer(self, cb: Callable[[float], float]) -> SimpleNamespace:
        timer = SimpleNamespace(callback=cb, waketime=self.NEVER)
        self.timers.append(timer)
        return timer

    def update_timer(self, timer: SimpleNamespace, at: float) -> None:
        timer.waketime = at

    def monotonic(self) -> float:
        return self.now

    def run(self, dt: float = 0.0) -> None:
        end = self.now + dt
        for _ in range(100):
            timer = min(self.timers, key=lambda t: t.waketime)
            if timer.waketime > end:
                self.now = end
                return
            self.now = max(self.now, timer.waketime)
            timer.waketime = timer.callback(self.now)
        pytest.fail("timer spin")

    def ready(self) -> None:
        self.handlers["klippy:ready"]()
        self.run(0.51)

    def click(self, dt: float = 0.05) -> None:
        self.keys["^!menu:PB1"](self.now, 1)
        self.run(dt)
        self.keys["^!menu:PB1"](self.now, 0)
        self.run(0.11)


def test_panel_only_start_and_held_at_boot() -> None:
    b = Board()
    b.keys["^!menu:PB1"](b.now, 1)
    b.ready()
    b.keys["^!menu:PB1"](b.now, 0)
    assert b.panel.model.view == "status"
    b.click()
    b.click()
    assert b.panel.model.view == "start"
    b.click(0.9)
    b.controller.command.assert_called_with(
        "start",
        {
            "program": "glaze_6_slow_cool",
            "segment": 1,
            "rev": 3,
            "digest": "e50d2ecf6f293395",
            "expect_change": 52000,
        },
    )
    assert b.controller.command.call_count == 3


@pytest.mark.parametrize("page", range(3))
def test_direct_stop_and_inhibit(page: int) -> None:
    b = Board("ramp")
    b.ready()
    for _ in range(page):
        b.cw(b.now)
    stop = b.keys["^!menu:PF0"]
    stop(b.now, 1)
    stop(b.now, 1)
    b.controller.abort.assert_called_once_with(reason="panel")
    assert b.panel.front_down
    b.s, _ = status("idle")
    b.click()
    b.click()
    b.click(0.9)
    b.controller.command.assert_not_called()
    stop(b.now, 0)
    assert not b.panel.front_down


def test_stop_cancels_armed_draft() -> None:
    b = Board()
    b.ready()
    b.click()
    b.click()
    b.keys["^!menu:PB1"](b.now, 1)
    b.run(0.82)
    assert b.panel.model.armed_at is not None
    b.keys["^!menu:PF0"](b.now, 1)
    b.keys["^!menu:PF0"](b.now, 0)
    b.keys["^!menu:PB1"](b.now, 0)
    assert b.panel.model.view == "status"
    assert b.controller.command.call_count == 2


def test_redraw_coalesces_but_fault_is_immediate() -> None:
    b = Board("ramp")
    b.ready()
    b.cw(b.now)
    b.run()
    before = b.lcd.flushes
    for _ in range(10):
        b.cw(b.now)
        b.run(0.008)
    assert b.lcd.flushes == before and b.panel.model.page == 2
    b.s, _ = status("fault")
    b.panel.notify()
    b.run()
    assert b.lcd.flushes == before + 1
    assert b.pin.pitches() == [1200]
    b.click()
    b.run(1)
    assert b.pin.pitches() == [1200]
    assert b.panel.leds.last == DAY["fault"]
    b.handlers["klippy:shutdown"]()
    b.run(20)
    assert b.pin.pitches() == [1200]


def test_draw_failure_discards_frame_and_keeps_stop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    b = Board("ramp")
    b.ready()

    def broken(*args: Any, **kw: Any) -> None:
        b.panel.screen.rect(0, 0, 128, 64)
        raise ValueError("broken frame")

    monkeypatch.setattr(b.panel.screen, "render", broken)
    b.run(2)
    assert b.panel.failed and caplog.text.count("Kiln panel redraw failed") == 1
    assert pixels(b.lcd.glass.pages) != b"\xff" * 1024
    b.keys["^!menu:PF0"](b.now, 1)
    b.controller.abort.assert_called_once_with(reason="panel")


def test_press_before_review_draw_cannot_start() -> None:
    b = Board()
    b.ready()
    b.click()
    button = b.keys["^!menu:PB1"]
    button(b.now, 1)
    button(b.now, 0)
    assert b.panel.model.view == "start"
    b.click(0.9)
    assert b.panel.model.armed_at is None and b.controller.command.call_count == 2


def test_remote_abort_once_then_fault_takes_priority() -> None:
    b = Board("ramp")
    b.ready()
    b.s, _ = status("aborted_cooling")
    b.panel.notify()
    b.run()
    assert b.panel.leds.last == DAY["abort"]
    assert b.pin.pitches() == [1500]
    b.panel.notify()
    b.run(0.3)
    assert b.pin.pitches() == [1500, 800]
    b.s, _ = status("fault")
    b.s["change"] += 1
    b.s["events"][-1]["change"] += 1
    b.panel.notify()
    b.run(1.5)
    assert b.panel.leds.last == DAY["fault"]
    assert b.pin.pitches() == [1500, 800, 1200, 700, 1200, 700]


def test_offline_deadline_during_review_still_allows_stop() -> None:
    b = Board()
    initial = b.now
    b.ready()
    b.click()
    b.click()
    b.run(initial + 3 - b.now)
    assert b.panel.model.view == "status"
    expected = Screen([bytearray(128) for _ in range(8)])
    expected.render({}, b.now)
    assert b.lcd.glass.pages == expected.pages
    b.click(0.9)
    assert b.controller.command.call_count == 2
    b.keys["^!menu:PF0"](b.now, 1)
    b.controller.abort.assert_called_once_with(reason="panel")


def test_changed_file_during_review_and_missing_reply() -> None:
    b = Board()
    b.ready()
    b.click()
    b.controller.command.side_effect = lambda n, p: dict(b.command(n, p), digest="edited")
    b.click()
    assert b.panel.model.message == "Program changed"
    b.click()
    b.controller.command.side_effect = lambda n, p: None
    b.click()
    assert b.panel.model.message == "Result unknown"
    b.run(1.0)
    assert b.controller.command.call_count == 3


def test_lcd_init_failure_never_enables_blind_edits(monkeypatch: pytest.MonkeyPatch) -> None:
    b = Board()
    monkeypatch.setattr(b.lcd, "init", Mock(side_effect=RuntimeError("LCD offline")))
    b.ready()
    b.click()
    b.controller.command.assert_not_called()
    b.keys["^!menu:PF0"](b.now, 1)
    b.controller.abort.assert_called_once_with(reason="panel")


def test_boot_delay_uses_packet_time() -> None:
    b = Board()
    boot = b.now
    b.ready()
    b.cw(boot + 0.499)
    assert b.panel.model.page == 0
    b.cw(boot + 0.5)
    assert b.panel.model.page == 1


def test_release_during_armed_flush_cannot_start(monkeypatch: pytest.MonkeyPatch) -> None:
    b = Board()
    b.ready()
    b.click()
    b.click()
    button = b.keys["^!menu:PB1"]
    pressed = b.now
    button(pressed, 1)
    flush = b.lcd.flush

    def slow_flush() -> None:
        if b.panel.model.armed_at is not None:
            b.now += 0.1
        flush()

    monkeypatch.setattr(b.lcd, "flush", slow_flush)
    b.run(0.95)
    assert b.panel.model.armed_at == pytest.approx(pressed + 0.9, abs=1e-6, rel=0)
    button(pressed + 0.85, 0)
    assert b.panel.model.view == "status"
    assert b.controller.command.call_count == 2


def test_queued_abort_survives_muted_refresh() -> None:
    pin = Pin()
    buzzer = Buzzer(pin, pin)
    buzzer.ready(0)
    buzzer.update(0, None, "abort", chimes=False)
    buzzer.update(0.1, None, chimes=False)
    buzzer.play(0.3)
    assert pin.pitches() == [1500]


def test_stop_error_survives_change_until_fault() -> None:
    b = Board("ramp")
    b.ready()
    b.controller.abort.side_effect = RuntimeError("lost reply")
    b.keys["^!menu:PF0"](b.now, 1)
    b.s["change"] += 1
    b.run()
    assert b.panel.model.view == "message"
    assert b.panel.model.message == "Stop unknown"
    b.s, _ = status("fault")
    b.s["change"] += 1
    b.s["events"][-1]["change"] += 1
    b.panel.notify()
    b.run()
    assert b.panel.model.view == "status"


def test_led_failure_keeps_fault_display_and_silence(caplog: pytest.LogCaptureFixture) -> None:
    b = Board("fault")
    b.led_helper._check_transmit.side_effect = RuntimeError("LED offline")
    b.ready()
    assert pixels(b.lcd.glass.pages) == read(GOLDEN / "fault.png")
    b.run(0.6)
    assert b.led_helper._check_transmit.call_count >= 2
    assert caplog.text.count("Kiln LED update failed") == 1
    assert not b.panel.failed
    b.click()
    assert b.panel.model.muted is not None
    assert b.panel.buzzer.alarm is None
