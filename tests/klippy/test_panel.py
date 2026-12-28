"""The Mini12864 on the real module: knob, button, LCD, LEDs and buzzer over simulated pins"""

from typing import Any

import pytest

from kiln.panel.screens import Screen

from .conftest import Rig


class Hands:
    def __init__(self, rig: Rig, k: Any) -> None:
        self.k, self.board = k, rig.world.boards["menu"]
        self.glass = self.board.panel

    def set(self, pin: str, level: int) -> None:
        self.board.set_pin(pin, level)
        self.k.wait(0.02)

    def turn(self, clicks: int = 1) -> None:
        pins = self.glass.PINS["cw"], self.glass.PINS["ccw"]
        first, second = pins if clicks > 0 else pins[::-1]
        for _ in range(abs(clicks)):
            for pin, level in ((first, 0), (second, 0), (first, 1), (second, 1)):
                self.set(pin, level)
            self.k.wait(0.3)

    def press(self, pin: str = "PB1", seconds: float = 0.1) -> None:
        self.set(pin, 0)
        self.k.wait(seconds)
        self.set(pin, 1)
        self.k.wait(0.3)

    def front(self) -> None:
        self.press("PF0")


@pytest.fixture
def panel(rig: Rig) -> Rig:
    rig.panel = True
    return rig


def test_a_whole_firing_from_the_panel(panel: Rig) -> None:
    rig = panel

    def go(k: Any) -> None:
        k.wait(5)
        hands = Hands(rig, k)
        model = k.kiln.panel
        hands.press()
        assert model.model.view == "programs"
        for _ in range(10):
            if model.model.selected != "p:glaze_6_durable":
                hands.turn()
        hands.press()
        assert model.model.view == "start"
        hands.press(seconds=1.2)
        s = k.status()
        assert (s["state"], s["program"]) == ("ramp", "glaze_6_durable"), model.model
        k.until(lambda: rig.world.ssr, 300, 0.1)
        assert rig.world.contactor
        pages = []
        for _ in range(3):  # the three pages of a running firing
            pages.append(bytes(b"".join(hands.glass.pages)))
            hands.turn()
        assert len(set(pages)) == 3
        assert hands.glass.leds[0] > hands.glass.leds[1] > 0  # orange
        assert [hz for _, hz in hands.glass.notes if hz][:3] == [523, 659, 784]

        now = rig.world.now
        hands.front()
        k.wait(1.5)
        s = k.status()
        assert (s["outcome"], s["ended_by"]) == ("aborted", "panel")
        assert not rig.world.contactor and rig.world.times("contactor open")[0] - now < 1.5

    rig.run(go)
    assert "aborted" in rig.named()


def test_the_glass_shows_what_was_drawn(panel: Rig) -> None:
    def go(k: Any) -> None:
        k.wait(5)
        glass = panel.world.boards["menu"].panel
        for change in (None, "manual", "abort"):
            if change:
                k.ok(change, **({"target_c": 500} if change == "manual" else {}))
            k.wait(4)
            assert glass.pages == k.kiln.panel.lcd.vram
            assert any(any(page) for page in glass.pages)

    panel.run(go)


def test_no_start_while_the_front_button_is_held(panel: Rig) -> None:
    def go(k: Any) -> None:
        k.wait(5)
        hands = Hands(panel, k)
        hands.set("PF0", 0)
        for name, params in (("start", {"program": "bisque_06"}), ("manual", {"target_c": 100})):
            reply = k.web("kiln/" + name, **params)
            assert reply["error"]["text"] == "The front stop button is pressed"
        with pytest.raises(Exception, match="front stop button"):
            k.gcode("KILN_MANUAL TARGET_C=100")
        hands.set("PF0", 1)
        k.ok("manual", target_c=100)

    panel.run(go)


def test_front_button_while_gcode_is_blocked(panel: Rig) -> None:
    def go(k: Any) -> None:
        hands = Hands(panel, k)
        script = 'TEMPERATURE_WAIT SENSOR="heater_generic kiln" MINIMUM=1200'
        k.reactor.register_callback(lambda e: k.gcode(script))
        k.wait(3)
        hands.front()
        assert k.status()["ended_by"] == "panel"
        k.wait(1)
        assert not panel.world.contactor
        panel.world.tc_offset = 1300
        k.wait(20)

    panel.firing(go)


def test_fault_alarm_and_clearing_it(panel: Rig) -> None:
    def go(k: Any) -> None:
        hands = Hands(panel, k)
        panel.world.tc = "open"
        k.until_state("fault", 10)
        k.wait(12)
        notes = [hz for _, hz in hands.glass.notes if hz]
        assert notes.count(1200) >= 4
        leds = hands.glass.leds
        assert leds[0] > 150 and not leds[1] and not leds[2]
        panel.world.tc = "ok"
        k.wait(3)
        hands.press()  # silences it
        assert k.status()["state"] == "fault"
        hands.press()
        hands.press(seconds=1.2)
        assert k.status()["state"] == "idle", k.kiln.panel.model

    panel.firing(go)


def test_a_drawing_error_never_reaches_the_firing(
    panel: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kw: Any) -> None:
        raise ValueError("a bug")

    def go(k: Any) -> None:
        monkeypatch.setattr(k.kiln.panel.screen, "render", broken)
        k.wait(10)
        assert k.status()["state"] == "ramp" and k.kiln.panel.failed
        Hands(panel, k).front()
        assert k.status()["ended_by"] == "panel"

    panel.firing(go)


def test_screen_class_is_the_tested_one() -> None:
    assert Screen.__module__ == "kiln.panel.screens"
