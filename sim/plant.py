"""A simulated kiln, and the loop that lets the firing core run it. A 26-hour firing takes seconds.

One element, the chamber air and ware, eight layers of brick and a thermocouple. The brick and
element numbers were fitted to the full-power run of 2026-06-28, which stopped at 872 C, once for
each ceiling the kiln might turn out to have. Nothing above 872 C has been measured.
"""

import math
import random
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from kiln.core.firing import HEATING, Kiln

AREA_M2, WALL_M, POWER_W = 0.78, 0.0635, 3550.0
LAYERS = 8


@dataclass(frozen=True)
class Model:
    element_j: float  # heat capacity, J/K
    element_rad: float  # radiation to the chamber, 1e-9 W/K^4
    chamber_j: float
    face_w: float  # chamber to brick, W/K
    brick_k: float  # conductivity at 0 C, W/mK
    brick_k_per_100c: float
    brick_j: float  # J/m^3K
    outside_w: float  # brick to room, W/m^2K
    seen: float  # how much of the element the thermocouple sees
    load_j: float = 0.0  # ware and shelves
    power: float = 1.0


STRONG = Model(2532.1, 22.022, 2394.9, 239.42, 0.11164, 0.25, 279360, 5, 0.01)
# Named for what they can do. "ceiling" is about where each stops at full power.
KILNS = {
    "strong": STRONG,  # ceiling 1260 C
    "stronger": Model(2787.0, 20.382, 1386.2, 178.39, 0.08, 0.24655, 462120, 5, 0.01),  # 1450 C
    "marginal": Model(515.49, 3.0576, 4447.4, 600, 0.12453, 0.25, 229950, 5, 0.018029),  # 1200 C
    "weak": Model(285.06, 1.0001, 4765.6, 599.53, 0.13765, 0.25, 194020, 5, 0.011963),  # 1150 C
    "weakest": Model(258.59, 1.0, 4913.4, 166.25, 0.09691, 0.25, 266180, 40, 0.010042),  # 1050 C
    "loaded": replace(STRONG, load_j=25000.0),
}


class Plant:
    """The kiln itself, moved on one second at a time. Set the faults whenever you like."""

    def __init__(self, model: Model, temp: float = 22.0, ambient: float = 22.0) -> None:
        self.model, self.ambient = model, ambient
        self.element = self.chamber = self.thermocouple = temp
        self.brick = [temp] * LAYERS
        self.heatsink = ambient
        self.on_s = 0.0
        # Faults
        self.dead = False  # element or relay: no heat
        self.leak = 0.0  # SSR: least power while the contactor is closed. 1 is welded
        self.supply = 1.0  # sagging mains
        self.lid_w = 0.0  # heat lost through an open lid, W/K
        self.heatsink_rise = 45.0  # at full power. Over 58 trips the warning, over 68 the fault
        depth = WALL_M / LAYERS
        self._capacity = [
            model.brick_j * AREA_M2 * (1 + 0.45 * (i + 0.5) / LAYERS) * depth for i in range(LAYERS)
        ]
        self._through = [AREA_M2 * (1 + 0.45 * (i + 1) / LAYERS) / depth for i in range(LAYERS)]

    def step(self, ssr: float, contactor: bool = True) -> None:
        m, brick = self.model, self.brick
        duty = max(ssr, self.leak) if contactor else 0.0
        self.on_s += duty
        self.heatsink += (self.ambient + self.heatsink_rise * duty - self.heatsink) / 600
        watts = 0.0 if self.dead else duty * POWER_W * m.power * self.supply
        element, chamber = self.element, self.chamber
        radiated = m.element_rad * 1e-9 * ((element + 273.15) ** 4 - (chamber + 273.15) ** 4)
        flow = m.face_w * (chamber - brick[0])
        self.element += (watts - radiated) / m.element_j
        lost = (0.001 + self.lid_w) * (chamber - self.ambient)
        self.chamber += (radiated - flow - lost) / (m.chamber_j + m.load_j)
        k1, last = m.brick_k_per_100c * 0.01, LAYERS - 1
        for i in range(LAYERS):
            t = brick[i]
            if i < last:
                k = m.brick_k * (1 + k1 * 0.5 * (t + brick[i + 1]))
                out = k * self._through[i] * (t - brick[i + 1])
            else:
                skin = 1 / m.outside_w + 0.5 * WALL_M / LAYERS / (m.brick_k * (1 + k1 * t))
                out = AREA_M2 * 1.45 * (t - self.ambient) / skin
            brick[i] = t + (flow - out) / self._capacity[i]
            flow = out
        seen = m.seen * element + (1 - m.seen) * chamber
        self.thermocouple += (seen - self.thermocouple) / 2

    def heat_to(self, temp: float, soak_s: int = 0) -> "Plant":
        """Full power up to `temp`, then hold it there"""
        for _ in range(400_000):
            if self.thermocouple >= temp:
                break
            self.step(1.0)
        else:
            raise ValueError(f"this kiln can't reach {temp} C")
        for _ in range(soak_s):
            self.step(1.0 if self.thermocouple < temp else 0.0)
        self.on_s = 0.0
        return self


Sensor = Callable[["Run", float], float | None]


# What can go wrong with a reading. Each gives a Sensor.


def open_circuit(run: "Run", temp: float) -> float | None:
    """The chip reports a break, so there is no reading"""
    return None


def dead_line(run: "Run", temp: float) -> float | None:
    return 0.0


def off_by(delta: float) -> Sensor:
    return lambda run, temp: temp + delta


def frozen_at(value: float) -> Sensor:
    return lambda run, temp: value


class Run:
    """The core and a kiln, joined as the Klipper layer joins them: a tick a second, then Klipper's
    on/off control with its 0.5 C band. Checks on every tick that power is on only in a firing."""

    def __init__(self, plant: Plant, kiln: Kiln | None = None, seed: int = 1) -> None:
        self.plant, self.kiln = plant, kiln or Kiln()
        self.now = 1000.0
        self.sensor: Sensor | None = None
        self.on = self.contactor = False
        self.seen = 0.0  # the heater control's reading. Klipper repeats the last good one
        self.contactor_changes = 0
        self.events: list[dict[str, Any]] = []
        self.log: list[tuple[float, float, float, str, int]] = []  # every 10 s while heating
        self._random = random.Random(seed)
        self.tick()

    def reading(self) -> float | None:
        temp = self.plant.thermocouple + self._random.gauss(0, 0.04)
        temp = round(temp * 128) / 128  # what the chip can resolve
        return self.sensor(self, temp) if self.sensor else temp

    def tick(self) -> None:
        k, reading = self.kiln, self.reading()
        k.tick(self.now, reading, self.plant.heatsink)
        self.events += k.drain_events()
        out = k.outputs()
        assert out.contactor == (k.state in HEATING) == (out.target_c > 0)
        assert out.target_c <= k.limits.max_target_c
        if reading is not None:
            self.seen = reading
        if not out.target_c:
            self.on = False
        elif self.on:
            self.on = self.seen < out.target_c + 0.5
        else:
            self.on = self.seen <= out.target_c - 0.5
        self.contactor_changes += out.contactor != self.contactor
        self.contactor = out.contactor
        self.plant.step(float(self.on), out.contactor)
        if out.contactor and round(self.now) % 10 == 0:
            self.log.append((self.now, self.plant.thermocouple, k.setpoint, k.state, k.i + 1))
        self.now += 1

    def wait(self, seconds: float) -> "Run":
        for _ in range(math.ceil(seconds)):
            self.tick()
        return self

    def until(self, done: Callable[[Kiln], bool], limit_s: float = 100 * 3600) -> "Run":
        end = self.now + limit_s
        while not done(self.kiln):
            if self.now > end:
                raise TimeoutError(f"still waiting after {limit_s} s: {self.kiln.status()}")
            self.tick()
        return self

    def heat(self) -> "Run":
        """Until the heating is over, however it ends"""
        return self.until(lambda k: k.state not in HEATING)

    def named(self, name: str) -> list[dict[str, Any]]:
        """The events of one kind so far, with any not drained yet"""
        self.events += self.kiln.drain_events()
        return [e for e in self.events if e["event"] == name]
