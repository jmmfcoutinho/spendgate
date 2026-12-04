"""A pipeline that closes ends in a known time, also when the ledger is alive but silent (T-LED-09).

The drain (open streams, closes and give-backs still running) ends after the hold's deadline, as
the last round after it does (#169). A close the drain cuts is kept: the last round tries it once
more, and a hold that no try reaches stays pending until the sweeper charges it, as after a kill.
On either ledger, its money is booked once: never lost, never twice.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from spendgate.core.outcomes import ReservationState
from spendgate.ledger.port import (
    AttemptRecord,
    Held,
    HoldRequest,
    LedgerUnavailable,
    Refused,
    Settlement,
)
from spendgate.pipeline.model import CHAT
from tests.integration.harness import Stack, async_test
from tests.integration.test_close_retry import Partial
from tests.integration.test_gateway_streaming import BODY as STREAM_BODY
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
    tmp_path: Path, kind: str
) -> None:
    """The ledger stays silent: the cut settle is kept, its hold stays pending and is swept in full,
    once."""
    ledger = Stalled()
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=KWARGS | DEADLINE) as s:
        rid = await cancelled_call(s, ledger)
        assert await closed_in_time(s, ledger), "aclose waited for a settle the ledger never ends"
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
        with LoopClock() as clock:
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            closing = asyncio.ensure_future(s.pipeline.aclose())
            early, _ = await asyncio.wait({closing}, timeout=1)
            assert not early and ledger.tries == 1, "the drain ended before its deadline"
            clock.ahead += deadline + 2
            await asyncio.wait_for(wait_for_tries(ledger, 2), 5)
            middle, _ = await asyncio.wait({closing}, timeout=0.2)
            clock.ahead += deadline + 2
            late, _ = await asyncio.wait({closing}, timeout=5)  # only turns a hang into a failure
            ledger.over.set()
            await closing
        assert not middle, "the last round ended before its deadline"
        assert late, "the close outlived twice the hold deadline"
        assert len(s.pipeline.unsettled()) == 1  # nothing is forgotten: its hold is swept


async def wait_for_tries(ledger: Stalled, count: int) -> None:
    while ledger.tries < count:
        await asyncio.sleep(0.01)
