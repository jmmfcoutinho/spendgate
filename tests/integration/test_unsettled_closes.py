"""Closes the ledger did not take: they never delay the renewal (M-36, T-LED-08), and usage above
the hold is booked however long the ledger was away (M-03, T-LED-09).
"""

import logging
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest

from spendgate.core.outcomes import ReservationState
from spendgate.ledger.port import (
    AttemptRecord,
    Held,
    HoldRequest,
    LedgerUnavailable,
    NotFoundError,
    Refused,
    Settlement,
)
from spendgate.ledger.usage_flow import calls_batch_flow
from tests.fakes import FakeUsage, Script
from tests.integration.harness import Stack, async_test, open_stack
from tests.integration.test_close_retry import Partial, SettleDown, no_sleep
from tests.integration.two_ledgers import BOTH, open_on

LEASE_S, BEAT_S = 60, 20
USAGE_OVER = FakeUsage(input_tokens=5_000, output_tokens=100)  # "hi" is held at a few tokens


class NoHold(Partial):
    """Holds fail without committing anything; every close and renewal is recorded in order."""

    def __init__(self) -> None:
        self.down = True
        self.calls: list[str] = []
        self.slow: Callable[[], None] = lambda: None

    async def hold(self, request: HoldRequest) -> Held | Refused:
        if self.down:
            raise LedgerUnavailable("canceling statement due to lock timeout")
        return await self.inner.hold(request)

    async def release(
        self, request_id: str, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        self.calls.append(request_id)
        self.slow()
        return await self.inner.release(request_id, attempts, now)

    async def renew_all(self, *args: object) -> tuple[str, ...]:
        self.calls.append("renew")
        return await self.inner.renew_all(*args)  # type: ignore[arg-type]


async def refused(s: Stack, count: int) -> None:
    for _ in range(count):
        assert (await s.chat()).status_code == 503


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_08_m36_leases_are_renewed_before_any_close_is_retried(
    tmp_path: Path, kind: str
) -> None:
    ledger = NoHold()
    async with open_on(kind, tmp_path, ledger.wrap) as s:
        await refused(s, 5)
        ledger.calls.clear()
        await s.pipeline.renew_leases()
        assert ledger.calls[0] == "renew"
        assert len(ledger.calls) == 6  # and then each of the five is retried


@async_test
async def test_t_led_08_m36_closes_are_retried_although_the_renewal_failed(tmp_path: Path) -> None:
    class RenewDown(NoHold):
        async def renew_all(self, *args: object) -> tuple[str, ...]:
            raise LedgerUnavailable("one statement failed")

    ledger = RenewDown()
    async with open_stack(tmp_path, wrap_ledger=ledger.wrap) as s:
        await refused(s, 1)
        ledger.calls.clear()
        await s.pipeline.renew_leases()
        assert len(ledger.calls) == 1


@async_test
async def test_t_led_08_m36_a_hold_that_never_committed_is_retried_for_one_lease_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Its COMMIT may still be running when the first release finds nothing, so not at once."""
    ledger = NoHold()
    async with open_stack(tmp_path, wrap_ledger=ledger.wrap) as s:
        await refused(s, 3)
        s.clock.advance(seconds=LEASE_S)
        await s.pipeline.renew_leases()
        assert len(s.pipeline.unsettled()) == 3
        s.clock.advance(seconds=BEAT_S)
        await s.pipeline.renew_leases()
        assert s.pipeline.unsettled() == frozenset()
        assert s.pipeline._closer._refused == set()  # forgotten with them
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]  # nothing was lost


@async_test
async def test_t_led_08_m36_a_round_of_retries_is_short_and_the_next_one_goes_on_with_the_rest(
    tmp_path: Path,
) -> None:
    """Each retry takes a second. A round may take a quarter of what the lease leaves beside the
    heartbeat (10 s of 40) before it starts no other, and no close waits behind its own kind."""
    ledger = NoHold()
    async with open_stack(tmp_path, wrap_ledger=ledger.wrap) as s:
        await refused(s, 30)
        ledger.slow = lambda: s.clock.advance(seconds=1)
        seen: list[set[str]] = []
        for _ in range(3):
            ledger.calls.clear()
            await s.pipeline.renew_leases()
            seen.append(set(ledger.calls) - {"renew"})
        assert [len(ids) for ids in seen] == [10, 10, 10]
        assert len(seen[0] | seen[1] | seen[2]) == 30


async def over_the_hold(s: Stack) -> tuple[str, int, int]:
    """A call whose usage costs more than its hold and whose close the ledger does not take."""
    s.fake.enqueue(Script(usage=USAGE_OVER))
    r = await s.chat()
    assert r.status_code == 200
    (event,) = s.observer.settled
    assert event.charged.nano > event.hold.nano
    return event.request_id, event.charged.nano, event.hold.nano


async def outage(s: Stack, leases: int) -> None:
    for _ in range(leases * LEASE_S // BEAT_S):
        s.clock.advance(seconds=BEAT_S)
        await s.pipeline.renew_leases()


@pytest.mark.parametrize("kind", BOTH)
@pytest.mark.parametrize("leases", [1, 9, 11, 60])
@async_test
async def test_t_led_09_m03_usage_above_the_hold_is_booked_after_an_outage_of_any_length(
    tmp_path: Path, leases: int, kind: str
) -> None:
    ledger = SettleDown()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=kwargs) as s:
        rid, charge, hold = await over_the_hold(s)
        await outage(s, leases)
        swept = (await s.ledger.sweep_expired(s.clock.now() + LEASE_S * 1000)).expired
        assert swept == (rid,)
        assert await s.totals() == (hold, 0)
        ledger.down = False
        await s.pipeline.renew_leases()
        assert await s.totals() == (charge, 0)
        row = await s.ledger.get_reservation(rid)
        assert row is not None
        assert (row.state, row.charged_nano) == (ReservationState.EXPIRED, charge)
        assert s.pipeline.unsettled() == frozenset()


@pytest.mark.parametrize("status", [200, 500], ids=["below-the-hold", "the-whole-hold"])
@async_test
async def test_t_led_09_a_close_with_nothing_above_the_hold_is_dropped_after_ten_leases(
    tmp_path: Path, status: int
) -> None:
    """The sweeper charged the full hold: all that is lost is what the calls row would say."""
    ledger = SettleDown()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_stack(tmp_path, wrap_ledger=ledger.wrap, pipeline_kwargs=kwargs) as s:
        s.fake.enqueue(Script(status=status))
        await s.chat()
        (event,) = s.observer.settled
        assert (event.charged == event.hold) is (status == 500)
        await outage(s, 10)
        assert len(s.pipeline.unsettled()) == 1
        await outage(s, 1)
        assert s.pipeline.unsettled() == frozenset()


@async_test
async def test_t_led_09_usage_above_a_hold_the_ledger_no_longer_knows_is_logged_and_dropped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Retention or a restored backup took the reservation: nothing can ever be booked on it."""

    class Gone(SettleDown):
        async def settle(
            self, request_id: str, charge_nano: int, attempts: tuple[AttemptRecord, ...], now: int
        ) -> Settlement:
            if not self.down:
                raise NotFoundError(f"reservation {request_id} does not exist")
            return await super().settle(request_id, charge_nano, attempts, now)

    ledger = Gone()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_stack(tmp_path, wrap_ledger=ledger.wrap, pipeline_kwargs=kwargs) as s:
        rid, _, _ = await over_the_hold(s)
        await outage(s, 2)
        ledger.down = False
        with caplog.at_level(logging.ERROR, logger="spendgate.pipeline"):
            await s.pipeline.renew_leases()
        assert s.pipeline.unsettled() == frozenset()
        assert [r.getMessage() for r in caplog.records] == [
            f"a charge above its hold was lost, the ledger has no such hold request_id={rid}"
        ]


class Outage(NoHold):
    """Nothing is taken while `down`, holds nor closes; afterwards a close takes 100 ms."""

    def __init__(self) -> None:
        super().__init__()
        self.closes_down = True

    async def settle(
        self, request_id: str, charge_nano: int, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        if self.closes_down:
            raise LedgerUnavailable("gone")
        self.slow()
        return await self.inner.settle(request_id, charge_nano, attempts, now)

    async def release(
        self, request_id: str, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        if self.closes_down:
            raise LedgerUnavailable("gone")
        return await super().release(request_id, attempts, now)


@pytest.mark.parametrize("end", ["settle", "release"])
@pytest.mark.parametrize("refused_first", [0, 150, 300, 450])
@async_test
async def test_t_led_08_m36_a_real_close_never_waits_behind_the_holds_that_were_refused(
    tmp_path: Path, refused_first: int, end: str
) -> None:
    """Calls refused in a 15 s outage, then one real call whose close it also cost. Were they
    tried first, its lease would run out and the sweeper would charge the whole hold."""
    ledger = Outage()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_stack(
        tmp_path, wrap_ledger=ledger.wrap, pipeline_kwargs=kwargs, attempts=1
    ) as s:
        await refused(s, refused_first)
        ledger.down = False  # this one hold commits; its close does not
        s.fake.enqueue(
            Script(status=429)
            if end == "release"
            else Script(usage=FakeUsage(input_tokens=1, output_tokens=1))
        )
        rid = (await s.chat()).headers["x-spendgate-request-id"]
        s.clock.advance(seconds=15)
        ledger.closes_down = False
        ledger.slow = lambda: s.clock.advance(ms=100)
        for _ in range(40):
            await s.pipeline.renew_leases()
            await s.ledger.sweep_expired(s.clock.now())
            row = await s.ledger.get_reservation(rid)
            assert row is not None
            if row.state is not ReservationState.PENDING:
                break
            s.clock.advance(seconds=BEAT_S)
        assert row is not None
        (event,) = s.observer.settled
        settled = ReservationState.SETTLED if end == "settle" else ReservationState.RELEASED
        assert (row.state, row.charged_nano or 0) == (settled, event.charged.nano)
        assert await s.totals() == (event.charged.nano, 0)


@async_test
async def test_t_led_08_m36_settles_are_tried_before_releases(tmp_path: Path) -> None:
    """Of two real closes the one that costs more if it is swept, whichever failed first."""

    class Ordered(Outage):
        async def settle(
            self, request_id: str, charge_nano: int, attempts: tuple[AttemptRecord, ...], now: int
        ) -> Settlement:
            self.calls.append(request_id)
            return await super().settle(request_id, charge_nano, attempts, now)

    ledger = Ordered()
    ledger.down = False
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_stack(
        tmp_path, wrap_ledger=ledger.wrap, pipeline_kwargs=kwargs, attempts=1
    ) as s:
        s.fake.enqueue(Script(status=429))
        free = (await s.chat()).headers["x-spendgate-request-id"]
        charged = (await s.chat()).headers["x-spendgate-request-id"]
        ledger.closes_down = False
        ledger.calls.clear()
        await s.pipeline.renew_leases()
        assert ledger.calls == ["renew", charged, free]


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_an_excess_the_ledger_can_no_longer_book_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """The hold was swept and retention took its `calls` row: the ledger has nothing to rewrite, so
    it books nothing more and says so. Nothing here may take that for a booking."""
    ledger = SettleDown()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=kwargs) as s:
        rid, _, hold = await over_the_hold(s)
        await s.ledger.sweep_expired(s.clock.now() + 2 * LEASE_S * 1000)
        await s.ledger._run(partial(calls_batch_flow, s.clock.now() + 9 * 86_400_000, 10))
        ledger.down = False
        with caplog.at_level(logging.ERROR, logger="spendgate.pipeline"):
            await s.pipeline.renew_leases()
        assert await s.totals() == (hold, 0)
        assert s.pipeline.unsettled() == frozenset()
        assert [r.getMessage() for r in caplog.records] == [
            "a charge above its hold was not booked, the hold was swept and has no call left to "
            f"update request_id={rid}"
        ]


@async_test
async def test_t_led_09_a_late_settle_that_books_or_has_nothing_to_book_logs_no_loss(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ledger = SettleDown()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_stack(tmp_path, wrap_ledger=ledger.wrap, pipeline_kwargs=kwargs) as s:
        await over_the_hold(s)
        assert (await s.chat()).status_code == 200  # this one is below its hold
        await s.ledger.sweep_expired(s.clock.now() + 2 * LEASE_S * 1000)
        ledger.down = False
        with caplog.at_level(logging.ERROR, logger="spendgate.pipeline"):
            await s.pipeline.renew_leases()
        assert s.pipeline.unsettled() == frozenset() and not caplog.records


@async_test
async def test_t_led_09_a_close_below_its_hold_whose_call_is_gone_lost_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ledger = SettleDown()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_stack(tmp_path, wrap_ledger=ledger.wrap, pipeline_kwargs=kwargs) as s:
        assert (await s.chat()).status_code == 200
        await s.ledger.sweep_expired(s.clock.now() + 2 * LEASE_S * 1000)
        await s.ledger._run(partial(calls_batch_flow, s.clock.now() + 9 * 86_400_000, 10))
        ledger.down = False
        with caplog.at_level(logging.ERROR, logger="spendgate.pipeline"):
            await s.pipeline.renew_leases()
        assert s.pipeline.unsettled() == frozenset() and not caplog.records


@async_test
async def test_t_led_09_a_settle_whose_reply_was_lost_is_no_loss(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """It booked everything before the lease ended: the retry finds the hold settled."""

    class LostReply(SettleDown):
        async def settle(
            self, request_id: str, charge_nano: int, attempts: tuple[AttemptRecord, ...], now: int
        ) -> Settlement:
            done = await self.inner.settle(request_id, charge_nano, attempts, now)
            if self.down:
                raise LedgerUnavailable("commit reply lost")
            return done

    ledger = LostReply()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_stack(tmp_path, wrap_ledger=ledger.wrap, pipeline_kwargs=kwargs) as s:
        _, charge, _ = await over_the_hold(s)
        ledger.down = False
        with caplog.at_level(logging.ERROR, logger="spendgate.pipeline"):
            await s.pipeline.renew_leases()
        assert s.pipeline.unsettled() == frozenset() and not caplog.records
        assert await s.totals() == (charge, 0)


class LateReplyLost(SettleDown):
    """`settle` fails while `down`; while `lose` it commits and the reply is lost."""

    lose = False

    async def settle(
        self, request_id: str, charge_nano: int, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        done = await super().settle(request_id, charge_nano, attempts, now)
        if self.lose:
            raise LedgerUnavailable("commit reply lost")
        return done


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_a_late_settle_whose_reply_was_lost_is_no_loss(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """The hold was swept and a retry booked the excess, but its reply was lost: the next retry
    finds the charge booked, by a late settle that has nothing left to do, and logs no loss."""
    ledger = LateReplyLost()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=kwargs) as s:
        rid, charge, _ = await over_the_hold(s)
        await s.ledger.sweep_expired(s.clock.now() + 2 * LEASE_S * 1000)
        ledger.down, ledger.lose = False, True
        await s.pipeline.renew_leases()
        assert s.pipeline.unsettled() == {rid}
        assert await s.totals() == (charge, 0)  # booked: only the reply was lost
        ledger.lose = False
        with caplog.at_level(logging.ERROR, logger="spendgate.pipeline"):
            await s.pipeline.renew_leases()
        assert s.pipeline.unsettled() == frozenset() and not caplog.records
        assert await s.totals() == (charge, 0)


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_a_pipeline_that_closes_tries_what_is_unsettled_once_more(
    tmp_path: Path, kind: str
) -> None:
    """Its memory of them ends here (a rolling restart, the end of a library process)."""
    ledger = SettleDown()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=kwargs) as s:
        rid, charge, _ = await over_the_hold(s)
        ledger.down = False
        await s.pipeline.aclose()
        assert s.pipeline.unsettled() == frozenset()
        assert await s.totals() == (charge, 0)
        row = await s.ledger.get_reservation(rid)
        assert row is not None and row.state is ReservationState.SETTLED


@async_test
async def test_t_led_09_a_pipeline_that_closes_does_not_wait_for_a_ledger_that_is_gone(
    tmp_path: Path,
) -> None:
    """One round: each close is tried once."""
    ledger = SettleDown()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_stack(tmp_path, wrap_ledger=ledger.wrap, pipeline_kwargs=kwargs) as s:
        await over_the_hold(s)
        before = sum(e.op == "settle" for e in s.observer.ledger)
        await s.pipeline.aclose()
        assert sum(e.op == "settle" for e in s.observer.ledger) - before == 1
