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
