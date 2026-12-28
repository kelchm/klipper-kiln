"""The processes that run scenarios. One of them may hang or be suspended, so the parent keeps the
time."""

import signal
import threading
import time
from contextlib import suppress
from multiprocessing import get_context
from multiprocessing.connection import Connection
from multiprocessing.context import SpawnProcess

from .shared import Result, run_one

REAP_S = 5.0


class Worker:
    """Runs one scenario at a time. Its process starts with the first one,
    and again after a death"""

    def __init__(self, scratch: str) -> None:
        self.scratch = scratch
        self.job: tuple[str, int] | None = None
        self.process: SpawnProcess | None = None
        self.conn: Connection
        self.timer: threading.Timer

    def give(self, phase: str, seed: int, limit_s: float) -> None:
        if self.process is None:
            context = get_context("spawn")
            self.conn, theirs = context.Pipe()
            self.process = context.Process(target=_work, args=(theirs, self.scratch), daemon=True)
            self.process.start()
            theirs.close()
        self.job, self.began, self.late = (phase, seed), time.monotonic(), False
        self.timer = threading.Timer(limit_s, self._too_late)
        self.timer.daemon = True
        self.timer.start()
        with suppress(OSError):  # it is dead, and `take` will say so
            self.conn.send(self.job)

    def _too_late(self) -> None:
        """Ends any `take`, even halfway through a result. SIGKILL also ends a suspended process"""
        self.late = True
        if self.process:
            self.process.kill()

    def take(self) -> Result:
        """Waits for the result, or for the process to die"""
        assert self.job and self.process
        result: Result | None = None
        with suppress(EOFError, OSError):
            result = self.conn.recv()
        self.timer.cancel()
        self.timer.join()  # so `late` is final
        took = time.monotonic() - self.began
        if result is None:
            self.process.join(REAP_S)
            code = self.process.exitcode
            why = ("a worker never dies", f"its exit code is {code}")
            if self.late:
                why = ("a scenario never hangs", f"killed from outside after {took:.0f} s")
            result = Result(*self.job, real_s=took, failure=why)
            self.stop()
        elif self.late:
            self.stop()
        self.job = None
        return result

    def stop(self) -> None:
        if self.process is None:
            return
        self.timer.cancel()
        self.process.kill()
        self.process.join(REAP_S)
        self.conn.close()
        self.process = None


def _work(conn: Connection, scratch: str) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C is for the parent, which ends this
    with suppress(EOFError, OSError):  # the parent has gone
        while True:
            phase, seed = conn.recv()
            conn.send(run_one(phase, seed, scratch))
