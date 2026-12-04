"""A pipeline that closes ends in a known time, also when the ledger is alive but silent (T-LED-09).

The drain (open streams, closes and give-backs still running) ends after the hold's deadline, as
the last round after it does (#169). A close the drain cuts is kept: the last round tries it once
more, and a hold that no try reaches stays pending until the sweeper charges it, as after a kill.
On either ledger, its money is booked once: never lost, never twice.
"""

import asyncio
import json
import logging
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
import psycopg
import pytest

from spendgate.core.budgets import ScopeKind
from spendgate.core.outcomes import ReservationState
from spendgate.ledger.port import (
    AttemptRecord,
    Held,
    HoldRequest,
    LedgerUnavailable,
    Refused,
    Settlement,
)
from spendgate.ledger.sqlite import SqliteLedger
from spendgate.pipeline.closing import _STOPPED as STOPPED
from spendgate.pipeline.model import CHAT
from tests.contract.rig import POSTGRES_URL_ENV, workdir_location
from tests.fakes import Script
from tests.integration.harness import NOW_MS, Stack, async_test
from tests.integration.stream_rig import GatedStream, GatedUpstream
from tests.integration.test_close_retry import Partial
from tests.integration.test_gateway_streaming import BODY as STREAM_BODY
from tests.integration.test_unsettled_closes import USAGE_OVER
from tests.integration.test_unsettled_turns import KWARGS, LoopClock
from tests.integration.two_ledgers import BOTH, open_on
from tests.integration.uploads import Body, bearer

DEADLINE = {"hold_seconds": 0.05}


class Stalled(Partial):
    """The ledger is alive but answers none of its first `stalls` closes until `over` (a paused
    server). With `commit`, such a close is committed first and only its reply never comes."""

    def __init__(self, stalls: int = 1_000, *, commit: bool = False) -> None:
        self.stalls, self.commit, self.stall_holds = stalls, commit, False
        self.waiting, self.over = asyncio.Event(), asyncio.Event()
        self.tries = 0  # closes that reached the ledger

    async def _stalled(self) -> None:
        self.waiting.set()
        await self.over.wait()  # lets a test that failed end; a cut never gets here
        raise LedgerUnavailable("gone")

    async def _close(self, run: Callable[[], Awaitable[Settlement]]) -> Settlement:
        self.tries += 1
        if not self.stalls:
            return await run()
        self.stalls -= 1
        if self.commit:
            await run()
        await self._stalled()
        raise AssertionError("unreachable")

    async def hold(self, request: HoldRequest) -> Held | Refused:
        held = await self.inner.hold(request)
        if self.stall_holds:  # committed; the reply never comes
            await self._stalled()
        return held

    async def settle(
        self, request_id: str, charge_nano: int, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        return await self._close(lambda: self.inner.settle(request_id, charge_nano, attempts, now))

    async def release(
        self, request_id: str, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        return await self._close(lambda: self.inner.release(request_id, attempts, now))


async def cancelled_call(s: Stack, ledger: Stalled) -> str:
    """A call whose settle reached the ledger, stopped as uvicorn stops it at the drain deadline."""
    call = asyncio.ensure_future(s.chat())
    await asyncio.wait_for(ledger.waiting.wait(), 5)
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    return s.observer.held[-1].request_id


async def closed_in_time(s: Stack, ledger: Stalled, seconds: float = 5) -> bool:
    """Whether `aclose` returned in time; then the ledger is let go (a hang fails, never blocks)."""
    closing = asyncio.ensure_future(s.pipeline.aclose())
    done, _ = await asyncio.wait({closing}, timeout=seconds)
    ledger.over.set()
    await closing
    return bool(done)


async def booked(s: Stack, rid: str) -> tuple[ReservationState, int]:
    row = await s.ledger.get_reservation(rid)
    assert row is not None
    return row.state, row.charged_nano or 0


def hold_of(s: Stack, rid: str) -> int:
    return next(e.hold.nano for e in s.observer.held if e.request_id == rid)


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_a_settle_in_flight_does_not_keep_a_pipeline_that_closes_waiting(
    tmp_path: Path, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The ledger stays silent: the cut settle is kept, its hold stays pending and is swept in full,
    once. Its charge is below the hold: the sweeper's charge covers it, and no error is logged."""
    ledger = Stalled()
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=KWARGS | DEADLINE) as s:
        rid = await cancelled_call(s, ledger)
        with caplog.at_level(logging.ERROR, logger="spendgate.pipeline"):
            assert await closed_in_time(s, ledger), (
                "aclose waited for a settle the ledger never ends"
            )
        assert STOPPED not in caplog.text
        assert ledger.tries == 2  # the cut settle, then its try in the last round
        assert s.pipeline.unsettled() == {rid}  # kept, not forgotten
        assert await booked(s, rid) == (ReservationState.PENDING, 0)
        s.clock.advance(ms=s.settings.lease_ms + 1)
        await s.ledger.sweep_expired(s.clock.now())
        await s.ledger.sweep_expired(s.clock.now())  # a second pass finds nothing more
        hold = hold_of(s, rid)
        assert await booked(s, rid) == (ReservationState.EXPIRED, hold)
        assert await s.totals() == (hold, 0)


@pytest.mark.parametrize("commit", [False, True], ids=["unsent", "committed"])
@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_a_settle_the_drain_cuts_is_booked_once_by_the_last_round(
    tmp_path: Path, kind: str, commit: bool
) -> None:
    """Cut before it reached the ledger, or after the ledger committed it and before the reply:
    either way the last round's try leaves one settlement at the call's charge, not the hold."""
    ledger = Stalled(stalls=1, commit=commit)
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=KWARGS | DEADLINE) as s:
        rid = await cancelled_call(s, ledger)
        assert await closed_in_time(s, ledger)
        assert ledger.tries == 2 and s.pipeline.unsettled() == frozenset()
        state, charged = await booked(s, rid)
        assert state is ReservationState.SETTLED and 0 < charged < hold_of(s, rid)
        assert await s.totals() == (charged, 0)  # booked once
        assert sum(c.charged_nano for c in await s.ledger.get_calls(rid)) == charged


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_a_give_back_the_drain_cuts_is_released_by_the_last_round(
    tmp_path: Path, kind: str
) -> None:
    """The hold committed, its reply never came: the call was refused, and its give-back still
    waits for the hold when the pipeline closes. The last round releases the hold at 0."""
    ledger = Stalled(stalls=0)
    ledger.stall_holds = True
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=KWARGS | DEADLINE) as s:
        assert (await s.chat()).status_code == 503
        rid = s.observer.refused[-1].request_id
        assert await booked(s, rid) == (ReservationState.PENDING, 0)
        assert await closed_in_time(s, ledger), "aclose waited for a hold the ledger never ends"
        assert ledger.tries == 1 and s.pipeline.unsettled() == frozenset()
        assert await booked(s, rid) == (ReservationState.RELEASED, 0)
        assert await s.totals() == (0, 0)


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_an_open_stream_does_not_keep_a_pipeline_that_closes_waiting(
    tmp_path: Path, kind: str
) -> None:
    """A stream nobody finished: closing it settles it, and that settle is cut and tried again."""
    ledger = Stalled(stalls=1)
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=KWARGS | DEADLINE) as s:
        raw = json.dumps(STREAM_BODY).encode()
        reply = await s.pipeline.serve(CHAT, bearer(s), Body([raw]))
        assert reply.stream is not None
        rid = s.observer.held[-1].request_id
        assert await closed_in_time(s, ledger), "aclose waited for a stream's settle"
        assert ledger.tries == 2 and s.pipeline.unsettled() == frozenset()
        hold = hold_of(s, rid)
        assert await booked(s, rid) == (ReservationState.SETTLED, hold)  # no usage seen: M-13
        assert await s.totals() == (hold, 0)


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_a_pipeline_that_closes_ends_within_twice_the_hold_deadline(
    tmp_path: Path, kind: str
) -> None:
    """The deadline is 30 s. The drain still waits after 1 s; 2 s past the deadline it has been
    cut and the last round waits; 2 s past a second deadline, the close has ended."""
    ledger, deadline = Stalled(), 30.0
    kwargs = KWARGS | {"hold_seconds": deadline}
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=kwargs) as s:
        call = asyncio.ensure_future(s.chat())
        await asyncio.wait_for(ledger.waiting.wait(), 5)
        closing: asyncio.Future[None] | None = None
        with LoopClock() as clock:
            try:
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)
                closing = asyncio.ensure_future(s.pipeline.aclose())
                early, _ = await asyncio.wait({closing}, timeout=1)
                assert not early and ledger.tries == 1, "the drain ended before its deadline"
                clock.ahead += deadline + 2
                await asyncio.wait_for(wait_for_tries(ledger, 2), 5)
                middle, _ = await asyncio.wait({closing}, timeout=0.2)
                clock.ahead += deadline + 2
                late, _ = await asyncio.wait({closing}, timeout=5)  # a hang fails, never blocks
            finally:  # a regression fails here instead of hanging
                ledger.over.set()
                if closing is not None:
                    await closing
        assert not middle, "the last round ended before its deadline"
        assert late, "the close outlived twice the hold deadline"
        assert len(s.pipeline.unsettled()) == 1  # nothing is forgotten: its hold is swept


async def wait_for_tries(ledger: Stalled, count: int) -> None:
    while ledger.tries < count:
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_m03_usage_above_the_hold_a_stop_cannot_book_is_logged(
    tmp_path: Path, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The sweeper will charge the hold, not the usage above it: the stop names what is lost."""
    ledger = Stalled()
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=KWARGS | DEADLINE) as s:
        s.fake.enqueue(Script(usage=USAGE_OVER))
        rid = await cancelled_call(s, ledger)
        with caplog.at_level(logging.ERROR, logger="spendgate.pipeline"):
            assert await closed_in_time(s, ledger)
        (line,) = [r.getMessage() for r in caplog.records if STOPPED in r.getMessage()]
        assert f"request_id={rid} " in line
        assert int(line.rsplit("above_nano=", 1)[1]) > 0
        assert await booked(s, rid) == (ReservationState.PENDING, 0)


class DeadPeerStream(GatedStream):
    """An upstream connection whose close never returns (a peer gone without a word)."""

    async def aclose(self) -> None:
        await asyncio.Event().wait()


class DeadPeerUpstream(GatedUpstream):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        headers = {"content-type": "text/event-stream"}
        return httpx.Response(200, headers=headers, stream=DeadPeerStream(), request=request)


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_a_stream_cut_before_its_settle_keeps_its_decision(
    tmp_path: Path, kind: str
) -> None:
    """The drain's deadline falls while the stream drops its upstream connection, before its settle
    was tried: the decision is kept, and the last round settles it once."""
    ledger = Stalled(stalls=0)
    sender = httpx.AsyncClient(transport=DeadPeerUpstream())
    knobs = KWARGS | DEADLINE | {"sender": sender}
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=knobs) as s:
        raw = json.dumps(STREAM_BODY).encode()
        reply = await s.pipeline.serve(CHAT, bearer(s), Body([raw]))
        assert reply.stream is not None
        rid = s.observer.held[-1].request_id
        assert await closed_in_time(s, ledger), "aclose waited for an upstream close"
        assert ledger.tries == 1 and s.pipeline.unsettled() == frozenset()
        hold = hold_of(s, rid)
        assert await booked(s, rid) == (ReservationState.SETTLED, hold)  # no usage seen: M-13
        assert await s.totals() == (hold, 0)


class Gate(Partial):
    """The first settle waits for `go`, then runs on the real ledger."""

    def __init__(self) -> None:
        self.waiting, self.go, self.first = asyncio.Event(), asyncio.Event(), True

    async def settle(
        self, request_id: str, charge_nano: int, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        if self.first:
            self.first = False
            self.waiting.set()
            await self.go.wait()
        return await self.inner.settle(request_id, charge_nano, attempts, now)


@pytest.mark.postgres
@async_test
async def test_t_led_09_a_settle_waiting_for_a_postgres_row_lock_is_cut_and_swept_once(
    tmp_path: Path,
) -> None:
    """Another session locks the reservation row: the settle waits inside the database (its lock
    timeout is 2 s a try). The stop cancels it there, and the last round's try too: no query is
    left waiting, the hold stays pending, and the sweeper charges it once."""
    if not os.environ.get(POSTGRES_URL_ENV):
        pytest.skip(f"{POSTGRES_URL_ENV} is not set")
    ledger = Gate()
    knobs = KWARGS | {"hold_seconds": 0.5}
    async with open_on("postgres", tmp_path, ledger.wrap, pipeline_kwargs=knobs) as s:
        call = asyncio.ensure_future(s.chat())
        await asyncio.wait_for(ledger.waiting.wait(), 5)
        rid = s.observer.held[-1].request_id
        dsn = workdir_location("postgres", tmp_path)
        async with await psycopg.AsyncConnection.connect(dsn) as locker:
            await locker.execute("SELECT id FROM reservations WHERE id = %s FOR UPDATE", (rid,))
            ledger.go.set()
            await asyncio.sleep(0.2)  # the settle now waits for the row
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            started = time.monotonic()
            await asyncio.wait_for(s.pipeline.aclose(), 30)
            took = time.monotonic() - started
            cursor = await locker.execute("SELECT count(*) FROM pg_locks WHERE NOT granted")
            waiting = await cursor.fetchone()
            await locker.rollback()
        assert took < 1.9, f"aclose took {took:.1f} s: a try waited out its lock timeout"
        assert waiting == (0,)  # both tries were cancelled in the database
        assert s.pipeline.unsettled() == {rid}
        assert await booked(s, rid) == (ReservationState.PENDING, 0)
        s.clock.advance(ms=s.settings.lease_ms + 1)
        await s.ledger.sweep_expired(s.clock.now())
        await s.ledger.sweep_expired(s.clock.now())
        hold = hold_of(s, rid)
        assert await booked(s, rid) == (ReservationState.EXPIRED, hold)
        assert await s.totals() == (hold, 0)


@async_test
async def test_t_led_09_closing_a_sqlite_ledger_waits_for_one_try_not_for_those_behind_it(
    tmp_path: Path,
) -> None:
    """Another process holds the write lock: each try waits out the busy timeout (1 s here). The
    close waits for the one that holds the connection; the four queued behind it give up."""
    path = tmp_path / "ledger.db"
    ledger = SqliteLedger.open(path, busy_timeout_ms=1_000)
    org = await ledger.create_scope(ScopeKind.ORG, "acme", None, now=NOW_MS)
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        tries = [
            asyncio.ensure_future(ledger.create_scope(ScopeKind.USER, f"u{n}", org.id, now=NOW_MS))
            for n in range(5)
        ]
        await asyncio.sleep(0.2)  # one try holds the connection, the others wait for it
        started = time.monotonic()
        await asyncio.to_thread(ledger.close)
        took = time.monotonic() - started
        results = await asyncio.gather(*tries, return_exceptions=True)
    finally:
        other.execute("ROLLBACK")
        other.close()
    assert took < 1.9, f"close took {took:.1f} s: it waited for the queued tries too"
    assert all(isinstance(r, LedgerUnavailable) for r in results)
