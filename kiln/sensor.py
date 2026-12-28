"""The thermocouple: Klipper's MAX31856 driver with break detection, settings that are read back,
and bad readings that don't shut anything down. It needs no change to the firmware.

Klipper refreshes the SSR command only when a reading arrives, so a bad one can't just be dropped:
the Expander would shut itself down. The heater gets the last good value again, and the firing core
gets nothing, so it can count the seconds since the last real one.

A reading that jumped looks good to the chip. The core gets it, and decides. Until the core has
believed it the heater gets the old value again, or a jump down would mean full power.
"""

import logging
from importlib import import_module
from typing import Any

from .core.firing import Limits

driver: Any = import_module("extras.spi_temperature")

# The firmware shuts down after this many bad readings in a row. Asking again starts its count again
MAX_BAD = 255
ASK_AGAIN = 100
CHECK_S = 5.0
RECHECK_S = 1.0
SILENT_S = 3.0
QUERY = (  # the firmware's own name for asking
    "query_thermocouple oid=%c clock=%u rest_ticks=%u"
    " min_value=%u max_value=%u max_invalid_count=%c"
)
ANY = 0xFFFFFFFF  # the firmware's range check would shut the Expander down, so it isn't used
OUT_OF_RANGE = 0x40

FAULTS = {
    0x01: "The thermocouple is disconnected",
    0x02: "The thermocouple voltage is out of range",
    OUT_OF_RANGE: "The thermocouple reading is out of range",
    0x80: "The thermocouple board is too hot or too cold",
}
ZERO = "The thermocouple reads exactly 0 °C"  # what a loose data wire gives
NO_ANSWER = "The thermocouple board does not answer"


class KilnMAX31856(driver.MAX31856):  # type: ignore[misc]
    def __init__(self, config: Any) -> None:
        # Print time and °C
        self.good: tuple[float, float] | None = None  # the last reading without a fault
        self.fed: tuple[float, float] | None = None  # the last one that the heater got as it was
        self.believed: tuple[float, float] | None = None  # the last one the core believed
        self.gaps = 0  # how often there was none for `missing_s` between two that were fed
        self.heard: float | None = None  # print time of the last reading of any kind
        self.taken: tuple[float, float] | None = None
        self.fault: str | None = None
        self.in_a_row = 0
        self.bad_readings = self.rewrites = 0
        self.mismatches = 0  # settings wrong at this many checks in a row
        self.min_temp = -50.0  # the config's, once Klipper has read it
        super().__init__(config)
        self.settings = self.build_spi_init(config)[1:]
        self.printer.register_event_handler("klippy:ready", self._ready)

    def build_spi_init(self, config: Any) -> list[int]:
        """The address to write to, then CR0, CR1 and MASK. Klipper leaves break detection off."""
        settings: list[int] = super().build_spi_init(config)
        settings[1] |= driver.MAX31856_CR0_OCFAULT0
        return settings

    # ---- what the module asks

    def take(self) -> tuple[float, float] | None:
        """The last good reading, if it came since the last call"""
        good = self.good
        if good is self.taken or not self.answers:
            return None
        self.taken = good
        return good

    @property
    def answers(self) -> bool:
        """Its settings can be written. If not, its readings mean nothing"""
        return self.mismatches < 2

    @property
    def last_good(self) -> float | None:
        """Print time of the last reading that was good and hadn't jumped"""
        return max((r[0] for r in (self.fed, self.believed) if r), default=None)

    def problem(self, print_time: float) -> str | None:
        silent = self.heard is not None and print_time - self.heard > SILENT_S
        return NO_ANSWER if silent or not self.answers else self.fault

    # ---- readings, on the serial thread

    def setup_minmax(self, min_temp: float, max_temp: float) -> None:
        """Below the lower limit a reading is bad. One that is too high goes to the core, which acts
        on it at once instead of after `missing_s`."""
        self.min_temp = min_temp
        self.min_sample_value, self.max_sample_value = 0, ANY

    def calc_temp(self, adc: int) -> float:
        """19 bits, two's complement. Klipper's own is off by one step below zero."""
        value = adc >> driver.MAX31856_SCALE
        signed = value - 0x80000 if value & 0x40000 else value
        return float(signed * driver.MAX31856_MULT)

    def _build_config(self) -> None:
        """Klipper's own, but with a limit that a loose thermocouple doesn't reach at once"""
        usual, driver.MAX_INVALID_COUNT = driver.MAX_INVALID_COUNT, MAX_BAD
        try:
            super()._build_config()
        finally:
            driver.MAX_INVALID_COUNT = usual
        self._query = self.mcu.lookup_command(QUERY)

    def _handle_spi_response(self, params: dict[str, Any]) -> None:
        clock = self.mcu.clock32_to_clock64(params["next_clock"]) - self._report_clock
        at = self.heard = self.mcu.clock_to_print_time(clock)
        fault, temp = params["fault"], self.calc_temp(params["value"])
        if not fault and temp < self.min_temp:
            fault = OUT_OF_RANGE
        if not fault and temp:
            self.in_a_row, self.fault = 0, None
            self._good(at, temp)
            return
        self.in_a_row += 1
        self.bad_readings += 1
        found = [text for bit, text in FAULTS.items() if fault & bit]
        self.fault = found[0] if found else ZERO if not fault else f"Thermocouple fault {fault:#x}"
        if self.in_a_row % ASK_AGAIN == 0:
            self.printer.get_reactor().register_async_callback(self._ask_again)
        self._repeat(at)

    def _good(self, at: float, temp: float) -> None:
        if self.believed and abs(temp - self.believed[1]) > Limits.jump_c:
            self.good = at, temp
            self._repeat(at)
            return
        last = self.last_good
        if last is not None and at - last >= Limits.missing_s:
            self.gaps += 1  # before `good`, so that whoever sees that sees this too
        self.fed = self.good = at, temp
        self._callback(at, temp)

    def _repeat(self, at: float) -> None:
        # `fed` can be older: the core may have come to believe a jump that the heater didn't get
        last = self.believed or self.fed
        if last:
            self._callback(at, last[1])

    def _ask_again(self, eventtime: float) -> None:
        clock = self.mcu.print_time_to_clock(self.mcu.estimated_print_time(eventtime) + 0.1)
        self._query.send([self.oid, clock & ANY, self._report_clock, 0, ANY, MAX_BAD])

    # ---- settings

    def _ready(self) -> None:
        reactor = self.printer.get_reactor()
        now = reactor.monotonic()
        self.heard = self.heard or self.mcu.estimated_print_time(now)  # it has SILENT_S from here
        reactor.register_timer(self._check, now + 0.5)

    def _check(self, eventtime: float) -> float:
        """A supply glitch puts the chip back to its defaults. Then it stops converting and repeats
        one old value for ever, with no error."""
        reactor = self.printer.get_reactor()
        if self.printer.is_shutdown():
            return float(reactor.NEVER)
        try:
            found = list(bytearray(self.spi.spi_transfer([0, 0, 0, 0])["response"])[1:4])
        except self.printer.command_error as e:
            logging.warning("kiln: can't read the thermocouple board settings: %s", e)
            found = []
        if found == self.settings:
            self.mismatches = 0
            return float(reactor.monotonic() + CHECK_S)
        self.mismatches += 1
        self.rewrites += 1
        if self.mismatches <= 2:
            text = "kiln: thermocouple board settings are %s instead of %s, writing them again"
            logging.warning(text, found, self.settings)
        self.spi.spi_send([0x80, *self.settings])
        return float(reactor.monotonic() + RECHECK_S)
