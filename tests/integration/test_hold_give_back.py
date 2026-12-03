"""A client that leaves while its failed hold is being given back loses nothing (M-35, T-LED-07).

The ledger fails a hold, so the call is refused and the hold, which may have committed, is released.
That release waits on the same troubled ledger: a cancel during the wait must neither keep the
key's concurrency slot nor leave a committed hold to the sweeper, as nothing was sent.
"""

import asyncio
from pathlib import Path

import pytest

from spendgate.core.limits import InMemoryLimitStore, used
from spendgate.ledger.port import (
    AttemptRecord,
    Held,
    HoldRequest,
    LedgerUnavailable,
    Refused,
    Settlement,
)
from tests.integration.harness import Stack, async_test
from tests.integration.test_close_retry import Partial
from tests.integration.two_ledgers import BOTH, open_on


class Outage(Partial):
    """Holds fail (after their COMMIT, if `commits`); a release waits for `answer`, then fails
    while `down`."""

    def __init__(self, *, commits: bool) -> None:
        self.commits, self.down = commits, True
        self.releasing, self.answer = asyncio.Event(), asyncio.Event()

    async def hold(self, request: HoldRequest) -> Held | Refused:
        if not self.down or self.commits:
            held = await self.inner.hold(request)
            if not self.down:
                return held
        raise LedgerUnavailable("server closed the connection unexpectedly")

    async def release(
        self, request_id: str, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        self.releasing.set()
        await self.answer.wait()
        if self.down:
            raise LedgerUnavailable("down")
        return await self.inner.release(request_id, attempts, now)


def slots(s: Stack) -> int:
    """Calls the key's concurrency limits count as in flight."""
    store = s.pipeline._limits
    assert isinstance(store, InMemoryLimitStore)
    return sum(used(st) for name, st in store._states.items() if name.startswith("concurrency:"))


async def cancel_while_given_back(s: Stack, ledger: Outage) -> None:
    ledger.releasing.clear()
    call = asyncio.ensure_future(s.chat())
    await asyncio.wait_for(ledger.releasing.wait(), 5)
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    assert call.cancelled()


@pytest.mark.parametrize("kind", BOTH)
@pytest.mark.parametrize("commits", [False, True], ids=["nothing-committed", "committed"])
@pytest.mark.parametrize("down", [False, True], ids=["release-works", "release-fails"])
@async_test
async def test_t_led_07_m35_a_cancel_during_the_give_back_keeps_no_slot_and_no_hold(
    tmp_path: Path, commits: bool, down: bool, kind: str
) -> None:
    ledger = Outage(commits=commits)
    async with open_on(kind, tmp_path, ledger.wrap, max_concurrent=2) as s:
        for _ in range(2):  # the key's whole concurrency
            await cancel_while_given_back(s, ledger)
        ledger.down = down
        ledger.answer.set()
        await s.pipeline.drain()
        assert slots(s) == 0
        ledger.down = False
        await s.pipeline.renew_leases()  # retries what the ledger did not take
        s.clock.advance(seconds=3600)
        assert (await s.ledger.sweep_expired(s.clock.now())).expired == ()
        assert await s.totals() == (0, 0)  # never charged: nothing was sent
        assert (await s.chat()).status_code == 200
