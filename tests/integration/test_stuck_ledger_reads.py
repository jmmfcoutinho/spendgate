"""A ledger read that never answers costs a call a bounded wait, not the call (T-LED-12, NF-03).

The money transitions have their own deadlines. What a call reads besides (the scope chain and the
budget room of its headers) is best effort: it is cut off after the hold's deadline.
"""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.port import (
    AttemptRecord,
    BudgetTotals,
    LedgerUnavailable,
    MoneyLedger,
    ScopeRow,
    Settlement,
)
from tests.fakes.ledger import MoneyLedgerProxy
from tests.integration.harness import CHAT, Stack, async_test, open_stack
from tests.integration.two_ledgers import BOTH, open_on

BODY: dict[str, object] = {
    "model": "alpha", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}],
}  # fmt: skip
KNOBS: dict[str, object] = {"hold_seconds": 0.05}
pytestmark = pytest.mark.serial  # the 50 ms deadline above bounds real ledger work too
GUARD_S = 5.0  # only turns a hang into a failure


class Stuck(MoneyLedgerProxy):
    """Scope and totals reads wait until the test is over."""

    def __init__(self, inner: MoneyLedger) -> None:
        super().__init__(inner)
        self.waits = 0
        self.over = asyncio.Event()  # lets a call that does wait end after it failed the test

    async def get_scope(self, scope_id: str) -> ScopeRow | None:
        self.waits += 1
        await self.over.wait()
        raise LedgerUnavailable("gone")

    async def totals(self, scope_id: str, now: int) -> tuple[BudgetTotals, ...]:
        self.waits += 1
        await self.over.wait()
        raise LedgerUnavailable("gone")


class StuckTotals(Stuck):
    """The chain can be read, the totals cannot, and a settlement says nothing about the room."""

    async def get_scope(self, scope_id: str) -> ScopeRow | None:
        return await self.inner.get_scope(scope_id)

    async def settle(
        self, request_id: str, charge_nano: int, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        done = await self.inner.settle(request_id, charge_nano, attempts, now)
        return replace(done, rooms=())


async def answered(
    s: Stack, stream: bool, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str]]:
    call = asyncio.ensure_future(s.post(CHAT, BODY | {"stream": stream}, headers=headers))
    done, _ = await asyncio.wait({call}, timeout=GUARD_S)
    if isinstance(ledger := s.pipeline._ledger, Stuck):
        ledger.over.set()
    r = await call
    assert done, "the call waited for a read that never answers"
    return r.status_code, dict(r.headers)


@pytest.mark.parametrize("kind", BOTH)
@pytest.mark.parametrize("wrap", [Stuck, StuckTotals])
@async_test
async def test_t_led_12_an_answer_does_not_wait_for_ever_for_its_budget_header(
    tmp_path: Path, wrap: Callable[[MoneyLedger], MoneyLedger], kind: str
) -> None:
    async with open_on(kind, tmp_path, wrap, pipeline_kwargs=KNOBS) as s:
        status, headers = await answered(s, stream=False)
        assert status == 200 and "x-spendgate-cost" in headers
        assert "x-spendgate-budget-remaining" not in headers
        spent, held = await s.totals()
        assert spent > 0 and held == 0  # settled before the read


@async_test
async def test_t_led_12_a_stream_whose_reads_hang_is_refused_unsent_within_the_deadlines(
    tmp_path: Path,
) -> None:
    """The stream watch reads a session's clock (ADR-0045): a stream in a session cannot open
    unwatched."""
    timed = SessionDefaults(max_seconds=600)
    async with open_stack(
        tmp_path, wrap_ledger=Stuck, pipeline_kwargs=KNOBS, session_defaults=timed
    ) as s:
        status, _ = await answered(s, stream=True, headers={"X-Spendgate-Session": "run-1"})
        assert status == 503
        s.assert_no_contact()
        ledger = s.pipeline._ledger
        assert isinstance(ledger, Stuck)
        assert ledger.waits == 2  # what the stream watch needs, then the header of the refusal
        assert await s.totals() == (0, 0)


@async_test
async def test_t_led_12_a_stream_that_needs_no_read_to_be_watched_goes_without_its_header(
    tmp_path: Path,
) -> None:
    """Outside a session the hold already said all the watch needs: only the header waits."""
    async with open_stack(tmp_path, wrap_ledger=Stuck, pipeline_kwargs=KNOBS) as s:
        status, headers = await answered(s, stream=True)
        assert status == 200 and "x-spendgate-budget-remaining" not in headers
        assert s.fake.calls == 1
