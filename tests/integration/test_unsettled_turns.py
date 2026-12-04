"""Every kind of unsettled close gets its turn, in every round and across rounds (M-36, T-LED-08),
and the last round, when the pipeline closes, ends although the ledger does not answer (T-LED-09).
"""

import asyncio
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
from tests.fakes import Script
from tests.integration.harness import Stack, async_test
from tests.integration.test_close_retry import Partial, no_sleep
from tests.integration.two_ledgers import BOTH, open_on

BEAT_S = 20
KWARGS: dict[str, object] = {"sleep": no_sleep}
KINDS = ["settle", "release", "refused"]


class Locked(Partial):
    """No close is taken while `down`; afterwards those in `stuck` still are not, and each of their
    tries costs `cost_ms` (a locked budget row: its lock timeout)."""

    def __init__(self) -> None:
        self.down, self.lose_holds = True, False
        self.stuck: set[str] = set()
        self.cost_ms = 2_000
        self.tried: list[str] = []
        self.s: Stack | None = None

    async def hold(self, request: HoldRequest) -> Held | Refused:
        held = await self.inner.hold(request)
        if self.lose_holds:
            raise LedgerUnavailable("commit reply lost")  # committed: pending until it is closed
        return held

    def _check(self, request_id: str) -> None:
        if self.down:
            raise LedgerUnavailable("gone")
        self.tried.append(request_id)
        if request_id in self.stuck:
            assert self.s is not None
            self.s.clock.advance(ms=self.cost_ms)
            raise LedgerUnavailable("canceling statement due to lock timeout")

    async def settle(
        self, request_id: str, charge_nano: int, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        self._check(request_id)
        return await self.inner.settle(request_id, charge_nano, attempts, now)

    async def release(
        self, request_id: str, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        self._check(request_id)
        return await self.inner.release(request_id, attempts, now)


async def unsettled(s: Stack, ledger: Locked, kind: str, count: int = 1) -> list[str]:
    """Calls of this kind whose closes the ledger does not take; their request ids, in order."""
    made: list[str] = []
    ledger.s, ledger.lose_holds = s, kind == "refused"
    for _ in range(count):
        before = s.pipeline.unsettled()
        if kind == "release":
            s.fake.enqueue(*[Script(status=429)] * 2)  # both deployments
        await s.chat()
        made += s.pipeline.unsettled() - before
        s.clock.advance(seconds=1)  # past the short cooldown of a 429
    ledger.lose_holds = False
    assert len(made) == count
    return made


async def state(s: Stack, rid: str) -> ReservationState:
    row = await s.ledger.get_reservation(rid)
    assert row is not None
    return row.state


async def beats_until_closed(s: Stack, rid: str) -> ReservationState:
    for _ in range(8):
        await s.pipeline.renew_leases()
        await s.ledger.sweep_expired(s.clock.now())
        if (now := await state(s, rid)) is not ReservationState.PENDING:
            return now
        s.clock.advance(seconds=BEAT_S)
    return await state(s, rid)


@pytest.mark.parametrize("kind", BOTH)
@pytest.mark.parametrize("count", [1, 4, 5, 8])
@pytest.mark.parametrize(("stuck", "waiting"), [(a, b) for a in KINDS for b in KINDS if a != b])
@async_test
async def test_t_led_08_m36_no_kind_of_close_waits_behind_stuck_closes_of_another(
    tmp_path: Path, kind: str, count: int, stuck: str, waiting: str
) -> None:
    """Five tries of 2 s fill a round. The hold of the waiting close is pending: were it not
    reached before its lease ends, the sweeper would charge it in full."""
    ledger = Locked()
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=KWARGS) as s:
        (rid,) = await unsettled(s, ledger, waiting)  # first: 429s cool the deployments down
        ledger.stuck = set(await unsettled(s, ledger, stuck, count))
        ledger.down = False
        want = ReservationState.SETTLED if waiting == "settle" else ReservationState.RELEASED
        assert await beats_until_closed(s, rid) is want
        assert rid not in s.pipeline.unsettled()


async def rounds(s: Stack, ledger: Locked, count: int) -> list[list[str]]:
    """The tries of each of `count` beats."""
    out: list[list[str]] = []
    for _ in range(count):
        ledger.tried.clear()
        await s.pipeline.renew_leases()
        out.append(list(ledger.tried))
        s.clock.advance(seconds=BEAT_S)
    return out


@async_test
async def test_t_led_08_m36_a_round_takes_three_settles_then_one_release_then_one_refused_call(
    tmp_path: Path,
) -> None:
    ledger = Locked()
    async with open_on("sqlite", tmp_path, ledger.wrap, pipeline_kwargs=KWARGS) as s:
        refused = await unsettled(s, ledger, "refused", 3)
        free = await unsettled(s, ledger, "release", 1)
        paid = await unsettled(s, ledger, "settle", 4)
        ledger.down = False
        ((*tried,),) = await rounds(s, ledger, 1)
        assert tried == [*paid[:3], free[0], refused[0], paid[3], refused[1], refused[2]]


@async_test
async def test_t_led_08_m36_a_round_that_fits_one_try_goes_on_where_the_last_one_stopped(
    tmp_path: Path,
) -> None:
    """Every try takes the whole round. Started afresh, each round would try a settle again."""
    ledger = Locked()
    ledger.cost_ms = 10_000
    async with open_on("sqlite", tmp_path, ledger.wrap, pipeline_kwargs=KWARGS) as s:
        made = {k: await unsettled(s, ledger, k, 3) for k in KINDS}
        ledger.stuck = {rid for ids in made.values() for rid in ids}
        ledger.down = False
        tried = [rid for (rid,) in await rounds(s, ledger, 15)]
        paid, free, refused = (made[k] for k in KINDS)
        turns = [[*paid, free[n], refused[n]] for n in range(3)]
        assert tried == [rid for turn in turns for rid in turn]


@async_test
async def test_t_led_08_m36_a_kind_with_nothing_waiting_gives_no_one_a_second_turn(
    tmp_path: Path,
) -> None:
    """No release waits: its turn passes, and the refused call does not get it."""
    ledger = Locked()
    ledger.cost_ms = 10_000
    async with open_on("sqlite", tmp_path, ledger.wrap, pipeline_kwargs=KWARGS) as s:
        paid = await unsettled(s, ledger, "settle", 3)
        (refused,) = await unsettled(s, ledger, "refused")
        ledger.stuck = {*paid, refused}
        ledger.down = False
        tried = [rid for (rid,) in await rounds(s, ledger, 12)]
        assert tried == [*paid, refused] * 3


@pytest.mark.parametrize("what", KINDS)
@async_test
async def test_t_led_08_m36_a_round_starts_with_the_closes_the_last_one_did_not_reach(
    tmp_path: Path, what: str
) -> None:
    ledger = Locked()
    async with open_on("sqlite", tmp_path, ledger.wrap, pipeline_kwargs=KWARGS) as s:
        made = await unsettled(s, ledger, what, 8)
        ledger.stuck = set(made)
        ledger.down = False
        first, second = await rounds(s, ledger, 2)
        assert first == made[:5]
        assert second == made[5:] + made[:2]


@async_test
async def test_t_led_08_m36_a_round_tries_each_close_once(tmp_path: Path) -> None:
    ledger = Locked()
    ledger.cost_ms = 1
    async with open_on("sqlite", tmp_path, ledger.wrap, pipeline_kwargs=KWARGS) as s:
        for kind in KINDS:
            ledger.stuck |= set(await unsettled(s, ledger, kind, 2))
        ledger.down = False
        for tried in await rounds(s, ledger, 3):
            assert sorted(tried) == sorted(ledger.stuck)


# --- the last round ----------------------------------------------------------------------------


class Silent(Locked):
    """After an outage the ledger is alive but answers no close (a paused server)."""

    def __init__(self) -> None:
        super().__init__()
        self.over = asyncio.Event()  # lets a try that does wait end after it failed the test
        self.waiting = asyncio.Event()  # a try reached the ledger and waits for its answer

    async def _wait(self) -> None:
        if self.down:
            raise LedgerUnavailable("gone")
        self.waiting.set()
        await self.over.wait()
        raise LedgerUnavailable("gone")

    async def settle(self, *args: object) -> Settlement:
        await self._wait()
        raise AssertionError("unreachable")

    async def release(self, *args: object) -> Settlement:
        await self._wait()
        raise AssertionError("unreachable")


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_a_pipeline_that_closes_does_not_wait_for_ever_for_a_silent_ledger(
    tmp_path: Path, kind: str
) -> None:
    """The hold's deadline also bounds each hold: at 30 s, a slow machine's holds stay inside it
    (a hold past it is refused, and its close is given back later, not kept by `unsettled`). The
    loop's clock is moved past the deadline instead of waiting for it."""
    ledger, deadline = Silent(), 30.0
    kwargs = KWARGS | {"hold_seconds": deadline}
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=kwargs) as s:
        await unsettled(s, ledger, "settle", 2)
        ledger.down = False
        closing: asyncio.Future[None] | None = None
        with LoopClock() as clock:
            try:
                closing = asyncio.ensure_future(s.pipeline.aclose())
                await asyncio.wait_for(ledger.waiting.wait(), 5)
                clock.ahead += 2 * (deadline + 2)  # the drain's deadline and the last round's
                done, _ = await asyncio.wait({closing}, timeout=5)  # a hang fails, never blocks
            finally:
                ledger.over.set()
                if closing is not None:
                    await closing
        assert done, "aclose waited for a ledger that does not answer"
        assert len(s.pipeline.unsettled()) == 2  # nothing is forgotten: their holds are swept


class LoopClock:
    """The running loop's clock, moved forward by hand: its timers fire as if `ahead` seconds had
    passed, at once. Nothing then depends on how fast a loaded machine runs."""

    def __init__(self) -> None:
        self.loop, self.ahead = asyncio.get_running_loop(), 0.0
        self.real = self.loop.time

    def __enter__(self) -> "LoopClock":
        self.loop.time = lambda: self.real() + self.ahead  # type: ignore[method-assign]
        return self

    def __exit__(self, *_: object) -> None:
        del self.loop.time


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_the_last_round_ends_at_the_hold_deadline_not_later(
    tmp_path: Path, kind: str
) -> None:
    """The deadline is 30 s. The round still waits after 1 s; once the clock is 2 s past the
    deadline, it has ended. A bound more than a few seconds later would still be waiting."""
    ledger, deadline = Silent(), 30.0
    kwargs = KWARGS | {"hold_seconds": deadline}
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=kwargs) as s:
        await unsettled(s, ledger, "settle", 1)
        ledger.down = False
        with LoopClock() as clock:
            closing = asyncio.ensure_future(s.pipeline.aclose())
            await asyncio.wait_for(ledger.waiting.wait(), 5)
            early, _ = await asyncio.wait({closing}, timeout=1)
            clock.ahead += deadline + 2
            late, _ = await asyncio.wait({closing}, timeout=5)  # only turns a hang into a failure
            ledger.over.set()
            await closing
        assert not early, "the last round ended before its deadline"
        assert late, "the last round outlived its deadline"
        assert len(s.pipeline.unsettled()) == 1  # nothing is forgotten: its hold is swept


class Draining(Locked):
    """Closes wait for `go`, fail as many times as one close is tried, and then work."""

    def __init__(self) -> None:
        super().__init__()
        self.down = False
        self.waiting, self.go, self.failures = asyncio.Event(), asyncio.Event(), 3

    async def settle(
        self, request_id: str, charge_nano: int, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        self.waiting.set()
        await self.go.wait()
        if self.failures:
            self.failures -= 1
            raise LedgerUnavailable("gone")
        return await self.inner.settle(request_id, charge_nano, attempts, now)


@pytest.mark.parametrize("kind", BOTH)
@async_test
async def test_t_led_09_a_close_that_fails_during_the_drain_is_tried_once_more(
    tmp_path: Path, kind: str
) -> None:
    """The last round follows the drain: before it, there was nothing to retry yet."""
    ledger = Draining()
    async with open_on(kind, tmp_path, ledger.wrap, pipeline_kwargs=KWARGS) as s:
        call = asyncio.ensure_future(s.chat())
        await asyncio.wait_for(ledger.waiting.wait(), 5)
        closing = asyncio.ensure_future(s.pipeline.aclose())
        for _ in range(20):  # aclose runs up to where it waits for the close
            await asyncio.sleep(0)
        assert not closing.done() and not s.pipeline.unsettled()
        ledger.go.set()
        await asyncio.wait_for(closing, 5)
        assert ledger.failures == 0 and s.pipeline.unsettled() == frozenset()
        assert (await s.totals())[1] == 0
        assert (await call).status_code == 200
        rid = (await call).headers["x-spendgate-request-id"]
        assert await state(s, rid) is ReservationState.SETTLED
