"""Lease bookkeeping for this instance's calls, from their hold on.

A lease is known from the ledger alone: it ends when the hold says (`track`), and moves only when a
renewal that named it returned it: never counted from when the hold committed or the stream opened,
which the ledger knows nothing of. A call is tracked before its provider has answered (a stream's
head may take longer than a lease), as whatever can be stopped of it: first the waiting call, then
the open stream.

The heartbeat renews every lease of the instance with one statement. A call whose id the renewal
did not return was expired by a sweeper, and a failed renewal means nobody knows: both abort an open
stream. Independently, a stream whose last known lease is within one heartbeat of expiry stops
itself at its next step (the heartbeat itself may be stuck). Aborting means: close the upstream
call and settle what was seen (the full hold if no usage).

The heartbeat also enforces, on its own, what a stream would otherwise only notice when its client
pulls the next chunk (NF-02): the stream deadline, kill switch, session time and lease loss. A
stream so stopped is no longer renewed and `abort` settles it even if nobody reads it again.
"""

from collections.abc import Collection
from typing import Protocol

from spendgate.core.failures import StopReason
from spendgate.core.policy import KillSwitch
from spendgate.pipeline.watch import StreamFacts, stop_reason

_MIN_UNREAD = 2  # failed beats in a row before a call nobody could check is stopped


class Abortable(Protocol):
    """What is left to stop of a call: a waiting one, or its open stream."""

    def abort(self, reason: StopReason) -> None: ...


class Stream(Abortable, Protocol):
    async def aclose(self) -> None: ...


class Waits(Abortable, Protocol):
    @property
    def reason(self) -> StopReason | None: ...


class Leases:
    def __init__(self, lease_ms: int, heartbeat_ms: int) -> None:
        self._lease_ms, self._heartbeat_ms = lease_ms, heartbeat_ms
        self._until: dict[str, int] = {}
        self._waiting: dict[str, Waits] = {}
        self._streams: dict[str, Stream] = {}
        self._facts: dict[str, StreamFacts] = {}
        self._deadline: dict[str, int] = {}
        self._stopping: set[str] = set()
        self._unsure: set[str] = set()  # still waiting, and a renewal that named it failed
        # When the switches were last read and let the call go on (its hold is the first such read),
        # and how many beats in a row have failed to read them since.
        self._checked: dict[str, int] = {}
        self._unread: dict[str, int] = {}

    def track(self, rid: str, until: int, waiting: Waits) -> None:
        """A call's hold committed; `until` is the end of the lease the ledger wrote."""
        self._until[rid], self._waiting[rid] = until, waiting
        self._checked[rid] = until - self._lease_ms  # admission: the hold read them after it

    def untrack(self, rid: str) -> None:
        """The call ended without ever opening a stream; an open one is left to `unregister`."""
        if rid not in self._streams:
            self.unregister(rid)

    def register(self, rid: str, stream: Stream, deadline: int | None = None) -> None:
        """The stream opened and may run until `deadline`, on the lease it has been tracked with.

        One that was not tracked has no lease anybody knows of: it stops at its first step.
        """
        self._until.setdefault(rid, 0)
        self._streams[rid] = stream
        self._unsure.discard(rid)
        if deadline is not None:
            self._deadline[rid] = deadline
        waited = self._waiting.pop(rid, None)
        if waited is not None and waited.reason is not None:  # its head came in spite of the stop
            self._stop(rid, waited.reason)

    def _stop(self, rid: str, reason: StopReason) -> None:
        stream = self._streams.get(rid)
        if stream is not None:
            self._stopping.add(rid)  # never renewed again, whatever the settlement takes
            stream.abort(reason)
        elif rid in self._waiting:
            self._waiting[rid].abort(reason)

    def expire(self, now: int) -> None:
        """Stop every open stream that outlived its deadline, read or not (SR-13, NF-02)."""
        for rid, deadline in list(self._deadline.items()):
            if now >= deadline and rid in self._streams:
                self._stop(rid, StopReason.MAX_DURATION)

    def stopping(self) -> frozenset[str]:
        """Streams being stopped: their holds are settled, not renewed."""
        return frozenset(self._stopping)

    def watch(self, rid: str, facts: StreamFacts) -> None:
        """Remember what a kill switch or session clock is checked against for this call."""
        self._facts[rid] = facts

    def watching(self) -> frozenset[str]:
        return frozenset(self._facts)

    def scopes_of(self, watched: frozenset[str]) -> frozenset[str]:
        """Every scope whose being disabled would stop one of these calls."""
        facts = (self._facts[rid] for rid in watched & self._facts.keys())
        return frozenset(scope for f in facts for scope in f.chain_scope_ids)

    def judge(
        self,
        watched: frozenset[str],
        switches: Collection[KillSwitch] | None,
        now: int,
        read_at: int | None = None,
    ) -> None:
        """Abort every watched call a switch in force or its session's time limit now forbids.

        The read began at `read_at`; `switches` None: it failed. A call is stopped too when two
        beats or more in a row have failed and the last good read is a lease old (M-32): never by
        one failure, however long the heartbeat, and not after more than a lease of beats that fail.
        """
        for rid in watched & self._facts.keys():  # the others ended while the read ran
            reason = stop_reason(self._facts[rid], switches or (), now)
            if switches is None:
                self._unread[rid] = self._unread.get(rid, 0) + 1
            else:
                self._unread[rid], self._checked[rid] = 0, now if read_at is None else read_at
            stale = now - self._checked.get(rid, 0) >= self._lease_ms
            if reason is None and stale and self._unread[rid] >= _MIN_UNREAD:
                reason = StopReason.SWITCHES_UNREADABLE
            if reason is not None:
                self._stop(rid, reason)

    def unregister(self, rid: str) -> None:
        self._unsure.discard(rid)
        self._waiting.pop(rid, None)
        self._unread.pop(rid, None)
        self._checked.pop(rid, None)
        self._deadline.pop(rid, None)
        self._stopping.discard(rid)
        self._facts.pop(rid, None)
        self._until.pop(rid, None)
        self._streams.pop(rid, None)

    def watched(self) -> frozenset[str]:
        """The streams open now: take this BEFORE a renewal starts (a hold committed while it ran
        may be missing from its result without being lost)."""
        return frozenset(self._streams.keys() - self._stopping)

    def waiting(self) -> frozenset[str]:
        """Tracked calls without an open stream: like `watched`, taken before a renewal."""
        return frozenset(self._waiting)

    def renewed(self, now: int, named: frozenset[str], renewed: frozenset[str]) -> None:
        """A renewal that started at `now` returned `renewed`; `named` was in it, open or not."""
        for rid in named & self._until.keys():  # the others ended while it ran
            if rid not in renewed:
                self._stop(rid, StopReason.LEASE_LOST)
            elif rid not in self._unsure:
                self._until[rid] = now + self._lease_ms

    def failed(self, watched: frozenset[str], waiting: frozenset[str] = frozenset()) -> None:
        """A renewal failed: nobody knows whether it reached the ledger, now or later.

        Open streams stop. A waiting one keeps the lease last confirmed, and later renewals no
        longer extend it: it may still open inside that lease, like one nobody renewed.
        """
        for rid in watched & self._streams.keys():
            self._stop(rid, StopReason.RENEWAL_FAILED)
        self._unsure |= waiting & self.waiting()

    def near_expiry(self, rid: str, now: int) -> bool:
        until = self._until.get(rid)
        return until is not None and until - now < self._heartbeat_ms

    def open(self) -> list[Stream]:
        return list(self._streams.values())
