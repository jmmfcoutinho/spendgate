"""Helpers for the few tests that time our own code with a wall clock (#162, #173)."""

import gc
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager


@contextmanager
def collector_off() -> Iterator[None]:
    """The cycle collector off while a clock runs, then back to its earlier state.

    Its big passes scale with the heap the earlier tests left (500,000 to 700,000 objects under
    `make test`), not with the code being timed: on 3.13 a full collection, on 3.14 about one
    incremental pass in a hundred (about 100 ms each) fell inside a clock and failed its test.
    `gc.collect()` first does not help on 3.14: the next automatic pass is then one of those.
    """
    was_on = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_on:
            gc.enable()


def best_of(runs: int, work: Callable[[], object]) -> float:
    """The shortest of `runs` timed calls of `work`, in seconds, each with the collector off.

    A busy machine can only add time, never remove it, so the best run is the fairest estimate
    of what the code itself costs; code that really got slower is slow in every run.
    """
    best = float("inf")
    for _ in range(runs):
        with collector_off():
            started = time.perf_counter()
            work()
            best = min(best, time.perf_counter() - started)
    return best
