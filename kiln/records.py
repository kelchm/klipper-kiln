"""Firing records: one append-only file per firing, its notes, the index, and the reader.

The format and its rules are in docs/contract.md, section 6. No Klipper imports.

Three parts:
- `Log`, `parse`, `digest`: what a file's lines mean. The writer feeds the same `Log`
  line by line, so what it writes and what a reader works out cannot differ.
- `Disk`: the only code that writes files, in its own thread.
- `Recorder`: what the Klipper layer calls. Its firing calls only add to memory, never raise and
  never wait for the card.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import itertools
import json
import logging
import math
import os
import re
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Concatenate

from .core.files import sync_folder, write_synced

SAMPLE_S = 10
SYNC_S = 60  # forced to the card at least this often
DETAIL_S = 120  # one-second history written after a fault or an abort
COOL_C = 60.0  # the record ends below this, once heating is over
MAX_COOL_S = 72 * 3600
CLOCK_CHECK_S = 10
CLOCK_MOVED_S = 2.0
BUFFER_MAX = 2_000_000  # about three long firings
BUFFER_EVENTS = 200_000  # the last part of it is kept for events, and a tenth of that for ENDINGS
RETRY_S = 30.0
STALLED_S = 10.0  # one write taking longer than this is reported
OWNER_WAIT_S = 5.0  # how long a new recorder waits for the last one's thread to finish
COLS = ["t", "temp", "setpoint", "duty", "heatsink"]
CLOCK_RANK = {"unset": 0, "rtc": 1, "browser": 2, "ntp": 3}
CLOCK_MIN, CLOCK_MAX = 1.7e9, 4.1e9
RESTARTS = ("restart", "klipper_shutdown")
ENDINGS = {"heating_done", "faulted", "aborted", "restarted", "end"}
CONES = {f"0{n}" for n in range(1, 23)} | {str(n) for n in range(1, 11)}
BENDS = {"standing", "1", "2", "3", "4", "5", "6", "flat"}
SUMMARY = ("outcome", "peak", "peak_t", "heating_s", "total_s", "on_s")
NO_NOTES: dict[str, Any] = {"title": "", "cones": [], "exclude": False}
SYNCED_FILE = "/run/systemd/timesync/synchronized"
BOOT_FILE = "/proc/sys/kernel/random/boot_id"

Line = dict[str, Any] | list[Any]
Clock = Callable[[float], tuple[float, str]]
_sync_folder = sync_folder  # replaced in tests


def _num(v: Any) -> bool:
    try:
        return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)
    except OverflowError:  # a whole number too big for a float
        return False


def _whole(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _not_json(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def loads(raw: str | bytes) -> Any:
    return json.loads(raw, parse_constant=_not_json)


# ---- Reading


@dataclass
class Session:
    """From `begin` or a `restarted` to the next one: a stretch on one monotonic clock"""

    t: float
    boot: str
    mono: float
    offset: float = 0.0  # unix - t
    src: str | None = None
    shift: float = 0  # what a power cut adds to every t in it
    gap_known: bool = True  # False: the gap before it was "at least" this long


class Log:
    """What a record's lines add up to"""

    def __init__(self) -> None:
        self.head: dict[str, Any] | None = None
        self.end: dict[str, Any] | None = None
        self.sessions: list[Session] = []
        self.last_t: float = 0
        self.last_sample_t: float = 0
        self.outcome: str | None = None
        self.stopped_t: float | None = None  # when heating ended
        self.peak: float | None = None
        self.peak_t: float | None = None
        self.duty_percent = 0  # summed as whole numbers, so the order can't matter
        # The state when heating ended, for the interrupted firing on the start-up screen
        self.segment: int | None = None
        self.last_temp: float | None = None
        self.ended_by: str | None = None
        self.ended_in = 0  # how many sessions there were
        self.acknowledged = False

    def add(self, line: Line) -> None:
        if isinstance(line, list):
            t, temp, _, duty = line[:4]
            self.last_t = max(self.last_t, t)
            self.last_sample_t = t
            self.duty_percent += round((duty or 0) * 100)
            if temp is not None:
                if self.peak is None or temp > self.peak:
                    self.peak, self.peak_t = temp, t
                if self.stopped_t is None:
                    self.last_temp = temp
            return
        kind = line["e"]
        self.last_t = max(self.last_t, line["t"])
        if self.stopped_t is None:
            if _whole(line.get("segment")):
                self.segment = line["segment"]
            if _num(line.get("temp_c")):
                self.last_temp = line["temp_c"]
        if kind == "heating_done":
            self._stop("finished", line["t"])
        elif kind == "faulted":
            self._stop("fault", line["t"])
        elif kind == "aborted":
            restart = line.get("reason") in RESTARTS
            self._stop("interrupted" if restart else "aborted", line["t"], line.get("reason"))
        elif kind == "restarted":
            self._stop("interrupted", self.last_sample_t, line.get("ended_by"))
            self._session(line)
        elif kind == "begin":
            self.head = self.head or line
            self._session(line)
        elif kind == "clock":
            self._clock(line)
        elif kind == "acknowledged":
            self.acknowledged = True
        elif kind == "end" and self.end is None:
            self.end = line
            self.close(line.get("why"))

    def _stop(self, outcome: str, t: float, ended_by: str | None = None) -> None:
        """Only the first thing that ends the heating counts"""
        if self.stopped_t is None:
            self.outcome, self.stopped_t, self.ended_by = outcome, t, ended_by
            self.ended_in = len(self.sessions)

    def close(self, why: str | None) -> None:
        if why in ("restart", "superseded"):
            self._stop("interrupted", self.last_sample_t)

    def _session(self, line: dict[str, Any]) -> None:
        mono = line["mono"] if _num(line.get("mono")) else 0.0
        self.sessions.append(Session(line["t"], str(line.get("boot")), mono))

    def _clock(self, line: dict[str, Any]) -> None:
        if not self.sessions or line.get("src") not in CLOCK_RANK or not _num(line.get("unix")):
            return
        here = self.sessions[-1]
        if here.src is None or CLOCK_RANK[line["src"]] >= CLOCK_RANK[here.src]:
            here.offset, here.src = line["unix"] - line["t"], line["src"]

    def date(self) -> tuple[float | None, str | None]:
        """When it started, and how we know"""
        for s in self.sessions:
            if s.src not in (None, "unset"):
                return round(s.offset, 1), s.src
        if self.sessions and self.sessions[0].src:
            return round(self.sessions[0].offset, 1), "unset"
        return None, None

    def summary(self) -> dict[str, Any]:
        stopped = self.last_sample_t if self.stopped_t is None else self.stopped_t
        return {
            "outcome": self.outcome,
            "peak": None if self.peak is None else round(self.peak, 1),
            "peak_t": self.peak_t,
            "heating_s": round(stopped),
            "total_s": round(self.last_sample_t),
            "on_s": round(self.duty_percent * SAMPLE_S / 100),
        }

    def interruption(self, rid: int) -> dict[str, Any] | None:
        """The status object of section 2, for a record that is still open"""
        if self.head is None or self.outcome not in (None, "interrupted") or self.acknowledged:
            return None
        program = self.head["program"]
        return {
            "record_id": rid,
            "program": program.get("id"),
            "name": program["name"],
            "cone": program.get("cone"),
            "segment": self.segment or self.head.get("start_segment") or 1,
            "elapsed_s": self.summary()["heating_s"],
            "last_temp_c": self.last_temp,
            "ended_by": self.ended_by or "power_or_crash",
        }


@dataclass
class Record:
    """One firing on one time axis"""

    log: Log
    samples: list[list[Any]]
    events: list[dict[str, Any]]
    gaps: list[list[float]]
    skipped: int
    started: float | None
    clock: str | None
    plan: list[dict[str, Any]]  # the program as fired


def _usable(line: Any) -> bool:
    if isinstance(line, list):
        return (
            len(line) >= len(COLS)
            and _num(line[0])
            and all(v is None or _num(v) for v in line[1 : len(COLS)])
        )
    return isinstance(line, dict) and isinstance(line.get("e"), str) and _num(line.get("t"))


def parse(data: bytes) -> tuple[list[Line], int]:
    """The lines that can be read, and how many could not"""
    lines: list[Line] = []
    skipped = 0
    for raw in data.split(b"\n"):
        if not raw:
            continue
        try:
            line = loads(raw)
        except (ValueError, RecursionError):
            line = None
        if _usable(line):
            lines.append(line)
        else:
            skipped += 1
    return lines, skipped


def digest(lines: list[Line], skipped: int = 0) -> Record:
    log = Log()
    placed: list[tuple[int, Line]] = []
    for line in lines:
        log.add(line)
        placed.append((len(log.sessions) - 1, line))
    for before, after in itertools.pairwise(log.sessions):
        after.shift = before.shift
        after.gap_known = after.boot == before.boot
        trusted = not {before.src, after.src} & {None, "unset"}
        if not after.gap_known and trusted:
            after.shift = max(0, round(after.offset - before.offset + before.shift, 1))
            after.gap_known = True

    def at(session: int, t: float) -> float:
        return round(t + (log.sessions[session].shift if session >= 0 else 0), 1)

    samples = [[at(i, x[0]), *x[1:]] for i, x in placed if isinstance(x, list)]
    events = [{**x, "t": at(i, x["t"])} for i, x in placed if isinstance(x, dict)]
    gaps = [[a[0], b[0]] for a, b in itertools.pairwise(samples) if b[0] - a[0] > 3 * SAMPLE_S]
    program = log.head.get("program") if log.head else None
    plan = program.get("segments", []) if isinstance(program, dict) else []
    for e in events:
        if e["e"] == "adjusted" and isinstance(e.get("plan"), list):
            plan = e["plan"]
    return Record(log, samples, events, gaps, skipped, *log.date(), plan)


def read(path: str) -> Record:
    with open(path, "rb") as f:
        return digest(*parse(f.read()))


def _ends_of(path: str) -> list[Line]:
    """The first line and the last few, without reading the middle: a slow Pi has to do this for
    every record at startup."""
    with open(path, "rb") as f:
        first = f.readline()
        size = os.fstat(f.fileno()).st_size
        at = max(len(first), size - 4096)
        f.seek(at)
        rest = f.read()
    if at > len(first):
        rest = rest[rest.find(b"\n") + 1 :]
    return parse(first + rest)[0]


def _entry(
    rid: int,
    head: dict[str, Any] | None,
    summary: dict[str, Any] | None = None,
    started: float | None = None,
    clock: str | None = None,
) -> dict[str, Any]:
    """A line of the logbook, without the notes. No `head` means the file can't be read, no
    `summary` that it is still open."""
    program = head["program"] if head else {}
    return {
        "id": rid,
        "program": program.get("id"),
        "name": program.get("name", ""),
        "cone": program.get("cone"),
        "continues": head.get("continues") if head else None,
        **dict.fromkeys(SUMMARY),
        "outcome": "open" if head else "unreadable",
        **({k: summary[k] for k in SUMMARY} if summary else {}),
        "started": started,
        "clock": clock,
    }


# ---- Notes


class RecordError(Exception):
    """Why an owner's command was refused. `code` is one of the contract's error codes."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code, self.text = code, text


def _text(v: Any, most: int) -> bool:
    return isinstance(v, str) and len(v) <= most


def _cone(v: Any) -> bool:
    return (
        isinstance(v, dict)
        and set(v) == {"shelf", "cone", "bend"}
        and _text(v["shelf"], 24)
        and isinstance(v["cone"], str)
        and v["cone"] in CONES
        and isinstance(v["bend"], str)
        and v["bend"] in BENDS
    )


NOTES: dict[str, tuple[Callable[[Any], bool], str]] = {
    "rev": (lambda v: _whole(v) and v >= 0, "must be a whole number"),
    "title": (lambda v: _text(v, 80), "must be text, up to 80 characters"),
    "load": (lambda v: _text(v, 4000), "must be text, up to 4000 characters"),
    "notes": (lambda v: _text(v, 4000), "must be text, up to 4000 characters"),
    "started": (
        lambda v: v is None or (_num(v) and 0 <= v <= CLOCK_MAX),
        "must be a Unix time, or null",
    ),
    "cones": (
        lambda v: isinstance(v, list) and len(v) <= 24 and all(_cone(x) for x in v),
        "must be up to 24 witness cones, each with a shelf, a cone and a bend",
    ),
    "exclude": (lambda v: isinstance(v, bool), "must be true or false"),
}


def notes_problem(notes: Any) -> str | None:
    if not isinstance(notes, dict):
        return "The notes must be an object"
    for name in notes:
        if name not in NOTES:
            return f"Unknown field {name!r}"
    for name, (allowed, rule) in NOTES.items():
        if name not in notes:
            return f"{name} is missing"
        if not allowed(notes[name]):
            return f"{name} {rule}"
    return None


def _read_notes(path: str) -> dict[str, Any] | None:
    """None if there are none, or they are damaged. A damaged file counts as rev 0, so it can be
    replaced."""
    try:
        with open(path, "rb") as f:
            notes = loads(f.read())
    except (FileNotFoundError, ValueError, RecursionError):
        return None
    return notes if notes_problem(notes) is None else None


# ---- Writing


def begin_line(
    rid: int,
    program: dict[str, Any],
    start_segment: int,
    continues: int | None,
    boot: str,
    mono: float,
    unix: float,
    src: str,
    info: dict[str, Any],
) -> dict[str, Any]:
    return {
        "v": 1,
        "id": rid,
        "t": 0,
        "e": "begin",
        "cols": COLS,
        "sample_s": SAMPLE_S,
        "program": program,
        "start_segment": start_segment,
        "continues": continues,
        "boot": boot,
        "mono": mono,
        "unix": unix,
        "clock_src": src,
        "info": info,
    }


def end_line(log: Log, why: str, t: float | None = None) -> dict[str, Any]:
    """Closes the log. The line still has to be added to it."""
    log.close(why)
    started, src = log.date()
    return {
        "t": log.last_t if t is None else t,
        "e": "end",
        "why": why,
        "summary": log.summary(),
        "started": started,
        "src": src,
    }


def _reason(e: Exception) -> str:
    return (e.strerror if isinstance(e, OSError) else None) or str(e) or type(e).__name__


def _log(text: str, *args: Any, exc: Exception | None = None) -> None:
    """A log that can't be written must not stop a firing or the disk thread"""
    with contextlib.suppress(Exception):
        level = logging.ERROR if exc else logging.WARNING
        logging.log(level, "kiln records: " + text, *args, exc_info=exc)


def put(*files: tuple[str, bytes]) -> None:
    """Puts files of one folder in place, in this order, once all of them are safely on the card.
    Each replaces the old one in one step, so a reader or a power cut never sees half of it."""
    try:
        for path, data in files:
            write_synced(path + ".tmp", data)
        for path, _ in files:
            os.replace(path + ".tmp", path)
    except OSError:
        for path, _ in files:
            with contextlib.suppress(OSError):
                os.unlink(path + ".tmp")  # a full card needs the space
        raise
    _sync_folder(os.path.dirname(files[0][0]))


def write_json(path: str, value: Any) -> None:
    put((path, dumps(value).encode()))


@dataclass
class _Append:
    path: str
    data: bytes
    sync: bool = True
    spare: int = 0  # it is refused unless this much of the buffer stays free
    create: bool = False
    then: Callable[[], None] | None = None  # once written, on the disk thread
    taken: bool = False


# Which `Disk` may write to a folder. Klipper restarts inside the same process, so a thread that is
# stuck in a write can outlive its recorder, and finish that write after the next one has begun
_owners: weakref.WeakValueDictionary[str, Disk] = weakref.WeakValueDictionary()
_owners_lock = threading.Lock()


class Disk:
    """Writes everything, from one thread, and only while it owns the folder.

    Appends keep their order and are retried until they work. Bytes stay in memory until they
    have been forced to the card, and are written at a fixed place in the file. So whatever fails,
    even the forcing itself, writing them again changes nothing that was already right.
    """

    def __init__(self, folder: str, after: Callable[[], None], threaded: bool = True) -> None:
        self.folder = folder
        self.real = os.path.realpath(folder)
        self.after = after  # runs at the end of every round
        self.pwrite: Callable[[int, bytes, int], int] = os.pwrite  # replaced in tests
        self.fsync: Callable[[int], None] = os.fsync
        self.error: str | None = None
        self.lost: str | None = None  # why something will never be in the file, since `begin`
        self.appends: deque[_Append] = deque()
        self.jobs: deque[tuple[Future[Any], Callable[[], Any]]] = deque()  # never wait for appends
        self.messages: deque[Callable[[], None]] = deque(maxlen=20)  # for the log
        self.lock = threading.Lock()
        self.queued = 0  # bytes in `appends` not yet taken into `data`
        self.path: str | None = None
        self.fd = -1
        self.base = 0  # size of the file up to which it is safely on the card
        self.data = bytearray()  # what comes after that
        self.written = 0  # how much of `data` the file already has
        self.busy_since: float | None = None
        self.closing = self.abandoned = False
        self.wake = threading.Event()
        self.started = False
        self.gone = threading.Event()  # it will never write again
        self.thread: threading.Thread | None = None
        if threaded:
            self.thread = threading.Thread(target=self._run, name="kiln records", daemon=True)

    def claim(self) -> bool:
        """Makes this the only one that may write to the folder. False if the last one is stuck."""
        until = time.monotonic() + OWNER_WAIT_S
        while True:
            with _owners_lock:
                last = _owners.get(self.real)
                if last is None or last.thread is None:
                    if last:  # it has no thread, so it can't be in the middle of anything
                        last.closing = last.abandoned = True
                    _owners[self.real] = self
                    return True
            if not last.gone.wait(until - time.monotonic()):
                return False

    def leave(self) -> None:
        """Lets the next one have the folder"""
        with _owners_lock:
            if _owners.get(self.real) is self:
                del _owners[self.real]
        self.gone.set()

    def start(self) -> None:
        if self.thread:
            self.thread.start()
        self.started = True
        self.kick()

    # From any thread

    def append(self, op: _Append) -> bool:
        """False if there was no room for it. Then it counts as lost."""
        lost = None
        with self.lock:  # one step, so what fits can't stop fitting before it is in
            if self.closing:
                lost = "Recording was closed"
            elif self.queued + len(self.data) + len(op.data) > BUFFER_MAX - op.spare:
                lost = "There was no room left in memory, so part of the recording is lost"
            else:
                self.queued += len(op.data)
                self.appends.append(op)
        if lost and not self.lost:
            self.lost = lost
            self.say("%s", lost)
        self.kick()
        return not lost

    def run(self, future: Future[Any], job: Callable[[], Any]) -> None:
        with self.lock:
            if self.closing:
                raise RecordError("refused", "Recording was closed")
            self.jobs.append((future, job))
        self.kick()

    def say(self, text: str, *args: Any, exc: Exception | None = None) -> None:
        """Logs from the disk thread: the log may be on the same card"""
        self.messages.append(functools.partial(_log, text, *args, exc=exc))

    def kick(self) -> None:
        if not self.started:
            return
        if self.thread is None:
            self._round()
        else:
            self.wake.set()

    @property
    def held(self) -> int:
        """Bytes in memory: those waiting, and those written but not yet forced to the card"""
        with self.lock:
            return self.queued + len(self.data)

    @property
    def unsaved(self) -> int:
        return max(0, self.held - self.written)

    @property
    def stalled(self) -> bool:
        since = self.busy_since
        return since is not None and time.monotonic() - since > STALLED_S

    def close(self, timeout: float) -> None:
        if not self.started:
            return
        with self.lock:
            self.closing = True  # no new jobs after this
        if self.thread is None:
            if not self.abandoned:
                self._round()
                self._finish()
        else:
            self.wake.set()
            self.thread.join(timeout)
        # A thread that is stuck keeps the folder until it wakes up, and then does nothing more
        with self.lock:
            self.abandoned = True
        self._refuse_jobs()

    # On the disk thread

    def _run(self) -> None:
        try:
            last = False
            while not last:
                last = self.closing  # one whole round after this, for whatever came just before it
                if not last:
                    self.wake.wait(RETRY_S if self.error else None)
                self.wake.clear()
                self._round()
        finally:
            self._finish()

    def _finish(self) -> None:
        try:
            self._drop_file()
        except OSError as e:
            _log("can't close the file", exc=e)
        finally:
            self._refuse_jobs()
            self.leave()

    def _round(self) -> None:
        self.busy_since = time.monotonic()
        error = None
        for step in (self._log_all, self._append_all, self._run_jobs, self.after):
            if self.abandoned:
                break
            try:
                step()
            except Exception as e:
                if self.error is None and error is None:
                    _log("can't write", exc=e)
                error = error or _reason(e)
        self.error = error
        self.busy_since = None

    def _log_all(self) -> None:
        while self.messages:
            self.messages.popleft()()

    def _run_jobs(self) -> None:
        while True:
            with self.lock:
                if self.abandoned or not self.jobs:
                    return
                future, job = self.jobs.popleft()
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = job()
            except RecordError as e:
                future.set_exception(e)
            except Exception as e:
                _log("command failed", exc=e)
                future.set_exception(RecordError("internal", f"Can't write: {_reason(e)}"))
            else:
                future.set_result(result)

    def _refuse_jobs(self) -> None:
        """Nobody may be left waiting for a job that will never run"""
        with self.lock:
            left = list(self.jobs)
            self.jobs.clear()
        for future, _ in left:
            if future.set_running_or_notify_cancel():
                future.set_exception(RecordError("refused", "Recording was closed"))

    def _append_all(self) -> None:
        while self.appends and not self.abandoned:
            op = self.appends[0]
            if op.path != self.path:
                self._settle()
                try:
                    self._open(op)
                except FileNotFoundError:
                    if op.create or not os.path.isdir(self.folder):
                        raise
                    self._skip(op)
                    continue
            if not op.taken:
                self._take(op)
            self._write()
            if op.sync:
                self._settle()  # before the next line, which may not fit on the card
            if op.then:
                op.then()
            self.appends.popleft()

    def _take(self, op: _Append) -> None:
        with self.lock:  # or its bytes would count twice for a moment
            self.data += op.data
            self.queued -= len(op.data)
            op.taken = True

    def _skip(self, op: _Append) -> None:
        """There is no file to add to"""
        name = os.path.basename(op.path)
        if not os.path.exists(os.path.join(self.folder, "deleted", name)):
            self.lost = self.lost or f"{name} is gone, so part of the recording is lost"
            _log("%s is gone", name)
        with self.lock:
            self.queued -= len(op.data)
        self.appends.popleft()

    def _open(self, op: _Append) -> None:
        self._drop_file()
        # A new firing must never add to an old one's file
        flags = os.O_RDWR | (os.O_CREAT | os.O_EXCL if op.create else 0)
        fd = os.open(op.path, flags, 0o644)
        size = os.fstat(fd).st_size
        torn = size > 0 and os.pread(fd, 1, size - 1) != b"\n"  # the power was cut mid-line
        self.fd, self.path, self.base = fd, op.path, size
        self.data += b"\n" * torn

    def _drop_file(self) -> None:
        if self.path is not None:
            os.close(self.fd)
        self.path, self.base, self.written = None, 0, 0
        self.data.clear()

    def _write(self) -> None:
        while self.written < len(self.data):
            if self.abandoned:
                raise OSError("Recording was closed")
            rest = bytes(self.data[self.written :])
            n = self.pwrite(self.fd, rest, self.base + self.written)
            if n <= 0:
                raise OSError("Nothing was written")
            self.written += n

    def _settle(self) -> None:
        """Forces the file to the card"""
        if self.path is None or not self.data:
            return
        self._write()
        try:
            self.fsync(self.fd)
            if self.base == 0:
                _sync_folder(self.folder)  # the file's name
        except OSError:
            self.written = 0  # Linux may have thrown the unforced bytes away: write them again
            raise
        self.base += len(self.data)
        self.data.clear()
        self.written = 0


# ---- Recording


class SystemClock:
    """The Pi's time, and where it came from. Looking that up needs the disk, so `look` does it
    ahead of time."""

    def __init__(self) -> None:
        self.src = "unset"

    def __call__(self, mono: float) -> tuple[float, str]:
        return time.time(), self.src

    def look(self) -> None:
        if os.path.exists(SYNCED_FILE):
            self.src = "ntp"
        else:
            self.src = "rtc" if os.path.exists("/dev/rtc0") else "unset"


def system_boot() -> str:
    try:
        with open(BOOT_FILE, encoding="ascii") as f:
            return f.read().strip()
    except OSError:
        return "unknown"


def _reading(v: Any, digits: int) -> float | None:
    return round(v, digits) if _num(v) else None


@dataclass
class _Active:
    """The firing being recorded"""

    rid: int
    mono0: float  # the monotonic time at which t is 0
    log: Log
    since: float = 0  # the t at which this run began to record it
    clock_offset: float = 0.0  # unix - mono
    clock_src: str | None = None
    # The 10 s being averaged, which end at `due`
    due: int = 0
    sync_due: float = 0  # the first sample from here on is forced to the card
    setpoint: float | None = None
    heatsink: float | None = None
    last_row_temp: float | None = None  # of the last sample there was room for
    # One-second history: temperature and duty by the second they fell in, which ends at the key,
    # as a sample's 10 s end at its t. Samples are averages of these, so the two always agree
    detail: dict[int, tuple[float | None, float]] = field(default_factory=dict)
    detail_due: bool = False
    ticked: float | None = None  # the t of the last tick

    def __post_init__(self) -> None:
        self.due = math.ceil(self.since / SAMPLE_S) * SAMPLE_S
        self.sync_due = math.ceil(self.since / SYNC_S) * SYNC_S


def _guarded[**P, R](
    call: Callable[Concatenate[Recorder, P], R],
) -> Callable[Concatenate[Recorder, P], R | None]:
    """The firing must never notice a mistake in here"""

    @functools.wraps(call)
    def guarded(self: Recorder, /, *args: P.args, **kwargs: P.kwargs) -> R | None:
        if self.disabled:
            return None
        try:
            return call(self, *args, **kwargs)
        except Exception as e:
            if self.bug is None:
                self.disk.say("%s failed", call.__name__, exc=e)
            self.bug = f"{call.__name__}: {_reason(e)}"
            return None

    return guarded


def numbers(folder: str) -> tuple[int, list[int]]:
    """The next free number, and the firings there are, oldest first"""
    here = os.listdir(folder)
    try:
        gone = os.listdir(os.path.join(folder, "deleted"))
    except FileNotFoundError:
        gone = []
    used = [int(m[1]) for n in here + gone if (m := re.match(r"(\d{4,})\.", n))]
    found = [int(m[1]) for n in here if (m := re.fullmatch(r"(\d{4,})\.jsonl", n))]
    return max(used, default=0) + 1, sorted(x for x in found if x and f"{x:04d}.jsonl" in here)


class Recorder:
    """Call everything from Klipper's main thread. `mono` is always `reactor.monotonic()`.

    Only the constructor may wait for the card: it runs before Klipper is ready.
    """

    def __init__(
        self,
        folder: str,
        clock: Clock | None = None,
        boot: str | None = None,
        threaded: bool = True,
    ) -> None:
        self.folder = os.path.abspath(folder)
        self.system_clock = SystemClock()
        self.clock = clock or self.system_clock
        self.boot = boot or system_boot()
        self.bug: str | None = None
        self.disabled = False
        self.next_id = 1
        self.lock = threading.Lock()  # for `active` and `pending`. Never held while writing
        self.active: _Active | None = None
        # Left open by an earlier run. Decided at the first good reading: carry on, or close it
        self.pending: tuple[int, Log] | None = None
        self.interruption: dict[str, Any] | None = None
        self.browser_offset: float | None = None  # unix - mono
        self.next_clock_check = -math.inf
        self.undated: dict[int, float] = {}  # closed since this boot: id -> mono at t 0
        # The logbook. Only the disk thread touches these once it runs
        self.entries: dict[int, dict[str, Any]] = {}
        self.notes: dict[int, dict[str, Any]] = {}
        self.deleted: set[int] = set()
        self.index_stale = True
        self.disk = Disk(self.folder, self._after_round, threaded)
        try:
            if not self.disk.claim():
                raise OSError("The recorder from before the restart is still stuck writing")
            self._scan()
            self.system_clock.look()
            self.disk.start()
        except Exception as e:
            # Without the numbers in use, a new firing could land in an old file
            _log("recording is off", exc=e)
            self.bug, self.disabled = _reason(e), True
            self.disk.leave()

    def _path(self, rid: int, end: str = ".jsonl") -> str:
        return os.path.join(self.folder, f"{rid:04d}{end}")

    # ---- Startup

    def _scan(self) -> None:
        os.makedirs(self.folder, exist_ok=True)
        self.next_id, found = numbers(self.folder)
        for rid in found:
            try:
                log = self._look(rid)
            except Exception as e:
                _log("can't read firing %d", rid, exc=e)
                self.entries[rid] = _entry(rid, None)
                continue
            if log is None:
                continue
            self.entries[rid] = _entry(rid, log.head, None, *log.date())
            if rid == found[-1]:
                self.pending = rid, log
                self.interruption = log.interruption(rid)
            else:
                self._close(rid, log, "superseded")

    def _look(self, rid: int) -> Log | None:
        """Lists one record. Returns it if it is still open."""
        with contextlib.suppress(OSError):
            if notes := _read_notes(self._path(rid, ".notes.json")):
                self.notes[rid] = notes
        lines = _ends_of(self._path(rid))
        log = digest(lines).log
        if log.end is None:
            log = read(self._path(rid)).log
        if log.head is None or not isinstance(log.head["program"]["name"], str):
            self.entries[rid] = _entry(rid, None)
            return None
        if log.end is None:
            return log
        started, clock = log.end["started"], log.end["src"]
        for x in lines:  # dated after it was closed
            if isinstance(x, dict) and x["e"] == "clock" and _num(x.get("started")):
                started, clock = x["started"], x["src"]
        self.entries[rid] = _entry(rid, log.head, log.end["summary"], started, clock)
        if clock == "unset":
            with open(self._path(rid), "rb") as f:
                data = f.read()
            if self.boot.encode() in data:  # parsing them all would be slow
                here = digest(*parse(data)).log.sessions[-1]
                if here.boot == self.boot:
                    self.undated[rid] = here.mono - here.t
        return None

    # ---- The calls of section 7

    @_guarded
    def begin(
        self,
        mono: float,
        program: dict[str, Any],
        start_segment: int,
        info: dict[str, Any],
        continues: int | None = None,
    ) -> int:
        """`program` is the whole program as started. Returns the new firing's number, or None if
        it isn't being recorded."""
        self.bug = self.interruption = self.disk.lost = None
        if self.active:
            self._end(self.active, mono, "superseded")
        if self.pending:
            old, log = self.pending
            self._now_open(None)
            self._close(old, log, "superseded")
        rid, self.next_id = self.next_id, self.next_id + 1
        unix, src = self._now(mono)
        head = begin_line(
            rid, program, start_segment, continues, self.boot, round(mono, 1), unix, src, info
        )
        head = loads(dumps(head))  # our own copy, and refused here if it isn't JSON
        a = _Active(rid, mono, Log())
        if not self._write(a, [head, self._clock_line(0, mono)], create=True, listed=True):
            raise OSError(self.disk.lost)
        self._now_open(a)
        return rid

    @_guarded
    def event(self, mono: float, event: dict[str, Any]) -> None:
        kind = event["event"]
        if kind == "acknowledged":
            self.interruption = None
        a = self.active
        if a is None and self.pending and kind == "acknowledged":
            # Before the first good reading, which may never come: goes at the end of the old run
            rid, log = self.pending
            a = _Active(rid, mono - log.last_t, log, log.last_t)
        if a is None:
            return
        t = self._reach(a, mono)
        line = {"t": t, "e": kind, **{k: v for k, v in event.items() if k != "event"}}
        if self._write(a, [line]) and kind in ("faulted", "aborted"):
            # The tick for this second comes after its events, unless Klipper is going down
            a.detail_due = True
            if a.ticked == t or event.get("reason") in RESTARTS:
                self._write_detail(a)

    @_guarded
    def tick(
        self,
        mono: float,
        temp_c: float | None,
        setpoint_c: float | None,
        duty: float,
        heatsink_c: float | None,
    ) -> None:
        """Once a second, in every state. `temp_c` is None without a new good reading,
        `setpoint_c` when not heating."""
        temp = _reading(temp_c, 4) or None  # exactly 0 is a broken sensor
        if self.pending and temp is not None:
            self._resume(mono, temp)
        if a := self.active:
            t = self._reach(a, mono)
            a.ticked = t
            second = math.ceil(t)
            if second > a.due - SAMPLE_S:  # else its sample has been written
                if temp is None and second in a.detail:
                    temp = a.detail[second][0]
                a.detail[second] = temp, _reading(duty, 4) or 0.0
            while (oldest := next(iter(a.detail))) <= second - DETAIL_S:
                del a.detail[oldest]
            a.setpoint, a.heatsink = _reading(setpoint_c, 2), _reading(heatsink_c, 1)
            if a.detail_due:
                self._write_detail(a)
            if t >= a.due:
                self._write_sample(a)
            stopped = a.log.stopped_t
            if stopped is not None:
                cool = a.last_row_temp is not None and a.last_row_temp < COOL_C
                if cool and a.log.last_sample_t >= stopped:
                    self._end(a, mono, "cool")
                elif t - stopped > MAX_COOL_S:
                    self._end(a, mono, "time_limit")
        if mono >= self.next_clock_check:
            self.next_clock_check = mono + CLOCK_CHECK_S
            self._check_clock(mono)
            self.disk.kick()  # it looks up where the time comes from, for the next check

    def interrupted(self) -> dict[str, Any] | None:
        """The firing that a restart ended. Known from startup until `begin` or an `acknowledged`
        event."""
        return self.interruption

    def status(self) -> dict[str, Any]:
        a = self.active
        error = self.disk.error or self.bug or self.disk.lost
        if error is None and self.disk.stalled:
            error = "The card is not responding"
        return {
            "id": a.rid if a else None,
            "error": error,
            "unsaved": self.disk.unsaved,
            "clock": a.clock_src if a else None,
        }

    def close(self, mono: float, timeout: float = 2.0) -> None:
        """Klipper is going away, so this may wait for the card, up to `timeout`. The record stays
        open for the next start. Always call it: Klipper restarts inside the same process."""
        if self.active and self.active.detail_due:
            self._flush_detail(mono)
        self.disk.close(timeout)

    # ---- The owner's commands. Each result arrives in a Future, from the disk thread. Give the
    # wait a time limit: a stalled card may never answer. Errors are always a RecordError.

    def save_notes(self, rid: int, notes: dict[str, Any]) -> Future[int]:
        """`notes` is every field of section 6, with the `rev` it was based on. Gives the
        new rev."""
        notes = copy.deepcopy(notes)

        def job() -> int:
            self._must_be_listed(rid)
            if problem := notes_problem(notes):
                raise RecordError("bad_request", problem)
            path = self._path(rid, ".notes.json")
            old = _read_notes(path)
            if notes["rev"] != (old["rev"] if old else 0):
                raise RecordError("conflict", "Changed somewhere else since you opened it")
            saved = {k: notes[k] for k in NOTES} | {"rev": notes["rev"] + 1}
            write_json(path, saved)
            self.notes[rid], self.index_stale = saved, True
            return int(saved["rev"])

        return self._submit(rid, job)

    def delete(self, rid: int) -> Future[None]:
        """Moves the firing to `deleted/`"""

        def job() -> None:
            self._must_be_listed(rid)
            self._must_be_closed(rid)
            into = os.path.join(self.folder, "deleted")
            os.makedirs(into, exist_ok=True)
            for end in (".jsonl", ".notes.json"):
                path = self._path(rid, end)
                with contextlib.suppress(FileNotFoundError):
                    os.replace(path, os.path.join(into, os.path.basename(path)))
            self.deleted.add(rid)
            self.entries.pop(rid, None)
            self.notes.pop(rid, None)
            self.index_stale = True
            _sync_folder(into)
            _sync_folder(self.folder)

        return self._submit(rid, job, self._must_be_closed)

    def set_clock(self, mono: float, unix: float) -> str | None:
        """A browser's time. Dates this firing and any finished since the Pi was switched on.
        Returns the source now in use, or None if that time can't be right."""
        if not _num(unix) or not CLOCK_MIN <= unix <= CLOCK_MAX:
            return None
        self.browser_offset = unix - mono
        self._check_clock(mono)
        return self._now(mono)[1]

    def _must_be_listed(self, rid: int) -> None:
        if rid not in self.entries:
            raise RecordError("not_found", f"No firing {rid}")

    def _must_be_closed(self, rid: int) -> None:
        with self.lock:
            still_open = {self.active and self.active.rid, self.pending and self.pending[0]}
        if rid in still_open:
            raise RecordError("refused", "This firing is still being recorded")

    def _submit[T](
        self, rid: int, job: Callable[[], T], check: Callable[[int], None] | None = None
    ) -> Future[T]:
        """The job may run much later. So what it is about must exist now: a number that isn't in
        use yet could belong to the next firing by then."""
        future: Future[T] = Future()
        try:
            if self.disabled:
                raise RecordError("refused", f"Recording is off: {self.bug}")
            if not _whole(rid):
                raise RecordError("bad_request", "id must be a whole number")
            if not 0 < rid < self.next_id:
                raise RecordError("not_found", f"No firing {rid}")
            if check:
                check(rid)
            self.disk.run(future, job)
        except RecordError as e:
            future.set_exception(e)
        return future

    # ---- The record being written

    def _now_open(self, a: _Active | None) -> None:
        with self.lock:
            self.active, self.pending = a, None

    def _reach(self, a: _Active, mono: float) -> float:
        """The time for a new line. Finishes the sample that ended before it, so lines stay in
        order."""
        t = max(round(mono - a.mono0, 1), a.log.last_t)
        if t > a.due:
            self._write_sample(a)
            a.due = math.ceil(t / SAMPLE_S) * SAMPLE_S
        return t

    def _write_sample(self, a: _Active) -> None:
        window = range(a.due - SAMPLE_S + 1, a.due + 1)
        found = [a.detail[x] for x in window if x in a.detail]
        if not found:
            return
        temps = [x[0] for x in found if x[0] is not None]
        temp = _reading(sum(temps) / len(temps), 2) if temps else None
        duty = sum(x[1] for x in found) / len(found)
        row = [a.due, temp, a.setpoint, round(duty, 2), a.heatsink]
        # Counted in t, not from the last time: ticks a little early would make that 70 s
        sync = a.due >= a.sync_due
        if sync:
            a.sync_due = (a.due // SYNC_S + 1) * SYNC_S
        a.due += SAMPLE_S
        if self._write(a, [row], sync=sync):
            a.last_row_temp = temp

    def _write_detail(self, a: _Active) -> None:
        a.detail_due = False
        if a.detail:
            first, last = min(a.detail), max(a.detail)
            found = [a.detail.get(x, (None, None)) for x in range(first, last + 1)]
            temps, duties = [_reading(x[0], 2) for x in found], [_reading(x[1], 2) for x in found]
            line = {"t": last, "e": "detail", "dt": 1, "temp": temps, "duty": duties}
            self._write(a, [line])

    @_guarded
    def _flush_detail(self, mono: float) -> None:
        if self.active:
            self._reach(self.active, mono)
            self._write_detail(self.active)

    def _write(
        self,
        a: _Active,
        lines: list[Line],
        sync: bool = True,
        create: bool = False,
        listed: bool = False,
    ) -> bool:
        """False if there was no room. Then nothing here may count them either: what we say about
        a firing has to match its file."""
        data = b"".join(dumps(x).encode() + b"\n" for x in lines)  # first: it may refuse one
        kinds = {x["e"] for x in lines if isinstance(x, dict)}
        spare = 0 if kinds & ENDINGS else BUFFER_EVENTS // 10 if kinds else BUFFER_EVENTS
        then = None
        if listed:
            log = copy.deepcopy(a.log)  # as it will be, if there is room
            for x in lines:
                log.add(x)
            then = functools.partial(self._list, a.rid, _entry(a.rid, log.head, None, *log.date()))
        if not self.disk.append(_Append(self._path(a.rid), data, sync, spare, create, then)):
            return False
        for x in lines:
            a.log.add(x)
            if isinstance(x, dict) and x["e"] == "clock":
                a.clock_src, a.clock_offset = x["src"], x["unix"] - x["t"] - a.mono0
        return True

    def _end(self, a: _Active, mono: float, why: str) -> None:
        self._now_open(None)
        self._reach(a, mono)
        if a.detail_due:
            self._write_detail(a)
        self._close(a.rid, a.log, why, self._reach(a, mono))  # not before the detail's t

    def _close(self, rid: int, log: Log, why: str, t: float | None = None) -> None:
        end = end_line(log, why, t)
        log.add(end)
        entry = _entry(rid, log.head, end["summary"], end["started"], end["src"])
        then = functools.partial(self._list, rid, entry)
        kept = self.disk.append(_Append(self._path(rid), dumps(end).encode() + b"\n", then=then))
        here = log.sessions[-1]
        if kept and end["src"] == "unset" and here.boot == self.boot:
            self.undated[rid] = here.mono - here.t

    def _resume(self, mono: float, temp: float) -> None:
        """The first good reading after a restart. The kiln itself stays off."""
        assert self.pending
        rid, log = self.pending
        if temp < COOL_C:
            self._now_open(None)
            self._close(rid, log, "restart")
            return
        before = log.sessions[-1]
        if before.boot == self.boot:
            t = before.t + mono - before.mono
        else:
            # The power was off for an unknown time, but at least since the Pi started again
            t = log.last_t + max(0.0, mono)
        t = max(round(t, 1), log.last_t)
        # Null if heating was over before the restart being recorded here
        ended_by = None
        if log.stopped_t is None:
            ended_by = "power_or_crash"
        elif log.outcome == "interrupted" and log.ended_in == len(log.sessions):
            ended_by = log.ended_by
        line = {
            "t": t,
            "e": "restarted",
            "boot": self.boot,
            "mono": round(mono, 1),
            "ended_by": ended_by,
        }
        a = _Active(rid, mono - t, log, t)
        if self._write(a, [line, self._clock_line(t, mono)], listed=True):
            self._now_open(a)  # or else the next reading tries again

    # ---- Dates

    def _now(self, mono: float) -> tuple[float, str]:
        """The best time we have, and its source"""
        unix, src = self.clock(mono)
        if self.browser_offset is not None and CLOCK_RANK[src] < CLOCK_RANK["browser"]:
            unix, src = mono + self.browser_offset, "browser"
        return round(unix, 1), src

    def _clock_line(self, t: float, mono: float) -> Line:
        unix, src = self._now(mono)
        return {"t": t, "e": "clock", "unix": unix, "src": src}

    @_guarded
    def _check_clock(self, mono: float) -> None:
        """Notes a better or a changed clock"""
        unix, src = self._now(mono)
        a = self.active
        if a and (src != a.clock_src or abs(unix - mono - a.clock_offset) > CLOCK_MOVED_S):
            self._write(a, [self._clock_line(self._reach(a, mono), mono)], listed=True)
        if src != "unset":
            for rid, mono0 in list(self.undated.items()):
                t = round(mono - mono0, 1)
                started = round(unix - t)
                line = {"t": t, "e": "clock", "unix": unix, "src": src, "started": started}
                then = functools.partial(self._redate, rid, started, src)
                data = dumps(line).encode() + b"\n"
                if self.disk.append(_Append(self._path(rid), data, then=then)):
                    del self.undated[rid]

    # ---- The logbook list, on the disk thread

    def _after_round(self) -> None:
        self.system_clock.look()
        self._write_index()

    def _list(self, rid: int, entry: dict[str, Any]) -> None:
        if rid not in self.deleted:
            self.entries[rid] = entry
            self.index_stale = True

    def _redate(self, rid: int, started: float, src: str) -> None:
        if rid in self.entries:
            self._list(rid, self.entries[rid] | {"started": started, "clock": src})

    def _write_index(self) -> None:
        if not self.index_stale:
            return
        records = []
        for rid in sorted(self.entries, reverse=True):
            notes = self.notes.get(rid, NO_NOTES)
            entry = self.entries[rid] | {k: notes[k] for k in NO_NOTES}
            if notes.get("started") is not None:
                entry |= {"started": notes["started"], "clock": "owner"}
            records.append(entry)
        write_json(os.path.join(self.folder, "index.json"), {"v": 1, "records": records})
        self.index_stale = False
