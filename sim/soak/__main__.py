import argparse
import contextlib
import math
import os
import sys
import tempfile
import time
from collections import Counter, defaultdict
from multiprocessing.connection import wait

from . import __doc__ as about
from .shared import HANGS_S, Result, replay, run_one
from .workers import Worker

PHASES = ("core", "klippy")
MOST_FAILURES = 20
GRACE_S = 30.0  # for the scenarios that still run at the deadline. They take a few seconds


def options() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="mise run soak --",
        description=about,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add = parser.add_argument
    add("--phase", choices=("all", *PHASES), default="all", help="all: equal time for each")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--seed", type=int, metavar="N", help="replay one, and tell what happened")
    which.add_argument("--seeds", type=seeds, metavar="A..B", help="these, and B is the last one")
    which.add_argument("--start-seed", type=int, default=1, metavar="N", help="first one (1)")
    limit = parser.add_mutually_exclusive_group()
    limit.add_argument("--duration", type=positive, metavar="SECONDS", help="60 without seeds")
    limit.add_argument("--minutes", type=positive, metavar="M")
    add("--workers", type=int, default=2, metavar="N", help="processes that run scenarios (2)")
    args = parser.parse_args()
    if args.minutes is not None:
        args.duration = args.minutes * 60
    if args.duration is None and args.seeds is None:
        args.duration = 60.0
    args.phases = PHASES if args.phase == "all" else (args.phase,)
    args.workers = min(max(1, args.workers), os.cpu_count() or 1)
    return args


def positive(text: str) -> float:
    value = float(text)
    if not 0 < value < math.inf:
        raise argparse.ArgumentTypeError(f"must be more than 0, not {text}")
    return value


def seeds(text: str) -> range:
    first, last = (int(x) for x in text.split(".."))
    if last < first:
        raise ValueError(text)
    return range(first, last + 1)


class Totals:
    def __init__(self) -> None:
        self.done: dict[str, list[Result]] = {phase: [] for phase in PHASES}
        self.failures: list[Result] = []
        self.began = time.monotonic()

    def add(self, result: Result) -> None:
        story, result.story = result.story, []  # hours of them would fill the memory
        self.done[result.phase].append(result)
        if result.failure:
            self.failures.append(result)
            print(f"\nFAILED  phase {result.phase}, seed {result.seed}: {result.failure[0]}")
            print(result.failure[1])
            print("Just before:", *story[-12:], sep="\n  ")
            print(f"Replay: {replay(result.phase, result.seed)}\n", flush=True)

    def show(self) -> None:
        took = time.monotonic() - self.began
        print(f"\nRan for {took:.1f} s ({took / 3600:.2f} h)")
        for phase, done in self.done.items():
            if not done:
                continue
            ran = sorted(r.seed for r in done)
            print(
                f"{phase:7} seeds {ran[0]}..{ran[-1]}: {len(ran)} scenarios, "
                f"{sum(r.firings for r in done)} firings, "
                f"{sum(r.kiln_s for r in done) / 3600:.0f} simulated kiln-hours, "
                f"{sum(r.records for r in done)} records read the same in Python and JavaScript"
            )
        everything = [r for done in self.done.values() for r in done]
        faults = sum((r.faults for r in everything), Counter[str]())
        print("Faults with a broken part behind them:", dict(faults.most_common()) or "none")
        trips: dict[str, list[tuple[Result, str]]] = defaultdict(list)
        for r in everything:
            for kind, detail in r.trips:
                trips[kind].append((r, detail))
        print("Known oddities with nothing broken:", "" if trips else "none")
        for kind, found in sorted(trips.items()):
            print(f"  {len(found):4} x {kind}")
            for r, detail in found[:3]:
                print(f"         {detail}\n           {replay(r.phase, r.seed)}")
        print(f"Failures: {len(self.failures) or 'none'}")
        for r in self.failures:
            print(f"  {r.failure and r.failure[0]}: {replay(r.phase, r.seed)}")


def one(args: argparse.Namespace, totals: Totals) -> None:
    for phase in args.phases:
        result = run_one(phase, args.seed)
        print(f"phase {phase}, seed {args.seed}", *result.story, sep="\n")
        print(f"digest of the records: {result.digest or 'none'}")
        totals.add(result)


def many(args: argparse.Namespace, totals: Totals, scratch: str) -> None:
    """Each phase goes through its seeds in order. The next one is always for the phase that has
    had the least time. After the deadline nothing starts, and what still runs has GRACE_S."""
    end = totals.began + (math.inf if args.duration is None else args.duration)
    left = {p: iter(args.seeds or range(args.start_seed, 2**62)) for p in args.phases}
    spent = dict.fromkeys(args.phases, 0.0)
    workers = [Worker(scratch) for _ in range(args.workers)]

    def pick() -> tuple[str, int] | None:
        while left and time.monotonic() < end and len(totals.failures) < MOST_FAILURES:
            busy = Counter(worker.job[0] for worker in workers if worker.job)
            phase = min(left, key=lambda p: (busy[p], spent[p]))
            seed = next(left[phase], None)
            if seed is not None:
                return phase, seed
            del left[phase]
        return None

    try:
        while True:
            for worker in workers:
                if worker.job is None and (job := pick()):
                    worker.give(*job, max(0.0, min(HANGS_S, end - time.monotonic())) + GRACE_S)
            running = {worker.conn: worker for worker in workers if worker.job}
            if not running:
                return
            ready = wait(list(running))  # each worker's own timer ends this
            for worker in (worker for conn, worker in running.items() if conn in ready):
                result = worker.take()
                spent[result.phase] += result.real_s
                totals.add(result)
    finally:
        for worker in workers:
            worker.stop()


def main() -> int:
    args, totals = options(), Totals()
    with contextlib.suppress(KeyboardInterrupt):
        if args.seed is not None:
            one(args, totals)
        else:
            with tempfile.TemporaryDirectory(prefix="kiln-soak-") as scratch:
                many(args, totals, scratch)
    totals.show()
    return 1 if totals.failures else 0


if __name__ == "__main__":
    sys.exit(main())
