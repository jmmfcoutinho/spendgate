"""Credential refreshes off the event loop, one in flight per credential.

Token sources (Entra ID, google-auth, the AWS credential chain) refresh with blocking network
calls of 100 ms to several seconds. Made on the event loop, one refresh stalls every request the
process is serving. `Refreshes` runs the blocking call in a worker thread, and every caller that
finds the same credential stale awaits that one refresh instead of starting its own.

An error answer never takes a credential away (ADR-0038): other calls may be about to sign with
it, and one caller may be able to provoke the answer. `replace` asks for a new one beside it, in
the background, and the new one is swapped in only once it has arrived and can do the same job.

A replacement runs on a thread of its own, not on asyncio's default executor: the ledger and DNS
use that one, and a hung identity endpoint must not fill it, nor hold the process at exit.
"""

import asyncio
import contextlib
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Final

# At most one replacement per credential in this time, whoever provokes the error answers, and
# one failed refresh while the credential in hand can still be sent.
PAUSE_SECONDS: Final = 30


def _never() -> bool:
    return False


class _Aside:
    """One daemon thread while there is work, taking jobs in turn; never joined at exit."""

    def __init__(self) -> None:
        self._jobs: deque[Callable[[], None]] = deque()
        self._running = False
        self._lock = threading.Lock()

    def submit(self, work: Callable[[], object]) -> asyncio.Future[object]:
        loop = asyncio.get_running_loop()
        done: asyncio.Future[object] = loop.create_future()

        def job() -> None:
            # Nobody waits: a failure changes nothing. Whatever it is, a `SystemExit` included: one
            # that ended this thread would leave the jobs after it waiting for ever.
            with contextlib.suppress(BaseException):
                work()
            with contextlib.suppress(RuntimeError):  # the loop closed meanwhile
                loop.call_soon_threadsafe(land)

        def land() -> None:
            if not done.cancelled():
                done.set_result(None)

        with self._lock:
            self._jobs.append(job)
            if not self._running:
                thread = threading.Thread(target=self._drain, name="spendgate-replace", daemon=True)
                try:
                    thread.start()
                    self._running = True
                except Exception:  # no thread to be had: no replacement, until it is asked again.
                    self._jobs.clear()  # Never raised: the answer being mapped was free (M-13).
                    done.set_result(None)
        return done

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._jobs:
                    self._running = False
                    return
                job = self._jobs.popleft()
            job()


def _in_executor(work: Callable[[], object]) -> asyncio.Future[object]:
    return asyncio.ensure_future(asyncio.to_thread(work))


class Refreshes:
    """Single-flight refreshes for `Provider.prepare`; one instance per adapter instance."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        # One in-flight refresh per key (a scope or digest, never a secret), dropped when done.
        self._flights: dict[str, asyncio.Future[object]] = {}
        self._failed: dict[str, float] = {}  # when a key's last refresh failed
        self._replaced: dict[str, float] = {}  # when a key's last replacement started
        self._aside = _Aside()

    async def ensure(
        self,
        key: str,
        stale: Callable[[], bool],
        refresh: Callable[[], object],
        usable: Callable[[], bool] = _never,
    ) -> None:
        """Run `refresh` in a worker thread when `stale()` holds, at most one at a time per `key`.

        `stale` and `usable` run on the event loop, so they must only read a cache. Callers that
        find a refresh in flight await it. The refresh is shielded: a cancelled caller (a client
        that left) does not end it, and the next caller joins it instead of starting a second
        worker thread. A raise from `refresh` reaches every waiting caller (fail closed) and the
        next call tries again, unless `usable()` says that the stale credential can still be
        sent: those callers go on with it, and it is not tried again for `PAUSE_SECONDS`.
        """
        if not stale() or (usable() and self._recent(self._failed.get(key))):
            return
        try:
            await asyncio.shield(self._flight(key, refresh))
        except Exception:
            if not usable():
                raise

    def replace(self, key: str, renew: Callable[[], object]) -> None:
        """Run `renew` in the background, awaited by no caller: the provider rejected `key`.

        One at a time on the thread set apart for them, once per `PAUSE_SECONDS`, and never while
        one is still running, so error answers cannot cause a fetch storm. Apart from `ensure`'s
        flights: no caller waits for it or fails with it. A failure changes nothing; a later
        rejection asks again.
        """
        if self._recent(self._replaced.get(key)):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # no loop, so no gateway: a direct caller mapping an answer
            return
        self._replaced[key] = self._clock()
        self._flight(f"replace:{key}", renew, self._aside.submit)  # joins one still running

    def refreshing(self, key: str) -> bool:
        """Whether a refresh of `key` is in flight: a caller is about to use what it brings."""
        return key in self._flights

    def _flight(
        self,
        key: str,
        work: Callable[[], object],
        start: Callable[[Callable[[], object]], asyncio.Future[object]] = _in_executor,
    ) -> asyncio.Future[object]:
        flight = self._flights.get(key)
        if flight is None or flight.get_loop() is not asyncio.get_running_loop():
            flight = start(work)
            self._flights[key] = flight
            flight.add_done_callback(lambda done: self._land(key, done))
        return flight

    def _recent(self, then: float | None) -> bool:
        # Two-sided: a wall clock set back must not make the pause last until it catches up.
        return then is not None and 0 <= self._clock() - then < PAUSE_SECONDS

    def _land(self, key: str, done: asyncio.Future[object]) -> None:
        if self._flights.get(key) is done:
            del self._flights[key]
        # Retrieved: a failure nobody awaits any more is no loop warning.
        if done.cancelled() or done.exception() is not None:
            self._failed[key] = self._clock()
        else:
            self._failed.pop(key, None)
