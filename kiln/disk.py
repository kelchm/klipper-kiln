"""Work that waits for the SD card, away from Klipper's main thread. No Klipper."""

import json
import logging
import os
import queue
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from .core.firing import FAULTS

Fault = tuple[str, str]  # code, text
RETRY_S = 10.0


class Worker:
    """Does one job at a time, in order"""

    def __init__(self) -> None:
        self.jobs: queue.Queue[tuple[Future[Any], Callable[[], Any]] | None] = queue.Queue()
        self.closed = False
        self.thread = threading.Thread(target=self._run, name="kiln disk", daemon=True)
        self.thread.start()

    def submit[T](self, job: Callable[[], T]) -> Future[T]:
        future: Future[T] = Future()
        if self.closed:
            future.set_exception(RuntimeError("Klipper is going away"))
        else:
            self.jobs.put((future, job))
        return future

    def close(self, timeout: float) -> None:
        """Finishes what was asked for, unless the card is stuck"""
        self.closed = True
        self.jobs.put(None)
        self.thread.join(timeout)

    @property
    def busy(self) -> bool:
        return self.jobs.unfinished_tasks > 0

    def _run(self) -> None:
        while item := self.jobs.get():
            future, job = item
            try:
                future.set_result(job())
            except BaseException as e:
                future.set_exception(e)
            self.jobs.task_done()
        self.jobs.task_done()


class FaultFile:
    """The fault that has not been cleared yet, so that a restart can't hide it. It has a file of
    its own because it must not depend on recording."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def read(self) -> Fault | None:
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            code, text = saved["code"], saved["text"]
            if code in FAULTS and isinstance(text, str):
                return code, text
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            logging.exception("kiln: can't read %s", self.path)
        # There was a fault, whatever it was
        return "internal", FAULTS["internal"]

    def write(self, fault: Fault | None) -> None:
        if fault is None:
            self.path.unlink(missing_ok=True)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(self.path.name + ".tmp")
            with temporary.open("w", encoding="utf-8") as f:
                json.dump({"code": fault[0], "text": fault[1]}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, self.path)
        folder = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


class FaultLatch:
    """Keeps the file the same as the fault. A late job writes the fault as it is by then, not as it
    was when it was asked for, so an old clear can't remove a new fault."""

    writing = threading.Lock()  # held by whoever writes, also across a restart in this process

    def __init__(self, path: str | Path, worker: Worker, last: "FaultLatch | None" = None) -> None:
        """`last`: the one from before a restart. If it couldn't save its fault, this one does"""
        self.file, self.worker = FaultFile(path), worker
        self.fault = self.file.read()  # as it should be
        self.saved: tuple[Fault | None] | None = (self.fault,)  # what is in the file, if known
        self.closed = False
        self.job: Future[None] | None = None
        self.retry = 0.0
        if last and last.unsaved and last.fault:
            self.fault, self.saved = last.fault, None

    @property
    def unsaved(self) -> bool:
        return self.saved != (self.fault,)

    def set(self, fault: Fault | None, now: float) -> None:
        """Once a second and after every change. Tries again if the card fails"""
        changed, self.fault = fault != self.fault, fault
        waiting = self.job is not None and not self.job.done()
        if changed or (self.unsaved and not waiting and now >= self.retry):
            self.retry = now + RETRY_S
            self.job = self.worker.submit(self._save)

    def close(self, timeout: float) -> None:
        """After the worker's own `close`, whatever that was stuck at. Waits, but not for ever"""
        if self.unsaved:
            last = threading.Thread(target=self._save, name="kiln fault", daemon=True)
            last.start()
            last.join(timeout)
        self.closed = True
        if self.unsaved:
            logging.error("kiln: the fault file is out of date. It should have: %s", self.fault)

    def _save(self) -> None:
        with self.writing:
            while self.unsaved and not self.closed:
                fault, self.saved = self.fault, None
                try:
                    self.file.write(fault)
                except OSError as e:
                    logging.error("kiln: can't save the fault: %s", e)
                    return
                self.saved = (fault,)
