"""The SQLite ledger's second connection: read-only, for reports, one at a time.

A report may run for as long as there are rows to add up, and the ledger's one connection belongs to
the calls: a hold must never queue behind a report. WAL lets this connection read what is committed
while the other writes. It has a thread of its own, so that reports waiting their turn do not take
the threads that calls run on, and it is opened by the first report. A report waits for its turn as
long as a Postgres report waits for a connection (`pool_timeout_seconds`), then is refused.

Nothing here checkpoints the log: the calls' connection does, after its writes, and starts the log
over once no reader needs it. A checkpoint from here that waited for readers would hold the writer's
lock, and stop every hold for as long as any reader in any process kept its snapshot; one that did
not wait took the calls' checkpoints' turn, and the log grew more.
"""

import asyncio
import concurrent.futures
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from spendgate.ledger.port import LedgerUnavailable

_STEPS_PER_LOOK = 100_000  # of SQLite's machine, some milliseconds
# A reader waits for a lock only in rare cases: another process holds the log's read locks or
# rebuilds its index. SQLite's own retries for a log read then last about 10 s whatever this says,
# and a close waits as long for that report: the progress handler cannot end a wait.
_LOCK_WAIT_S = 5


class Reports:
    def __init__(self, file: str, *, wait_s: float = 10.0) -> None:
        self._file, self.wait_s = file, wait_s
        self._thread = ThreadPoolExecutor(1, thread_name_prefix="spendgate-reports")
        self._conn: sqlite3.Connection | None = None
        self._guard, self._closed = threading.Lock(), False

    async def run[T](self, drive: Callable[[sqlite3.Connection], T]) -> T:
        """`drive` once the reports before it have run, if they have within `wait_s`."""
        try:
            job = self._thread.submit(self._one, drive)
        except RuntimeError as exc:  # the thread is gone: the ledger is closed
            raise LedgerUnavailable("ledger error: the ledger is closed") from exc
        try:
            return await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(job)), self.wait_s)
        except TimeoutError:
            if job.cancel():  # it had not begun: what has begun is not given up
                raise LedgerUnavailable("ledger error: too many reports are running") from None
            return await asyncio.wrap_future(job)
        except (asyncio.CancelledError, concurrent.futures.CancelledError):
            if job.cancelled():  # dropped by `close`, not this task cancelled
                raise LedgerUnavailable("ledger error: the ledger is closed") from None
            raise

    def close(self) -> None:
        """A report that is running is interrupted, one that waits is dropped."""
        with self._guard:
            self._closed = True  # also ends the statement that is running
        self._thread.shutdown(wait=True, cancel_futures=True)
        if self._conn is not None:
            self._conn.close()

    def _one[T](self, drive: Callable[[sqlite3.Connection], T]) -> T:
        with self._guard:
            if self._closed:
                raise LedgerUnavailable("ledger error: the ledger is closed")
            if self._conn is None:
                self._conn = self._open()
            conn = self._conn
        return drive(conn)

    def _open(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(
                self._file, isolation_level=None, check_same_thread=False, timeout=_LOCK_WAIT_S
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.set_progress_handler(lambda: self._closed, _STEPS_PER_LOOK)
        except sqlite3.Error as exc:
            raise LedgerUnavailable(f"ledger error: {exc}") from exc
        return conn
