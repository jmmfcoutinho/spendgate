"""A call that holds money and has no open stream yet: what the heartbeat can stop of it (M-31).

Stopping is worth something until the request has begun to leave, whatever it waits for (nothing is
spent, the hold is released at 0; `pipeline.departure` knows when that ends), and, for a stream,
while the provider's response head is awaited: closing the connection ends the work, as it does
after the first byte. That call was sent, so it is charged the full hold like any other cancel after
the send (M-13), unless the head of a free answer is already in.

A buffered call that was sent is left to finish: the provider does and bills that work whether or
not anybody waits for the answer, and charging it from its usage is never more than the full hold a
cut would cost. It makes no further attempt.
"""

import asyncio
from types import TracebackType

from spendgate.core.failures import StopReason
from spendgate.pipeline.settle import Book
from spendgate.pipeline.watch import StreamFacts


class Stopped(Exception):
    """The heartbeat stopped the call before a stream was open."""

    def __init__(self, reason: StopReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


class Waiting:
    """One call in flight. `with waiting:` around the send lets `abort` cut it there."""

    def __init__(self, book: Book, facts: StreamFacts, *, stream: bool) -> None:
        self._book, self._stream, self.facts = book, stream, facts
        self._task: asyncio.Task[object] | None = None
        self._cancelling = 0
        self._cut = False  # `abort` asked the task to cancel
        self.reason: StopReason | None = None

    def abort(self, reason: StopReason) -> None:
        """Stop the call now if that is worth anything; else before its next attempt."""
        self.reason = self.reason or reason
        if self._task is not None and not self._cut and (self._stream or not self._book.sent):
            self._cut = True
            self._task.cancel()

    def check(self) -> None:
        """Before every attempt: nothing more is sent once the call was stopped."""
        if self.reason is not None:
            raise Stopped(self.reason)

    def __enter__(self) -> "Waiting":
        self._task = asyncio.current_task()
        self._cancelling = self._task.cancelling() if self._task else 0
        return self

    def __exit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        """As `asyncio.timeout`: our own cancel becomes `Stopped`; a client's, or the deadline's,
        stays what it is. A head that arrived in spite of it is stopped as the stream opens."""
        task, self._task = self._task, None
        if not self._cut or task is None:
            return
        ours = task.uncancel() <= self._cancelling
        if ours and isinstance(exc, asyncio.CancelledError):
            self.check()  # raises: `abort` set the reason
