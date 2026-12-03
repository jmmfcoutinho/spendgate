"""A stream whose provider is slow to send the response head (issue 125, M-05, M-13).

The heartbeat keeps the hold alive while the head is awaited, so a head that comes after a lease
(or several) is delivered and settled from usage. What must not follow from that: a stream running
on a lease the ledger no longer has. So each way of losing the lease during the wait is here too,
and each must end the call, at the beat that learns of it or at the stream's first step, with one
money transition. The same goes for what else the heartbeat checks (M-31).

The clock is the injected `FakeClock`; a heartbeat is `renew_leases()` then `watch_streams()`.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from spendgate.core.failures import StopReason
from spendgate.core.money import Money
from spendgate.core.outcomes import Outcome, ReservationState
from spendgate.core.policy import KillSwitch, KillTarget
from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.port import Held, HoldRequest, MoneyLedger, Refused, SweepResult
from spendgate.local.runtime import Call, Runtime
from tests.conftest import FakeClock
from tests.fakes.ledger import MoneyLedgerProxy
from tests.integration.harness import CHAT, NOW_MS, Stack, async_test, open_stack, wait_until
from tests.integration.stream_rig import DONE, AsgiCall, GatedUpstream, chat_chunk, chat_usage
from tests.integration.test_calls_error_code import codes
from tests.integration.test_gateway_stream_stops import engage, target_of
from tests.integration.test_gateway_streaming import BODY, SEEN, priced, settled_once
from tests.integration.test_local_support import settings_in

LEASE_S, BEAT_S = 60, 20  # the defaults


class SlowHead(GatedUpstream):
    """Receives the request, then sends nothing until the test opens `head`."""

    def __init__(self) -> None:
        super().__init__()
        self.head = asyncio.Event()
        self.status = 200
        self.first: bytes | None = None  # a frame that comes with the head
        self.received = self.dropped = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.received += 1
        try:
            await self.head.wait()
        except asyncio.CancelledError:
            self.dropped += 1  # httpx closes the connection
            raise
        response = await super().handle_async_request(request)
        response.status_code = self.status
        if self.status >= 400:  # an error body ends by itself
            self.streams[-1].end()
        elif self.first is not None:
            self.streams[-1].put(self.first)
        return response


class Ledger(MoneyLedgerProxy):
    """The real ledger: renewals can fail before or after reaching it, and a hold can be slow."""

    def __init__(self, inner: MoneyLedger) -> None:
        super().__init__(inner)
        self.fail = False
        self.lose_reply = False
        self.switches_down = False
        self.during: Callable[[], Awaitable[None]] | None = None
        self.named: list[frozenset[str]] = []
        self.hold_takes: tuple[FakeClock, int] | None = None

    async def hold(self, request: HoldRequest) -> Held | Refused:
        held = await self.inner.hold(request)
        if self.hold_takes is not None:
            clock, seconds = self.hold_takes
            clock.advance(seconds=seconds)
        return held

    async def renew_all(
        self, instance: str, ids: Collection[str], now: int, lease_ms: int
    ) -> tuple[str, ...]:
        self.named.append(frozenset(ids))
        if self.fail:
            raise ConnectionError("ledger unreachable")
        done = await self.inner.renew_all(instance, ids, now, lease_ms)
        if self.during is not None:  # the statement ran; its answer is still on the way
            await self.during()
        if self.lose_reply:
            raise ConnectionError("commit reply lost")
        return done

    async def active_kill_switches(self, scope_ids: Collection[str] = ()) -> tuple[KillSwitch, ...]:
        if self.switches_down:
            raise ConnectionError("ledger unreachable")
        return await self.inner.active_kill_switches(scope_ids)


class Wait:
    """One streaming call whose provider has the request and has not answered."""

    def __init__(self, s: Stack, up: SlowHead, ledger: Ledger, path: Path) -> None:
        self.s, self.up, self.ledger, self.path = s, up, ledger, path
        self.task: asyncio.Task[AsgiCall] | None = None

    async def send(self, headers: dict[str, str] | None = None) -> None:
        call = AsgiCall(self.s.app, CHAT, BODY, self.s.secret, headers)
        self.task = asyncio.ensure_future(call.start())
        await wait_until(lambda: self.up.received == 1)

    @property
    def rid(self) -> str:
        return self.s.observer.held[0].request_id

    @property
    def hold(self) -> int:
        return self.s.observer.held[0].hold.nano

    async def beat(self, seconds: int = BEAT_S) -> None:
        self.s.clock.advance(seconds=seconds)
        await self.s.pipeline.renew_leases()
        await self.s.pipeline.watch_streams()

    async def sweep(self, *, ahead_s: int = 0) -> SweepResult:
        """Any instance's sweeper, its clock `ahead_s` ahead of ours."""
        return await self.s.ledger.sweep_expired(self.s.clock.now() + ahead_s * 1000)

    async def answer(self) -> AsgiCall:
        """The head arrives; the client sees the response start."""
        assert self.task is not None
        self.up.head.set()
        return await asyncio.wait_for(self.task, 5)

    async def stopped_at_once(self, reason: StopReason) -> None:
        """The head arrives with tokens right behind it: none reach the client, upstream is closed,
        and the row says why."""
        self.up.first = chat_chunk("UNPAID")
        call = await self.answer()
        text = (await call.read_all()).decode()
        await call.finish()
        assert "UNPAID" not in text and '"error"' in text
        assert self.up.streams[0].closed
        await self.s.pipeline.aclose()
        assert codes(self.path, self.rid) == [(Outcome.STREAM_BROKEN, reason)]
        assert self.rid not in self.s.pipeline.owned()

    async def stopped_waiting(self, reason: StopReason, status: int, code: str) -> None:
        """No head has come: the call ends at the beat all the same, with a plain error, the
        provider's connection is dropped, and the row says why."""
        assert self.task is not None and not self.up.head.is_set()
        call = await asyncio.wait_for(self.task, 5)
        body = json.loads(await call.read_all())
        await call.finish()
        assert (call.status, body["error"]["code"]) == (status, code)
        assert call.headers["content-type"] == "application/json"
        assert call.headers["x-should-retry"] == "false"
        await wait_until(lambda: self.up.dropped == 1)
        await self.s.pipeline.aclose()
        assert codes(self.path, self.rid) == [(Outcome.STREAM_BROKEN, reason)]
        assert self.rid not in self.s.pipeline.owned()
        forgotten(self)

    async def charged_once(self, state: ReservationState, nano: int) -> None:
        res = await self.s.ledger.get_reservation(self.rid)
        assert res is not None and (res.state, res.charged_nano) == (state, nano)
        assert await self.s.totals() == (nano, 0)
        assert (await self.sweep(ahead_s=10 * LEASE_S)).expired == ()  # nothing left to charge
        assert await self.s.totals() == (nano, 0)


@asynccontextmanager
async def slow(tmp_path: Path, **kw: object) -> AsyncIterator[Wait]:
    up, made = SlowHead(), []  # type: tuple[SlowHead, list[Ledger]]
    client = httpx.AsyncClient(transport=up)

    def wrap(ledger: MoneyLedger) -> MoneyLedger:
        made.append(Ledger(ledger))
        return made[0]

    try:
        async with open_stack(
            tmp_path,
            pipeline_kwargs={"sender": client},
            wrap_ledger=wrap,
            **kw,  # type: ignore[arg-type]
        ) as s:
            yield Wait(s, up, made[0], tmp_path)
    finally:
        await client.aclose()


# --- the slow head itself ---------------------------------------------------------------------


@pytest.mark.parametrize("head_s", [5, 45, 55, 70, 250])
@async_test
async def test_a_stream_whose_head_is_slow_is_delivered_and_settled_from_usage(
    tmp_path: Path, head_s: int
) -> None:
    async with slow(tmp_path) as w:
        await w.send()
        for _ in range(head_s // BEAT_S):
            await w.beat()
            assert (await w.sweep()).expired == ()
        w.s.clock.advance(seconds=head_s % BEAT_S)
        call = await w.answer()
        w.up.streams[0].put(chat_chunk("Hi"))
        assert await call.chunk() == chat_chunk("Hi")
        w.up.streams[0].put(chat_usage(SEEN) + DONE)
        w.up.streams[0].end()
        text = (await call.read_all()).decode()
        await call.finish()
        assert '"error"' not in text
        await settled_once(w.s, Outcome.OK, priced(w.s))
        await w.charged_once(ReservationState.SETTLED, priced(w.s))


@async_test
async def test_a_stream_opened_after_a_slow_head_is_still_kept_and_still_stopped(
    tmp_path: Path,
) -> None:
    """Opening changes nothing about the lease: the next beats keep it, and a lost beat cuts it."""
    async with slow(tmp_path) as w:
        await w.send()
        await w.beat()
        await w.beat()
        call = await w.answer()
        for _ in range(4):
            await w.beat()
            w.up.streams[0].put(chat_chunk("."))
            assert await call.chunk() == chat_chunk(".")
        w.s.clock.advance(seconds=LEASE_S - BEAT_S + 1)  # no beat: less than one beat left
        w.up.streams[0].put(chat_chunk("late"))
        assert '"error"' in (await call.read_all()).decode()
        await call.finish()
        await settled_once(w.s, Outcome.STREAM_BROKEN, w.hold)


# --- the lease was not kept while waiting -----------------------------------------------------


@pytest.mark.parametrize("head_s", [41, 59, 61, 300])
@async_test
async def test_a_slow_head_nobody_renewed_never_starts_the_stream(
    tmp_path: Path, head_s: int
) -> None:
    """The heartbeat is stuck: within one beat of the hold's lease end, or past it, nothing runs."""
    async with slow(tmp_path) as w:
        await w.send()
        w.s.clock.advance(seconds=head_s)
        await w.stopped_at_once(StopReason.LEASE_EXPIRING)
        await w.charged_once(ReservationState.SETTLED, w.hold)


@async_test
async def test_the_lease_runs_from_what_the_ledger_wrote_not_from_the_holds_commit(
    tmp_path: Path,
) -> None:
    """The ledger's lease starts at admission. A hold that took 9 s to commit has 51 s of lease
    left, not 60: 35 s later (44 s in) 16 s are left, less than one beat: it must not start."""
    async with slow(tmp_path) as w:
        w.ledger.hold_takes = (w.s.clock, 9)
        await w.send()
        w.s.clock.advance(seconds=35)
        res = await w.s.ledger.get_reservation(w.rid)
        assert res is not None and res.lease_expires_at - w.s.clock.now() == 16_000
        await w.stopped_at_once(StopReason.LEASE_EXPIRING)


@async_test
async def test_m05_a_hold_swept_while_waiting_never_starts_the_stream(tmp_path: Path) -> None:
    """No beat for a whole lease, the sweeper charges the hold, then the head arrives: no tokens,
    and the late settle moves no money a second time."""
    async with slow(tmp_path) as w:
        await w.send()
        w.s.clock.advance(seconds=LEASE_S + 1)
        assert (await w.sweep()).expired == (w.rid,)
        await w.stopped_at_once(StopReason.LEASE_EXPIRING)
        await w.charged_once(ReservationState.EXPIRED, w.hold)


@async_test
async def test_m05_a_beat_that_finds_the_hold_swept_ends_the_wait(tmp_path: Path) -> None:
    """The beats come back after the sweep: the sweeper has charged the hold, so nobody waits for
    the provider any longer, and the late settle moves no money a second time."""
    async with slow(tmp_path) as w:
        await w.send()
        w.s.clock.advance(seconds=LEASE_S + 1)
        assert (await w.sweep()).expired == (w.rid,)
        await w.beat()
        await w.stopped_waiting(StopReason.LEASE_LOST, 502, "upstream_unavailable")
        await w.charged_once(ReservationState.EXPIRED, w.hold)


@async_test
async def test_m05_a_hold_a_peer_swept_early_stops_the_stream_inside_our_own_lease(
    tmp_path: Path,
) -> None:
    """A peer whose clock is ahead sweeps a lease we still count on: the next beat is not given the
    hold back, and although 60 s of our lease are left the stream does not start."""
    async with slow(tmp_path) as w:
        await w.send()
        await w.beat()
        assert (await w.sweep(ahead_s=LEASE_S + 1)).expired == (w.rid,)
        await w.beat(1)
        await w.stopped_waiting(StopReason.LEASE_LOST, 502, "upstream_unavailable")
        await w.charged_once(ReservationState.EXPIRED, w.hold)


@async_test
async def test_a_renewal_that_failed_while_waiting_is_not_trusted_by_the_next_ones(
    tmp_path: Path,
) -> None:
    """20 s: renewed (lease to 80 s). 40 s: failed. 60 s: answered, but the 40 s one may still land
    after it. So the lease known for sure ends at 80 s, and at 62 s it is within one beat."""
    async with slow(tmp_path) as w:
        await w.send()
        await w.beat()
        w.ledger.fail = True
        await w.beat()
        w.ledger.fail = False
        await w.beat()
        w.s.clock.advance(seconds=2)
        await w.stopped_at_once(StopReason.LEASE_EXPIRING)
        await w.charged_once(ReservationState.SETTLED, w.hold)


@async_test
async def test_a_head_inside_the_lease_last_confirmed_survives_a_failed_renewal(
    tmp_path: Path,
) -> None:
    """A blink while waiting is not fatal by itself: 25 s in, 35 s of the hold's lease are left.
    Once open, the stream is renewed again like any other."""
    async with slow(tmp_path) as w:
        await w.send()
        w.ledger.fail = True
        await w.beat()
        w.ledger.fail = False
        w.s.clock.advance(seconds=5)
        call = await w.answer()
        w.up.streams[0].put(chat_chunk("a"))
        assert await call.chunk() == chat_chunk("a")
        for _ in range(4):
            await w.beat(15)
            w.up.streams[0].put(chat_chunk("b"))
            assert await call.chunk() == chat_chunk("b")
        w.up.streams[0].put(chat_usage(SEEN) + DONE)
        w.up.streams[0].end()
        await call.read_all()
        await call.finish()
        await settled_once(w.s, Outcome.OK, priced(w.s))


@async_test
async def test_a_renewal_whose_reply_was_lost_does_not_extend_the_lease(tmp_path: Path) -> None:
    async with slow(tmp_path) as w:
        await w.send()
        w.ledger.lose_reply = True
        await w.beat()
        await w.beat()
        w.s.clock.advance(seconds=1)  # 41 s: the ledger's lease runs to 100 s, ours to 60 s
        await w.stopped_at_once(StopReason.LEASE_EXPIRING)
        await w.charged_once(ReservationState.SETTLED, w.hold)


@async_test
async def test_a_hold_committed_while_a_renewal_runs_is_not_taken_for_a_lost_one(
    tmp_path: Path,
) -> None:
    async with slow(tmp_path) as w:
        w.ledger.during = w.send  # the renewal's answer cannot know this hold
        w.s.pipeline._owned.add("sg_req_other")  # any other call in flight, so there is a renewal
        await w.s.pipeline.renew_leases()
        w.ledger.during = None
        assert w.rid not in w.ledger.named[0]
        call = await w.answer()
        w.up.streams[0].put(chat_chunk("Hi"))
        assert await call.chunk() == chat_chunk("Hi")
        w.s.pipeline._owned.discard("sg_req_other")
        await call.disconnect()


# --- what else the heartbeat checks -----------------------------------------------------------


@pytest.mark.parametrize("kind", list(KillTarget))
@async_test
async def test_t_kil_09_m31_a_kill_switch_engaged_before_the_head_ends_the_wait(
    tmp_path: Path, kind: KillTarget
) -> None:
    """Within one beat, like an open stream. It was sent, so it costs the full hold (M-13)."""
    async with slow(tmp_path) as w:
        await w.send()
        await engage(w.s, kind, await target_of(w.s, kind))
        await w.beat()
        await w.stopped_waiting(StopReason.KILL_SWITCH, 503, "kill_switch")
        await w.charged_once(ReservationState.SETTLED, w.hold)


@async_test
async def test_a_kill_switch_on_something_else_leaves_a_slow_head_alone(tmp_path: Path) -> None:
    async with slow(tmp_path) as w:
        await w.send()
        await engage(w.s, KillTarget.MODEL, "anthropic/other")
        await engage(w.s, KillTarget.PROVIDER, "anthropic")
        for _ in range(3):
            await w.beat()
        call = await w.answer()
        w.up.streams[0].put(chat_chunk("Hi") + chat_usage(SEEN) + DONE)
        w.up.streams[0].end()
        assert '"error"' not in (await call.read_all()).decode()
        await call.finish()
        await settled_once(w.s, Outcome.OK, priced(w.s))


@async_test
async def test_a_session_whose_time_passes_before_the_head_ends_the_wait(
    tmp_path: Path,
) -> None:
    async with slow(tmp_path, session_defaults=SessionDefaults(max_seconds=70)) as w:
        await w.send({"X-Spendgate-Session": "run-1"})
        for _ in range(4):
            await w.beat()
        await w.stopped_waiting(StopReason.SESSION_TIME, 402, "session_limit_reached")
        await w.charged_once(ReservationState.SETTLED, w.hold)


# --- calls that never open a stream leave nothing behind --------------------------------------


def forgotten(w: Wait) -> None:
    """No lease, no facts: nothing the heartbeat would name or watch for a call that is over."""
    leases = w.s.pipeline._leases
    assert leases.waiting() == frozenset() and not leases.watching()
    assert w.s.pipeline.owned() == frozenset()


@pytest.mark.parametrize("status", [400, 429, 500])
@async_test
async def test_a_slow_head_that_is_an_error_leaves_no_lease_behind(
    tmp_path: Path, status: int
) -> None:
    async with slow(tmp_path, attempts=1) as w:
        await w.send()
        await w.beat()
        w.up.status = status
        call = await w.answer()
        await call.read_all()
        await call.finish()
        assert call.status >= 400
        # Only the 429 is free: a 400 from a host not the provider's own costs the hold (M-28).
        assert await w.s.totals() == ((0 if status == 429 else w.hold), 0)
        forgotten(w)
        named = len(w.ledger.named)
        await w.beat()
        assert w.ledger.named[named:] in ([], [frozenset()])


@async_test
async def test_a_client_that_leaves_before_the_head_is_settled_and_forgotten(
    tmp_path: Path,
) -> None:
    async with slow(tmp_path) as w:
        raw = AsgiCall(w.s.app, CHAT, BODY, w.s.secret)
        task = asyncio.ensure_future(raw.start())
        await wait_until(lambda: w.up.received == 1)
        await w.beat()
        assert raw._task is not None
        raw._task.cancel()
        await asyncio.gather(raw._task, return_exceptions=True)
        await w.s.pipeline.drain()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        forgotten(w)
        await w.charged_once(ReservationState.SETTLED, w.hold)  # it was sent: the full hold (M-13)


# --- library mode -----------------------------------------------------------------------------


@async_test
async def test_library_mode_delivers_a_stream_whose_head_is_slow(tmp_path: Path) -> None:
    """The library's own loop renews and sweeps at each beat; a 90 s head is longer than a lease."""
    clock, up = FakeClock(NOW_MS), SlowHead()
    client = httpx.AsyncClient(transport=up)
    cap = Money.from_amount("10", "USD")
    runtime = Runtime(
        settings_in(tmp_path), tmp_path / "local.db", cap, client=client, now_ms=clock.now
    )
    pipeline = await runtime.start()
    assert runtime._beat is not None
    runtime._beat.cancel()  # replaced by a loop whose sleep the test drives
    at_sleep, release = asyncio.Event(), asyncio.Queue[None]()

    async def tick(_seconds: float) -> None:
        at_sleep.set()
        await release.get()

    maintenance = asyncio.ensure_future(runtime._maintain(pipeline, sleep=tick))
    try:
        raw = httpx.Request("POST", "http://x", json=BODY).read()
        call = Call("POST", CHAT, {"content-type": "application/json"}, raw, None)
        pending = asyncio.ensure_future(runtime.handle(call))
        await wait_until(lambda: up.received == 1)
        for _ in range(4):
            clock.advance(seconds=BEAT_S)
            at_sleep.clear()
            release.put_nowait(None)
            await asyncio.wait_for(at_sleep.wait(), 5)
        clock.advance(seconds=10)
        up.head.set()
        reply = await asyncio.wait_for(pending, 5)
        assert reply.stream is not None
        up.streams[0].put(chat_chunk("Hi") + chat_usage(SEEN) + DONE)
        up.streams[0].end()
        text = b"".join([chunk async for chunk in reply.stream]).decode()
        assert '"error"' not in text and "Hi" in text
        (row,) = await runtime._ledger.get_calls(reply.headers["X-Spendgate-Request-Id"])
        assert row.outcome is Outcome.OK and row.charged_nano == row.usage_cost_nano
    finally:
        maintenance.cancel()
        await asyncio.gather(maintenance, return_exceptions=True)
        await runtime.aclose()
        await client.aclose()
