"""Step 9 in motion: the one money transition of a request, plus what follows it.

`Closer.close` makes exactly one `release` or `settle` (retried a few times if the ledger blinks;
the sweeper is the backstop), gives the limit slots back, works out what is left of the tightest
budget and tells the observer. Buffered calls and streams close through here, so the invariant has
one home. What is left comes with the settlement (read under its locks), so a header costs no
ledger read of its own; only a settlement that brought none (not applied, a late settle, a ledger
that did not answer) falls back to a lock-free read.
"""

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace

from spendgate.config import Settings
from spendgate.core.budgets import ScopeKind
from spendgate.core.limits import Admit, LimitStore
from spendgate.core.money import Money
from spendgate.core.outcomes import Outcome
from spendgate.ledger.key_types import Principal
from spendgate.ledger.port import BudgetRoom, LedgerError, MoneyLedger, NotFoundError, Settlement
from spendgate.pipeline import steps, tracing
from spendgate.pipeline.alerts import log_alerts
from spendgate.pipeline.model import Clock, Inbound, Observer, SettledEvent, report_ledger
from spendgate.pipeline.settle import Book, Closed, Decision, decide, log_full
from spendgate.pipeline.steps import Prepared

_SETTLE_TRIES = 3
_BACKOFF_SECONDS = (0.05, 0.25)  # waits between the tries of one close
# An unsettled close is dropped this many leases after it failed, unless its charge is above its
# hold: the sweeper charged the hold, and the rest is booked however long it takes (M-03).
_GIVE_UP_LEASES = 10
# How long a scope chain is reused. Re-parenting a scope must reach headers and the settled event
# without a restart; half a minute keeps the ledger reads per request near zero under load and
# bounds how stale a chain can be. Nothing that stops a call reads it: the hold returns its chain.
CHAIN_TTL_MS = 30_000
_log = logging.getLogger("spendgate.pipeline")
_LOST = "a charge above its hold was lost, the ledger has no such hold"
_UNBOOKED = (
    "a charge above its hold was not booked, the hold was swept and has no call left to update"
)
_STOPPED = "a charge above its hold was not booked, the pipeline stopped before the ledger took it"
READ_SECONDS = 10.0
type Sleeper = Callable[[float], Awaitable[None]]
type Task = asyncio.Future[object]


async def drain(tasks: set[Task]) -> None:
    """Wait until `tasks` is empty: settlements that outlived their request, without a bound."""
    while tasks:
        await asyncio.gather(*list(tasks), return_exceptions=True)
        await asyncio.sleep(0)  # done tasks leave `tasks` by callback; gather never yields


@dataclass(frozen=True, slots=True)
class Call:
    """One admitted request after step 6."""

    id: str
    inbound: Inbound
    principal: Principal
    prepared: Prepared
    admit: Admit | None
    started: int
    trace: object = None  # the caller's trace context (`pipeline.tracing`); None when untraced

    @property
    def tags(self) -> dict[str, tracing.Attribute]:
        return tracing.tags(self.id, self.prepared.route.catalog_id, self.inbound.endpoint.path)


# Whose turn it is among the unsettled closes: settles (0), releases of calls that were answered
# (1), refused calls (2). Swept, each costs its whole hold. A refused call's hold most often never
# committed and an outage leaves many, so they take one turn in five.
_TURNS = (0, 0, 0, 1, 2)


def _in_turn(kinds: Sequence[Iterable[str]], turn: int) -> Iterator[tuple[int, str]]:
    """Every id once, by turns from `turn` on, each with the turn it took; an empty kind passes."""
    waiting = [deque(ids) for ids in kinds]
    while any(waiting):
        if kind := waiting[_TURNS[turn % len(_TURNS)]]:
            yield turn, kind.popleft()
        turn += 1


class Closer:
    def __init__(  # noqa: PLR0913, PLR0917 - the closer's collaborators
        self,
        settings: Settings,
        ledger: MoneyLedger,
        limits: LimitStore,
        observer: Observer,
        now: Clock,
        sleep: Sleeper = asyncio.sleep,
        tracer: tracing.Tracer | None = None,
        read_seconds: float = READ_SECONDS,
    ) -> None:
        self._read_s = read_seconds  # when a header gives up on the ledger
        self._settings, self._ledger, self._limits = settings, ledger, limits
        self._observer, self._now, self._sleep = observer, now, sleep
        self._tracer = tracer or tracing.NoTracer()
        # Closes the ledger did not take: (decision, when it first failed). Each heartbeat retries
        # them; their holds are no longer renewed, so the sweeper charges them in full (CR-02).
        self._unsettled: dict[str, tuple[Decision, int]] = {}
        self._refused: set[str] = set()  # of those, calls refused over a hold that failed
        self._turn = 0  # whose turn the next retry is
        self._chains: dict[str, tuple[int, tuple[tuple[str, str], ...]]] = {}  # (read at, links)

    async def close(
        self, call: Call, book: Book, interrupted: Outcome | None, ttft_ms: int | None = None
    ) -> Closed:
        """Exactly one release or settle, then limits, budget read and the observer event."""
        decision = decide(book, interrupted, self._now())
        with self._tracer.span(tracing.SETTLE, call.trace, call.tags) as span:
            done = await self._booked(call.id, decision)
            span.set("spendgate.outcome", decision.outcome.value)
            span.set("spendgate.deployment", decision.deployment)
            closed = Closed(decision, self._cost(done))
            span.set("spendgate.released", not closed.charged)
            span.set("spendgate.booked", done is not None)
        await self._finish_limits(call, book, decision)
        left = await self.left_after(call.principal.scope_id, done, book.budget_ids)
        closed = replace(closed, remaining=left)
        self._settled(call, book, closed, ttft_ms, full=done is not None and done.full)
        return closed

    def _cost(self, done: Settlement | None) -> Money | None:
        """The request's charge as the ledger has it, the sweeper's included; None: not known."""
        if done is None or done.total_nano is None:
            return None
        return Money(done.total_nano, self._settings.ledger_currency)

    async def release_unsent(self, request_id: str, book: Book) -> None:
        """Best-effort free end of a hold that may exist though nothing was sent (NF-03).

        State-guarded, so harmless when the hold never committed. If the ledger will not take it
        now, the heartbeat retries before the lease runs out.
        """
        decision = decide(book, Outcome.CANCELLED, self._now())
        await self._booked(request_id, decision, tries=1, refused=True)

    def keep_unsent(self, request_id: str, book: Book) -> None:
        """`release_unsent` for a give-back cut short before it could try: the retries make it."""
        self._keep(request_id, decide(book, Outcome.CANCELLED, self._now()), refused=True)

    def keep(self, request_id: str, book: Book) -> None:
        """`close` for a stream cut short before it could try (`stop`): the retries make it."""
        self._keep(request_id, decide(book, None, self._now()), refused=False)

    async def _booked(
        self,
        request_id: str,
        decision: Decision,
        tries: int = _SETTLE_TRIES,
        *,
        refused: bool = False,
    ) -> Settlement | None:
        """`_book`; a close it did not make is kept for the retries, also one that a pipeline that
        closes cut short (`stop`), whose try may have reached the ledger: each is state-guarded."""
        try:
            done = await self._book(request_id, decision, tries)
        except asyncio.CancelledError:
            self._keep(request_id, decision, refused=refused)
            raise
        if done is None:
            self._keep(request_id, decision, refused=refused)
        return done

    def _keep(self, request_id: str, decision: Decision, *, refused: bool) -> None:
        self._unsettled[request_id] = (decision, self._now())
        if refused:
            self._refused.add(request_id)

    async def _book(
        self, request_id: str, decision: Decision, tries: int = _SETTLE_TRIES
    ) -> Settlement | None:
        """The one transition; None when the ledger did not take it."""
        for attempt in range(tries):
            if attempt:
                await self._sleep(_BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS)) - 1])
            with contextlib.suppress(Exception):  # tried again; the sweeper is the backstop
                return await self._try(request_id, decision)
        return None

    async def _try(self, request_id: str, decision: Decision) -> Settlement:
        started, attempts = self._now(), decision.attempts
        op = "release" if decision.release else "settle"
        try:
            if decision.release:
                done = await self._ledger.release(request_id, attempts, started)
            else:
                charge = decision.charge.nano
                done = await self._ledger.settle(request_id, charge, attempts, started)
        except Exception:
            report_ledger(self._observer, op, started, self._now(), ok=False)
            raise
        report_ledger(self._observer, op, started, self._now(), ok=True)
        log_alerts(done.alerts, self._settings.ledger_currency)  # a breach, a block
        if done.full:
            log_full(request_id)
        return done

    def unsettled(self) -> frozenset[str]:
        """Requests whose one money transition the ledger has not yet taken."""
        return frozenset(self._unsettled)

    async def retry_unsettled(self) -> None:
        """One more try for each close the ledger refused; a hold nobody settles is swept.

        A round starts no try once it took a quarter of what the lease leaves beside a heartbeat, so
        it delays the next renewal by that and one try at most. The kinds of close take turns
        (`_in_turn`) and the next round goes on where this one stopped, so stuck closes of one kind,
        or tries that each fill a round, never keep the others from being tried (M-36).
        """
        started, lease = self._now(), self._settings.lease_ms
        budget = (lease - self._settings.heartbeat_ms) // 4
        waiting = dict(self._unsettled)
        kinds: tuple[list[str], ...] = ([], [], [])
        for rid, (decision, _) in waiting.items():
            kinds[2 if rid in self._refused else int(decision.release)].append(rid)
        for turn, rid in _in_turn(kinds, self._turn):
            if self._now() - started >= budget:
                return
            decision, since = waiting[rid]
            over = await self._retried(rid, decision, since)
            self._turn = turn + 1
            self._unsettled.pop(rid, None)
            if over:
                self._refused.discard(rid)
            else:
                self._unsettled[rid] = (decision, since)  # behind the others of its kind

    async def stop(self, streams: Iterable[Awaitable[object]], tasks: set[Task]) -> None:
        """A pipeline that closes: end its open streams and wait for its closes in flight, then
        the last round. Each part ends after the hold's deadline, also when the ledger is silent: a
        close still running then is cancelled and kept (`_booked`), so the last round tries it; a
        hold that no try reaches stays pending until the sweeper charges it, as after a kill."""
        try:
            async with asyncio.timeout(self._read_s):
                await asyncio.gather(*streams, return_exceptions=True)
                await drain(tasks)
        except TimeoutError:
            cut = list(tasks)  # only these: a task started from now on is not waited for
            for task in cut:
                task.cancel()
            await asyncio.gather(*cut, return_exceptions=True)  # psycopg: up to about 10 s
        await self.last_round()
        for rid, (decision, _) in self._unsettled.items():  # the sweeper charges only the hold
            if decision.over:
                _log.error("%s request_id=%s above_nano=%d", _STOPPED, rid, decision.above_nano)

    async def last_round(self) -> None:
        """`retry_unsettled` for a pipeline that closes: bounded, also when the ledger is silent."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self._read_s):
                await self.retry_unsettled()

    async def _retried(self, request_id: str, decision: Decision, since: int) -> bool:
        """One try of an unsettled close; True when there is nothing left to try."""
        lease, gone = self._settings.lease_ms, False
        try:
            done = await self._try(request_id, decision)
            kept = done.total_nano
            if decision.over and kept is not None and kept < decision.charge.nano:
                _log.error("%s request_id=%s", _UNBOOKED, request_id)  # retention took the row
            return True
        except NotFoundError:
            gone = self._now() - since > lease  # its COMMIT cannot be running any more
        except Exception:  # the ledger did not take it: the next round tries again
            gone = False
        if gone and decision.over:
            _log.error("%s request_id=%s", _LOST, request_id)
        return gone or (self._now() - since > _GIVE_UP_LEASES * lease and not decision.over)

    async def _finish_limits(self, call: Call, book: Book, decision: Decision) -> None:
        if call.admit is None:
            return
        with contextlib.suppress(Exception):
            if decision.release:
                await self._limits.release(call.admit)
                return
            await self._limits.complete(call.admit)
            # An answer that counts no tokens (speech, minute-billed audio) replaces no estimate.
            if book.usage is not None and book.usage.tokens:
                key = steps.tpm_key(call.principal.key_id)
                await self._limits.reconcile(call.admit, key, book.usage.tokens)

    async def free_limits(self, admit: Admit | None) -> None:
        if admit is not None:
            with contextlib.suppress(Exception):
                await self._limits.release(admit)

    def _settled(
        self,
        call: Call,
        book: Book,
        closed: Closed,
        ttft_ms: int | None,
        *,
        full: bool,
    ) -> None:
        now, decision, left = self._now(), closed.decision, closed.remaining
        cached = self._chains.get(call.principal.scope_id)  # just refreshed by `remaining`
        chain = cached[1] if cached else None
        event = SettledEvent(
            call.id,
            call.principal.key_id,
            call.principal.scope_id,
            call.inbound.endpoint.path,
            call.prepared.route.catalog_id,
            decision.deployment,
            decision.outcome,
            decision.charge if closed.cost is None else closed.cost,
            book.pricing.worst,
            book.usage,
            max(now - call.started, 0),
            not closed.charged,
            left[0] if left else None,
            chain[0][1] if chain else None,
            full or any(a.review_required for a in decision.attempts),
            ttft_ms,
            decision.attempts[-1].http_status if decision.attempts else None,
            sum(a.latency_ms or 0 for a in decision.attempts),
            decision.attempts[-1] if decision.attempts else None,
        )
        with contextlib.suppress(Exception):  # observers never affect money handling
            self._observer.on_settled(event)

    async def remaining(
        self, scope_id: str, budget_ids: frozenset[str] | None = None
    ) -> tuple[Money, str] | None:
        """Room left in the tightest budget on the key's scope chain, best effort (headers only).

        `budget_ids` limits it to the budgets the call's hold took, so a budget filtered to another
        model is never reported as this call's remainder.
        """
        best: tuple[int, str] | None = None
        try:
            async with asyncio.timeout(self._read_s):
                chain = await self._chain(scope_id)
                now = self._now()
                for sid, path in chain:
                    for row in await self._ledger.totals(sid, now):
                        if budget_ids is not None and row.budget_id not in budget_ids:
                            continue
                        room = max(row.effective_cap_nano - row.spent_nano - row.held_nano, 0)
                        if best is None or room < best[0]:
                            best = (room, path)
        except Exception:
            return None
        return (Money(best[0], self._settings.ledger_currency), best[1]) if best else None

    async def left_after(
        self, scope_id: str, done: Settlement | None, budget_ids: frozenset[str] | None
    ) -> tuple[Money, str] | None:
        """The header after a close: from the settlement's rooms when they cover every budget the
        hold took, else (not applied, late, a period boundary since the hold, a disabled budget, a
        ledger that did not answer) the lock-free read."""
        rooms = done.rooms if done is not None else ()
        if budget_ids is not None and budget_ids <= {r.budget_id for r in rooms}:
            return await self.room_left(scope_id, rooms, budget_ids)
        return await self.remaining(scope_id, budget_ids)  # best effort

    async def room_left(
        self,
        scope_id: str,
        rooms: tuple[BudgetRoom, ...],
        budget_ids: frozenset[str] | None = None,
    ) -> tuple[Money, str] | None:
        """`remaining` from the rooms a hold or settlement returned: no ledger read but the chain.

        Only budgets on the key's chain count (a session's own budget is not), the tightest wins,
        and on a tie the scope nearest the key, as in `remaining`.
        """
        try:
            async with asyncio.timeout(self._read_s):
                chain = await self._chain(scope_id)
        except Exception:
            return None
        depth = {sid: (n, path) for n, (sid, path) in enumerate(chain)}
        best: tuple[int, int, str] | None = None
        for r in rooms:
            if r.scope_id not in depth or (
                budget_ids is not None and r.budget_id not in budget_ids
            ):
                continue
            n, path = depth[r.scope_id]
            candidate = (max(r.room_nano, 0), n, path)
            best = candidate if best is None else min(best, candidate)
        return (Money(best[0], self._settings.ledger_currency), best[2]) if best else None

    async def _chain(self, scope_id: str) -> tuple[tuple[str, str], ...]:
        """The (id, path) links from the scope up to its root, read again after `CHAIN_TTL_MS`."""
        now = self._now()
        cached = self._chains.get(scope_id)
        if cached is not None and now - cached[0] < CHAIN_TTL_MS:
            return cached[1]
        links: list[tuple[str, str]] = []
        current: str | None = scope_id
        while current is not None:
            row = await self._ledger.get_scope(current)
            if row is None or len(links) == len(ScopeKind):  # never watch half a chain (ADR-0041)
                raise LedgerError("the scope chain cannot be read in full")
            links.append((row.id, row.path))
            current = row.parent_id
        self._chains[scope_id] = (now, tuple(links))
        return self._chains[scope_id][1]
