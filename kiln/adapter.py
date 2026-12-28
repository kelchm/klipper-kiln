"""The Klipper layer. Once a second it gives the firing core the temperature, then applies what the
core decides. It also passes on commands, events and status. docs/contract.md has the rules.

Everything here runs in Klipper's main thread. Work that waits for the SD card is done by
`Worker` and by the recorder's own thread.
"""

import json
import logging
import math
import secrets
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from pathlib import Path
from typing import Any

from .commands import BUG, FIRING, LIBRARY, STALE, Failed, Reply, arguments, done, failed
from .core.firing import FAULT, FAULTS, HEATING, Kiln, Limits, Program, Refused
from .core.programs import Library, ProgramError, digest
from .disk import Fault, FaultLatch, Worker
from .panel import KilnPanel
from .power import Power
from .records import Recorder, RecordError
from .sensor import NO_ANSWER, KilnMAX31856

TICK_S = 1.0
DISK_WAIT_S = 2.5  # the web page gives up after 3
CONNECT_RETRY_S = (0.0, 0.0, 0.0, 10.0, 30.0, 60.0)  # the last one repeats
HEATER = "heater_generic kiln"
RELEASE_FILE = Path(__file__).with_name("RELEASE")  # written when the system is built


class StandIn:
    """Takes the place of a module that Klipper would load by itself and that could end a firing"""


class IdleTimeout(StandIn):
    def __init__(self, controller: "Controller") -> None:
        self.controller = controller

    def get_status(self, eventtime: float) -> dict[str, Any]:
        state = "Printing" if self.controller.heating else "Idle"
        return {"state": state, "printing_time": 0.0}


class PrintStats(StandIn):
    """Moonraker leaves Klipper alone while this says "printing". Klipper's own `virtual_sdcard`,
    which Mainsail wants, also calls the methods."""

    def __init__(self, controller: "Controller") -> None:
        self.controller = controller

    def get_status(self, eventtime: float) -> dict[str, Any]:
        heating = self.controller.heating
        return {
            "state": "printing" if heating else "standby",
            "filename": (self.controller.status["name"] or "") if heating else "",
            "total_duration": 0.0,
            "print_duration": 0.0,
            "filament_used": 0.0,
            "message": "",
            "info": {"total_layer": None, "current_layer": None},
        }

    def _ignore(self, *args: Any) -> None:
        pass

    set_current_file = reset = note_start = note_pause = _ignore
    note_complete = note_error = note_cancel = _ignore


class Controller:
    def __init__(self, config: Any) -> None:
        self.printer = printer = config.get_printer()
        self.reactor = printer.get_reactor()
        self.recover_delay: float = config.getfloat("recover_delay", 10.0, minval=0.0)
        contactor_pin, heatsink_sensor = config.get("contactor_pin"), config.get("heatsink_sensor")
        programs, records, fault_file = (
            Path(config.get(option)).expanduser()
            for option in ("programs_path", "records_path", "fault_path")
        )
        if printer.lookup_object(HEATER, None) is not None:
            raise config.error("[kiln] must come before all other sections")
        self.limits = Limits()
        self.boot_id = secrets.token_hex(8)
        self.release = _release()
        self.events: deque[dict[str, Any]] = deque(maxlen=16)
        self.ended_by: str | None = None
        self.last_tick = self.next_tick = 0.0
        self.read_at: float | None = None  # print time of the last reading the core believed
        self.gaps = 0  # the sensor's, at the last tick
        # How often there was a stop, a fault or TURN_OFF_HEATERS, even with nothing to stop. A
        # start that was waiting for the card meanwhile doesn't go on
        self.stops = 0
        self.leaving = False  # Klipper is about to restart
        self.file_digest = ""  # the program file's, as the firing knows it
        self.saving: Future[Program] | None = None
        self.panel: Any = None
        self.status: dict[str, Any] = {}

        # Klipper restarts inside one process, and skips "klippy:disconnect" if a board is missing.
        # The last recorder has to let go of the folder all the same. These arguments last.
        last = printer.get_start_args().get("kiln_controller")
        if last:
            last._disconnect()
        self.library = Library(programs, self.limits)
        self.worker = Worker()
        self.latch = FaultLatch(fault_file, self.worker, last.latch if last else None)
        change = 1 + secrets.randbelow(2**31 - 1)
        self.core = Kiln(self.limits, change=change, fault=self.latch.fault)
        self.recorder = Recorder(str(records))
        self.recording = True
        printer.get_start_args()["kiln_controller"] = self

        # Before Klipper's own modules, so that ours are called first and a firing is ended for the
        # right reason. After the recorder, which has to be closed even if the config has a mistake
        for event, handler in {
            "klippy:ready": self._ready,
            "klippy:shutdown": self._shutdown,
            "klippy:disconnect": self._disconnect,
            "klippy:notify_mcu_error": self._cannot_connect,
            "gcode:request_restart": self._restarting,
        }.items():
            printer.register_event_handler(event, handler)
        printer.add_object("verify_heater kiln", StandIn())
        printer.add_object("pid_calibrate", StandIn())
        printer.add_object("idle_timeout", IdleTimeout(self))
        printer.add_object("print_stats", PrintStats(self))

        heaters = printer.load_object(config, "heaters")
        heaters.add_sensor_factory("KILN_MAX31856", KilnMAX31856)
        heater = printer.load_object(config, HEATER)
        self.sensor: KilnMAX31856 = heater.sensor  # there may be others of its type
        if not isinstance(self.sensor, KilnMAX31856):
            raise config.error(f"[{HEATER}] must have sensor_type: KILN_MAX31856")
        if heater.max_temp < self.limits.max_c:
            raise config.error(f"[{HEATER}] max_temp must be at least {self.limits.max_c:.0f}")
        self.power = Power(printer, heater, contactor_pin, self._turned_off)
        self.power.changed = self._publish
        self.heatsink = printer.load_object(config, heatsink_sensor)
        self._publish()

        webhooks = printer.lookup_object("webhooks")
        for name in FIRING | LIBRARY:
            webhooks.register_endpoint(f"kiln/{name}", self._endpoint(name))
        gcode = printer.lookup_object("gcode")
        for name in FIRING:
            gcode.register_command(f"KILN_{name.upper()}", self._gcode(name))
        if config.has_section("kiln_panel"):
            self.panel = KilnPanel(config.getsection("kiln_panel"), self)
            printer.add_object("kiln_panel", self.panel)

    @property
    def heating(self) -> bool:
        return self.core.state in HEATING

    # ---- Klipper starts and stops

    def _ready(self) -> None:
        self.printer.get_start_args().pop("kiln_tries", None)
        self.next_tick = self.reactor.monotonic()
        self.reactor.register_timer(self._tick, self.reactor.NOW)

    def _cannot_connect(self, msg: str, details: dict[str, Any]) -> None:
        """Usually a board that shut itself down when Klipper died: a reset puts it right. It is
        always safe to try again, because the kiln stays off after a restart."""
        args = self.printer.get_start_args()  # these last from one restart to the next
        tries = args["kiln_tries"] = args.get("kiln_tries", 0) + 1
        delay = CONNECT_RETRY_S[min(tries, len(CONNECT_RETRY_S)) - 1]
        logging.info("kiln: can't connect (%s), try %d in %.0f s", details, tries, delay)
        self._restart_in(delay)

    def _shutdown(self) -> None:
        """The boards have already let go of the SSR and the contactor"""
        self.power.shut_down()
        self.abort("klipper_shutdown")
        self._stop_recording()
        self._restart_in(self.recover_delay)

    def _restarting(self, print_time: float) -> None:
        """RESTART and FIRMWARE_RESTART. The contactor still opens after the SSR."""
        self.leaving = True
        self.abort("restart")
        until = self.reactor.monotonic() + 3.0
        while self.power.closed and self.reactor.monotonic() < until:
            self.reactor.pause(self.reactor.monotonic() + 0.1)
        self._stop_recording()

    def _disconnect(self) -> None:
        """The last call, however Klipper ends"""
        if self.worker.closed:
            return
        self.leaving = True
        self._stop_recording()
        self.latch.set(self._fault(), self.reactor.monotonic())
        self.worker.close(2.0)
        self.latch.close(1.0)

    def _stop_recording(self) -> None:
        if self.recording:
            self.recording = False
            self.recorder.close(self.reactor.monotonic())

    def _restart_in(self, delay: float) -> None:
        self.reactor.register_callback(
            lambda e: self.printer.request_exit("firmware_restart"),
            self.reactor.monotonic() + delay,
        )

    # ---- once a second

    def _tick(self, eventtime: float) -> float:
        if self.printer.is_shutdown():
            return float(self.reactor.NEVER)
        now = self.reactor.monotonic()
        try:
            self._control(now)
        except Exception:
            logging.exception("kiln: control error")
            self._broken(now)
        self.next_tick += TICK_S
        if self.next_tick <= now:
            self.next_tick = now + TICK_S
        return self.next_tick

    def _broken(self, now: float) -> None:
        """Heat off and a fault, as far as each part of that still works"""
        self.core.fault("internal", FAULTS["internal"])
        try:
            self.power.apply(0.0, False, at_once=True)
        except Exception:
            logging.exception("kiln: contactor")
            self.printer.invoke_shutdown("The kiln module could not turn the heat off")
        events = True
        try:
            events = self._act(now)
        except Exception:
            logging.exception("kiln: events")
        fault = self._fault()
        self.latch.set(fault, now)
        try:
            self._publish()
        except Exception:
            # `tick_mono_s` stays as it was, so every screen will say that the rest is old
            logging.exception("kiln: status")
            self.status = {
                **self.status,
                "state": self.core.state,
                "waiting": False,
                "paused": False,
                "change": self.core.change,
                "actions": ["clear_fault"],
                "target_range_c": None,
                "pause_left_s": 0,
                "levelled_off_c": None,
                "outcome": self.core.outcome,
                "cooling_ramp": False,
                "setpoint_c": None,
                "hold_left_s": 0,
                "fault": {"code": fault[0], "text": fault[1]} if fault else None,
                "contactor": self.power.closed,
                "duty": self.power.duty,
                "events": list(self.events),
            }
        if events and self.panel:
            self.panel.notify()

    def _control(self, now: float) -> None:
        temp = self._read(now)
        self.last_tick = now
        events = self._act(now)
        self.power.refresh()
        if self.recording:
            out, duty = self.core.outputs(), self.power.duty
            self.recorder.tick(now, temp, out.target_c or None, duty, self._heatsink())
        self._show(now, events)

    def _read(self, now: float) -> float | None:
        """Gives the core its reading. Returns it if the core believed it."""
        core, sensor = self.core, self.sensor
        reading, before = sensor.take(), self.gaps
        self.gaps = sensor.gaps
        late = self.heating and (self.gaps != before or self._silent(now))
        core.tick(now, reading[1] if reading and not late else None, self._heatsink())
        if self.heating and not sensor.answers:
            core.fault("no_reading", NO_ANSWER)
        elif self.heating and late:
            code = "jumped" if core.jumped else "no_reading"
            core.fault(code, FAULTS[code])
        if reading and core.good_t == now:
            self.read_at, sensor.believed = reading[0], reading
            return reading[1]
        return None

    def _silent(self, now: float) -> bool:
        """No good reading for 5 s, by the time it was taken. The core only knows which tick
        brought it. `gaps` has the ones that are over, which a new reading must not hide."""
        last = self.sensor.last_good
        return last is None or self._print_time(now) - last >= self.limits.missing_s

    def _print_time(self, now: float) -> float:
        return float(self.power.coil.get_mcu().estimated_print_time(now))

    def _heatsink(self) -> float | None:
        temp = float(self.heatsink.get_temp(self.reactor.monotonic())[0])
        return temp if temp and math.isfinite(temp) else None  # 0 until the first reading

    def _age(self, now: float) -> float | None:
        """How old the last believed reading is"""
        if self.read_at is None:
            return None
        return max(0.0, self._print_time(now) - self.read_at)

    def _live(self, age: float | None) -> bool:
        """Is the last believed reading good enough to start on?"""
        return self.sensor.answers and age is not None and age <= self.limits.valid_s

    # ---- after every tick and command

    def _follow(self, now: float) -> None:
        """Never left for the next tick, which may not come"""
        self._show(now, self._act(now))

    def _act(self, now: float) -> bool:
        """Passes on what happened, then does what the core wants"""
        events = self.core.drain_events()
        for event in events:
            if self.recording:
                self.recorder.event(now, event)
            self.events.append(event)
            if event["event"] == "started":
                self.ended_by = None
            elif event["event"] == "aborted":
                self.ended_by = event["reason"]
            elif event["event"] == "faulted":
                self.stops += 1
        out = self.core.outputs()
        self.power.apply(out.target_c, out.contactor, at_once=self.core.state == FAULT)
        return bool(events)

    def _show(self, now: float, events: bool) -> None:
        self._publish()
        self.latch.set(self._fault(), now)
        if events and self.panel:
            self.panel.notify()

    def _publish(self) -> None:
        """A new status every time: Klipper sends what differs from the one it had before"""
        now, core, sensor = self.reactor.monotonic(), self.core.status(), self.sensor
        # Nothing has been read, and there is no clock to ask, before Klipper is ready
        age = self._age(now) if self.last_tick else None
        problem = sensor.problem(self._print_time(now)) if self.last_tick else None
        valid = self._live(age)
        heatsink, interrupted = self._heatsink(), self.recorder.interrupted()
        if not valid:
            core["actions"] = [a for a in core["actions"] if a not in ("start", "manual")]
        if interrupted and core["state"] != FAULT and "acknowledge" not in core["actions"]:
            core["actions"].append("acknowledge")
        status = {
            **core,
            "contactor": self.power.closed,
            "duty": self.power.duty,
            "heatsink_c": None if heatsink is None else round(heatsink, 1),
            "heatsink_warn": heatsink is not None and heatsink > self.limits.heatsink_warn_c,
            "tick_mono_s": self.last_tick,
            "boot_id": self.boot_id,
            "sensor": {
                "valid": valid,
                "age_s": None if age is None else round(age, 2),
                "bad_readings": sensor.bad_readings,
                "rewrites": sensor.rewrites,
                "problem": problem,
            },
            "release": self.release,
            "ended_by": self.ended_by,
            "limits": self.limits.shown(),
            "record": self.recorder.status(),
            "interrupted": interrupted,
            "events": list(self.events),
            "host": None,
            "cones": None,
            "forecast": None,
        }
        json.dumps(status, allow_nan=False)  # what can't be encoded would shut Klipper down
        self.status = status

    def get_status(self, eventtime: float) -> dict[str, Any]:
        return self.status

    def _fault(self) -> Fault | None:
        """Not from the core's status, which may be what is broken"""
        code, text = self.core.fault_code, self.core.fault_text
        return None if code is None or text is None else (code, text)

    # ---- commands

    def abort(self, reason: str = "panel") -> Reply:
        """Always accepted, and never waits for anything"""
        self.stops += 1
        try:
            try:
                self.core.abort(reason)
            except Exception:
                logging.exception("kiln: abort")
                self.core.fault("internal", FAULTS["internal"])
            self._follow(self.reactor.monotonic())
        except Exception:
            # Heat may still be on. Shutting Klipper down makes the boards turn it off
            logging.exception("kiln: abort")
            self.printer.invoke_shutdown("The kiln module could not stop the firing")
            return failed(self.core.change, "internal", BUG)
        return done(self.core.change)

    def _turned_off(self) -> None:
        """TURN_OFF_HEATERS, or Mainsail's cooldown button"""
        self.stops += 1
        if self.heating:
            self.abort("heaters_off")

    def command(self, name: str, given: dict[str, Any], source: str = "panel") -> Reply:
        """Never raises: an error that got out of a web endpoint would shut Klipper down"""
        if name == "abort":
            return self.abort(source)
        try:
            args = arguments(name, given, as_text=source == "console")
            if name in FIRING:
                self._expect(args.get("expect_change"))
                if name not in ("start", "save_changes"):  # these look again after a wait
                    args.pop("expect_change", None)
            extra = getattr(self, f"_do_{name}")(**args)
            if name in FIRING:
                self._follow(self.reactor.monotonic())
            return done(self.core.change, extra)
        except Refused as e:
            return failed(self.core.change, "refused", str(e))
        except (Failed, ProgramError) as e:
            return failed(self.core.change, e.code, e.text, e.problems)
        except RecordError as e:
            return failed(self.core.change, e.code, e.text)
        except Exception:
            logging.exception("kiln: command %s %s", name, given)
            return failed(self.core.change, "internal", BUG)

    def _endpoint(self, name: str) -> Callable[[Any], None]:
        def handle(request: Any) -> None:
            try:
                reply = self.command(name, request.params, "web")
                json.dumps(reply, allow_nan=False)
            except Exception:
                logging.exception("kiln: web command %s", name)
                reply = failed(self.core.change, "internal", BUG)
            with suppress(Exception):
                request.send(reply)

        return handle

    def _gcode(self, name: str) -> Callable[[Any], None]:
        def handle(gcmd: Any) -> None:
            given = {k.lower(): v for k, v in gcmd.get_command_parameters().items()}
            reply = self.command(name, given, "console")
            if not reply["ok"]:
                raise gcmd.error("\n".join([reply["error"]["text"], *reply["error"]["problems"]]))

        return handle

    def _expect(self, change: int | None) -> None:
        if change not in (None, self.core.change):
            raise Failed("stale", STALE)

    def _when_done(self, future: Future[Any], callback: Callable[[float], None]) -> None:
        """Calls back in the main thread"""

        def pass_on(future: Future[Any]) -> None:
            with suppress(Exception):  # Klipper may be gone by now
                self.reactor.register_async_callback(callback)

        future.add_done_callback(pass_on)

    def _wait[T](self, future: Future[T]) -> T:
        """Lets Klipper carry on while the card is busy, but not for ever"""
        arrived = self.reactor.completion()
        self._when_done(future, lambda e: arrived.complete(True))
        if not arrived.wait(self.reactor.monotonic() + DISK_WAIT_S):
            raise Failed("internal", "The card is not responding, so this may not have been done")
        return future.result()

    # Firing commands

    def _begin(self, start: Callable[[], None], file_digest: str = "") -> None:
        now = self.reactor.monotonic()
        if self.leaving or self.printer.is_shutdown():
            raise Refused("Klipper is restarting")
        if self.panel and self.panel.front_down:
            raise Refused("The front stop button is pressed")
        if self.core.state not in (*HEATING, FAULT) and not self._live(self._age(now)):
            raise Refused("No thermocouple reading")
        self._follow(now)  # what is left of the last firing goes in its own record
        interrupted = self.recorder.interrupted()
        try:
            start()
        except Refused:
            raise
        except Exception:
            self.core.fault("internal", FAULTS["internal"])
            self._follow(now)
            raise
        program = self.core.program
        assert program
        self.file_digest = file_digest
        same = interrupted and interrupted["program"] == program["id"]
        self.recorder.begin(
            now,
            dict(program),
            self.core.start_segment or 1,
            {"release": self.release, "limits": self.limits.shown()},
            interrupted["record_id"] if interrupted and same else None,
        )

    def _do_start(
        self,
        program: str,
        segment: int = 1,
        rev: int | None = None,
        digest: str | None = None,
        expect_change: int | None = None,
    ) -> None:
        stops = self.stops
        read = self.worker.submit(lambda: self.library.load_fresh(program, rev, digest))
        fresh = self._wait(read)
        self._expect(expect_change)
        if self.stops != stops:
            raise Refused("Stopped before it began")
        self._begin(lambda: self.core.start(fresh, segment), _digest(fresh))

    def _do_manual(self, target_c: float, hold_s: float | None = None) -> None:
        self._begin(lambda: self.core.manual(target_c, hold_s))

    def _do_pause(self) -> None:
        self.core.pause()

    def _do_resume(self) -> None:
        self.core.resume()

    def _do_skip(self) -> None:
        self.core.skip()

    def _do_adjust_hold(self, delta_s: float) -> None:
        self.core.adjust_hold(delta_s)

    def _do_adjust_target(self, delta_c: float) -> None:
        self.core.adjust_target(delta_c)

    def _do_acknowledge(self) -> None:
        self.core.acknowledge(interrupted=self.recorder.interrupted() is not None)

    def _do_clear_fault(self) -> None:
        self.core.clear_fault()

    def _do_save_changes(self, expect_change: int | None = None) -> dict[str, Any]:
        core, library = self.core, self.library
        id = core.program["id"] if core.program else None
        if id is None or core.rev is None or not core.changed():
            raise Refused("There are no changes to save")
        if self.saving:
            raise Refused("The last changes are still being saved")
        rev, file_digest, started = core.rev, self.file_digest, core.started_change
        plan = [s.copy() for s in core.plan]
        job = self.worker.submit(lambda: library.save_changes(id, rev, file_digest, plan))
        self.saving = job

        def saved(eventtime: float = 0.0) -> None:
            """Also when the card was so slow that the reply had to say so"""
            if self.saving is not job:
                return
            self.saving = None
            if not job.exception():
                program = job.result()
                core.mark_saved(program["rev"] or 0, plan, started)
                if core.started_change == started:
                    self.file_digest = _digest(program)
                self._publish()

        self._when_done(job, saved)
        program = self._wait(job)
        saved()
        return {"rev": program["rev"]}

    # Programs and records

    def _do_programs(self) -> dict[str, Any]:
        def job() -> dict[str, Any]:
            self.library.reload()
            return {"programs": self.library.list_summary(), "bad": self.library.list_bad()}

        return self._wait(self.worker.submit(job))

    def _do_program_get(self, id: str) -> dict[str, Any]:
        program = self._wait(self.worker.submit(lambda: self.library.load_fresh(id)))
        return {"program": program, "digest": _digest(program)}

    def _do_program_save(self, program: Any) -> dict[str, Any]:
        return {"program": self._wait(self.worker.submit(lambda: self.library.save(program)))}

    def _do_program_delete(self, id: str, rev: int) -> None:
        self._wait(self.worker.submit(lambda: self.library.delete(id, rev)))

    def _do_record_notes(self, id: int, **notes: Any) -> dict[str, Any]:
        return {"rev": self._wait(self.recorder.save_notes(id, notes))}

    def _do_record_delete(self, id: int) -> None:
        self._wait(self.recorder.delete(id))

    def _do_set_clock(self, unix: float) -> dict[str, Any]:
        source = self.recorder.set_clock(self.reactor.monotonic(), unix)
        if source is None:
            raise Failed("bad_request", "That time can't be right")
        return {"clock": source}


_digest = digest  # `start` has an argument of that name


def _release() -> str:
    try:
        return RELEASE_FILE.read_text(encoding="utf-8").strip() or "dev"
    except OSError:
        return "dev"
