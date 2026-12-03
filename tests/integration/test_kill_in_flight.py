"""A stop reaches the calls that are already in flight (M-31, M-32, TH-26, TH-27, ADR-0045).

T-KIL-10: an open stream, whatever was stopped. T-KIL-11: a beat that cannot read the switches.
T-KIL-12: buffered calls. T-KIL-13: what the admin API and the CLI accept. (T-KIL-09, a stream that
waits for its head, is in `test_gateway_stream_slow_head.py`.)
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from spendgate.core.failures import StopReason
from spendgate.core.outcomes import Outcome, ReservationState
from spendgate.core.policy import KillSwitch, KillTarget
from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.port import LedgerUnavailable, MoneyLedger
from tests.fakes import Script
from tests.fakes.ledger import MoneyLedgerProxy
from tests.integration.harness import CHAT, NOW_MS, Stack, async_test, open_stack, wait_until
from tests.integration.stream_rig import AsgiCall, chat_chunk, chat_usage
from tests.integration.test_admin_spend_room import BASE, PATH, chat_as
from tests.integration.test_admin_support import open_admin
from tests.integration.test_calls_error_code import codes
from tests.integration.test_gateway_stream_slow_head import Wait, slow
from tests.integration.test_gateway_stream_stops import SESSION, beat, engage
from tests.integration.test_gateway_streaming import (
    BODY,
    SEEN,
    gated,
    open_call,
    priced,
    settled_once,
)

ON = SessionDefaults(max_steps=50)
type Stop = Callable[[Stack], Awaitable[None]]


async def session_of(s: Stack) -> str:
    rid = s.observer.held[-1].request_id
    res = await s.ledger.get_reservation(rid)
    assert res is not None and res.session_id is not None
    return res.session_id


async def kill_session(s: Stack) -> None:
    await engage(s, KillTarget.SCOPE, await session_of(s))


async def disable_session(s: Stack) -> None:
    await s.ledger.disable_scope(await session_of(s), actor="t", now=NOW_MS)


async def disable_scope(s: Stack) -> None:
    await s.ledger.disable_scope(s.scope.id, actor="t", now=NOW_MS)


async def disable_org(s: Stack) -> None:
    assert s.scope.parent_id is not None
    await s.ledger.disable_scope(s.scope.parent_id, actor="t", now=NOW_MS)


STOPS = [kill_session, disable_session, disable_scope, disable_org]
stops = pytest.mark.parametrize("stop", STOPS, ids=[f.__name__ for f in STOPS])


# --- T-KIL-10: an open stream -----------------------------------------------------------------


@stops
@async_test
async def test_t_kil_10_m31_a_stopped_session_or_scope_stops_an_open_stream(
    tmp_path: Path, stop: Stop
) -> None:
    async with gated(tmp_path, session_defaults=ON) as (s, up):
        call = await AsgiCall(s.app, CHAT, BODY, s.secret, SESSION).start()
        up.streams[0].put(chat_chunk("a"))
        assert await call.chunk() == chat_chunk("a")
        await stop(s)
        await beat(s)
        text = (await call.read_all()).decode()
        assert "kill switch" in text and '"error"' in text
        await call.finish()
        assert up.streams[0].closed
        await settled_once(s, Outcome.STREAM_BROKEN, s.observer.held[0].hold.nano)


@async_test
async def test_t_kil_10_m31_a_switch_on_one_session_leaves_the_others_running(
    tmp_path: Path,
) -> None:
    async with gated(tmp_path, session_defaults=ON) as (s, up):
        first = await AsgiCall(s.app, CHAT, BODY, s.secret, SESSION).start()
        other = {"X-Spendgate-Session": "run-2"}
        second = await AsgiCall(s.app, CHAT, BODY, s.secret, other).start()
        await kill_session(s)  # the second one's
        await beat(s)
        assert "kill switch" in (await second.read_all()).decode()
        up.streams[0].put(chat_chunk("still"))
        assert await first.chunk() == chat_chunk("still")
        await second.finish()
        await first.disconnect()


# --- T-KIL-09 again: a stream that waits for its head -----------------------------------------


@stops
@async_test
async def test_t_kil_09_m31_a_stopped_session_or_scope_ends_the_wait_for_a_head(
    tmp_path: Path, stop: Stop
) -> None:
    async with slow(tmp_path, session_defaults=ON) as w:
        await w.send(SESSION)
        await stop(w.s)
        await w.beat()
        await w.stopped_waiting(StopReason.KILL_SWITCH, 503, "kill_switch")
        await w.charged_once(ReservationState.SETTLED, w.hold)


@async_test
async def test_t_kil_09_m31_a_stop_before_the_send_sends_nothing_and_costs_nothing(
    tmp_path: Path,
) -> None:
    """The switch is engaged while the stream's session clock is read, after its hold."""
    async with gated(tmp_path, session_defaults=ON) as (s, up):
        inner = s.pipeline._ledger

        class Late(MoneyLedgerProxy):
            async def get_scope(self, scope_id: str):  # type: ignore[no-untyped-def]  # noqa: ANN202
                row = await self.inner.get_scope(scope_id)
                if row is not None and row.kind.value == "session":
                    await engage(s, KillTarget.GLOBAL, "")
                    await beat(s)
                return row

        s.pipeline._ledger = Late(inner)
        call = await AsgiCall(s.app, CHAT, BODY, s.secret, SESSION).start()
        await call.read_all()
        await call.finish()
        assert call.status == 503 and up.requests == []
        assert call.headers["x-spendgate-cost"].startswith("0")
        await s.pipeline.aclose()
        assert await s.totals() == (0, 0)
        res = await s.ledger.get_reservation(s.observer.held[0].request_id)
        assert res is not None and res.state is ReservationState.RELEASED


@async_test
async def test_t_kil_10_m31_a_beat_does_not_judge_a_call_that_began_while_it_was_reading(
    tmp_path: Path,
) -> None:
    """The read found a switch that was then lifted, and the new call's hold saw that."""
    opened: list[AsgiCall] = []

    class Slow(MoneyLedgerProxy):
        async def active_kill_switches(
            self, scope_ids: Collection[str] = ()
        ) -> tuple[KillSwitch, ...]:
            found = await self.inner.active_kill_switches(scope_ids)
            for row in await s.ledger.list_kill_switches():
                await s.ledger.lift_kill_switch(row.id, actor="t", now=NOW_MS)
            opened.append(await open_call(s))
            return found

    async with gated(tmp_path, wrap_ledger=Slow) as (s, up):
        first = await open_call(s)
        await engage(s, KillTarget.GLOBAL, "")
        await beat(s)
        assert "kill switch" in (await first.read_all()).decode()
        await first.finish()
        up.streams[1].put(chat_chunk("a"))
        assert await opened[0].chunk() == chat_chunk("a")
        await opened[0].disconnect()


# --- T-KIL-11: a beat that cannot read the switches -------------------------------------------


class Unreadable(MoneyLedgerProxy):
    """Renewals work, the read of the switches does not while `down`; `during` runs in a read."""

    down = False
    during: Callable[[], None] = staticmethod(lambda: None)

    async def active_kill_switches(self, scope_ids: Collection[str] = ()) -> tuple[KillSwitch, ...]:
        if self.down:
            raise LedgerUnavailable("statement timeout")
        found = await self.inner.active_kill_switches(scope_ids)
        self.during()
        return found


class Beats:
    """The pipeline's own heartbeat loop, one beat at a time."""

    def __init__(self, s: Stack) -> None:
        self._s = s

    async def run(self, count: int) -> None:
        left = count

        async def sleep(seconds: float) -> None:
            nonlocal left
            left -= 1
            if left < 0:
                raise KeyboardInterrupt  # ends the loop
            self._s.clock.advance(ms=int(seconds * 1000))

        with pytest.raises(KeyboardInterrupt):
            await self._s.pipeline.heartbeat(sleep)


def unreadable(made: list[Unreadable]) -> Callable[[MoneyLedger], MoneyLedger]:
    def wrap(ledger: MoneyLedger) -> MoneyLedger:
        made.append(Unreadable(ledger))
        return made[0]

    return wrap


@async_test
async def test_t_kil_11_m32_a_beat_that_cannot_read_the_switches_is_logged_and_counted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    made: list[Unreadable] = []
    async with gated(tmp_path, wrap_ledger=unreadable(made)) as (s, _up):
        call = await open_call(s)
        made[0].down = True
        with caplog.at_level(logging.ERROR, "spendgate.pipeline"):
            await Beats(s).run(1)
        assert s.observer.heartbeat_failures == ["watch_streams"]
        failed = [r.getMessage() for r in caplog.records if r.getMessage().startswith("heartbeat")]
        assert failed == ["heartbeat step failed step=watch_streams reason=LedgerUnavailable"]
        await call.disconnect()
        await Beats(s).run(1)  # nothing in flight: nothing to read, no failure
        assert s.observer.heartbeat_failures == ["watch_streams"]


@async_test
async def test_t_kil_11_m32_a_stream_nobody_can_check_for_a_whole_lease_ends(
    tmp_path: Path,
) -> None:
    """The renewals go on, so nothing else would stop it. Three beats of 20 s, a 60 s lease."""
    made: list[Unreadable] = []
    async with gated(tmp_path, wrap_ledger=unreadable(made)) as (s, up):
        call = await open_call(s)
        await engage(s, KillTarget.GLOBAL, "")  # what the beats cannot see
        made[0].down = True
        for n in range(2):
            await Beats(s).run(1)
            up.streams[0].put(chat_chunk(str(n)))
            assert await call.chunk() == chat_chunk(str(n))
        await Beats(s).run(1)
        text = (await call.read_all()).decode()
        assert "could not be read" in text and '"error"' in text
        await call.finish()
        assert up.streams[0].closed
        await settled_once(s, Outcome.STREAM_BROKEN, s.observer.held[0].hold.nano)
        rid = s.observer.held[0].request_id
        assert codes(tmp_path, rid) == [(Outcome.STREAM_BROKEN, StopReason.SWITCHES_UNREADABLE)]
        leases = s.pipeline._leases
        assert leases._unread == leases._checked == {}  # nothing is kept for a call that is over


@async_test
async def test_t_kil_11_m32_a_good_read_counts_from_when_it_began(tmp_path: Path) -> None:
    """It took 30 s, and a switch engaged meanwhile may not be in it. Beats of 20 s, a 60 s lease:
    the read began at 20 s, so the failures at 70 s and 90 s end the call at 90 s, not at 110 s."""
    made: list[Unreadable] = []
    async with gated(tmp_path, wrap_ledger=unreadable(made)) as (s, up):
        call = await open_call(s)
        made[0].during = lambda: s.clock.advance(ms=30_000)
        await Beats(s).run(1)  # read from 20 s to 50 s
        made[0].down = True
        await Beats(s).run(1)  # 70 s
        up.streams[0].put(chat_chunk("a"))
        assert await call.chunk() == chat_chunk("a")
        await Beats(s).run(1)  # 90 s
        assert "could not be read" in (await call.read_all()).decode()
        await call.finish()


@async_test
async def test_t_kil_11_m32_one_read_that_works_starts_the_count_again(tmp_path: Path) -> None:
    made: list[Unreadable] = []
    async with gated(tmp_path, wrap_ledger=unreadable(made)) as (s, up):
        call = await open_call(s)
        for _ in range(3):
            made[0].down = True
            await Beats(s).run(2)
            made[0].down = False
            await Beats(s).run(1)
        up.streams[0].put(chat_chunk("a") + chat_usage(SEEN))
        up.streams[0].end()
        assert '"error"' not in (await call.read_all()).decode()
        await call.finish()
        await settled_once(s, Outcome.OK, priced(s))


@async_test
async def test_t_kil_11_m32_the_count_is_each_streams_own(tmp_path: Path) -> None:
    """One that opens during the outage was checked by its own hold a moment ago."""
    made: list[Unreadable] = []
    async with gated(tmp_path, wrap_ledger=unreadable(made)) as (s, up):
        old = await open_call(s)
        made[0].down = True
        await Beats(s).run(2)
        new = await open_call(s)
        await Beats(s).run(1)
        assert '"error"' in (await old.read_all()).decode()
        up.streams[1].put(chat_chunk("a"))
        assert await new.chunk() == chat_chunk("a")
        await old.finish()
        await new.disconnect()


@async_test
async def test_t_kil_11_m32_a_read_that_works_after_one_that_failed_stops_the_stream(
    tmp_path: Path,
) -> None:
    made: list[Unreadable] = []
    async with gated(tmp_path, wrap_ledger=unreadable(made)) as (s, _up):
        call = await open_call(s)
        await engage(s, KillTarget.GLOBAL, "")
        made[0].down = True
        await Beats(s).run(1)
        made[0].down = False
        await Beats(s).run(1)
        assert "kill switch" in (await call.read_all()).decode()
        await call.finish()


@async_test
async def test_a_sessions_clock_is_kept_while_the_switches_cannot_be_read(tmp_path: Path) -> None:
    made: list[Unreadable] = []
    defaults = SessionDefaults(max_seconds=10)
    async with gated(tmp_path, wrap_ledger=unreadable(made), session_defaults=defaults) as (s, _):
        call = await AsgiCall(s.app, CHAT, BODY, s.secret, SESSION).start()
        made[0].down = True
        await Beats(s).run(1)  # 20 s
        assert "time limit" in (await call.read_all()).decode()
        await call.finish()


async def _unread_beats(w: Wait, count: int) -> None:
    w.ledger.switches_down = True
    for _ in range(count):
        await Beats(w.s).run(1)


@async_test
async def test_t_kil_11_m32_a_stream_that_waits_for_its_head_ends_too(tmp_path: Path) -> None:
    async with slow(tmp_path) as w:
        await w.send()
        await _unread_beats(w, 2)
        assert w.task is not None and not w.task.done()
        await _unread_beats(w, 1)
        await w.stopped_waiting(StopReason.SWITCHES_UNREADABLE, 502, "upstream_unavailable")
        await w.charged_once(ReservationState.SETTLED, w.hold)


# --- T-KIL-12: buffered calls -----------------------------------------------------------------


class Pauses:
    """`asyncio.sleep` of the failover loop: holds a call that waits for a cooling deployment."""

    def __init__(self) -> None:
        self.waiting = 0

    async def __call__(self, _seconds: float) -> None:
        self.waiting += 1
        await asyncio.Event().wait()


@async_test
async def test_t_kil_12_m31_a_buffered_call_that_was_not_sent_is_stopped_for_free(
    tmp_path: Path,
) -> None:
    pauses = Pauses()
    async with open_stack(tmp_path, pipeline_kwargs={"sleep": pauses}) as s:
        s.fake.enqueue(Script(status=429), Script(status=429))
        assert (await s.chat()).status_code == 429  # both deployments cool
        sent = len(s.fake.requests)
        task = asyncio.ensure_future(s.chat())
        await wait_until(lambda: pauses.waiting == 1)
        await engage(s, KillTarget.GLOBAL, "")
        await beat(s)
        r = await asyncio.wait_for(task, 5)
        assert r.status_code == 503 and r.json()["error"]["code"] == "kill_switch"
        assert r.headers["x-spendgate-cost"].startswith("0")
        assert len(s.fake.requests) == sent and await s.totals() == (0, 0)
        res = await s.ledger.get_reservation(s.observer.held[1].request_id)
        assert res is not None and res.state is ReservationState.RELEASED
        assert s.pipeline.owned() == frozenset()
        assert s.pipeline._leases.watching() == frozenset()


class Held(httpx.AsyncBaseTransport):
    """A provider that has the request and answers when the test says so."""

    def __init__(self, first: int = 200) -> None:
        self.go, self.first = asyncio.Event(), first
        self.hosts: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        self.hosts.append(request.url.host)
        await self.go.wait()
        if len(self.hosts) == 1 and self.first != 200:
            return httpx.Response(self.first, json={"error": {"message": "busy"}})
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        message = {"role": "assistant", "content": "hi"}
        choice = {"index": 0, "message": message, "finish_reason": "stop"}
        body = {"id": "c", "object": "chat.completion", "model": "m", "choices": [choice]}
        return httpx.Response(200, json=body | {"usage": usage, "service_tier": "default"})


async def killed_while_sent(s: Stack, up: Held) -> httpx.Response:
    task = asyncio.ensure_future(s.chat())
    await wait_until(lambda: len(up.hosts) == 1)
    await engage(s, KillTarget.GLOBAL, "")
    await beat(s)
    assert not task.done()
    up.go.set()
    return await asyncio.wait_for(task, 5)


@async_test
async def test_t_kil_12_m31_a_buffered_call_that_was_sent_finishes_and_costs_its_usage(
    tmp_path: Path,
) -> None:
    up = Held()
    async with open_stack(
        tmp_path, pipeline_kwargs={"sender": httpx.AsyncClient(transport=up)}
    ) as s:
        r = await killed_while_sent(s, up)
        assert r.status_code == 200
        assert await s.totals() == (priced(s), 0)


@async_test
async def test_t_kil_12_m31_a_buffered_call_makes_no_further_attempt_once_stopped(
    tmp_path: Path,
) -> None:
    up = Held(first=429)
    async with open_stack(
        tmp_path, pipeline_kwargs={"sender": httpx.AsyncClient(transport=up)}
    ) as s:
        r = await killed_while_sent(s, up)
        assert r.status_code == 503 and r.json()["error"]["code"] == "kill_switch"
        assert up.hosts == ["a.upstream.test"]  # b is never asked
        assert await s.totals() == (0, 0)  # a 429 is free


@async_test
async def test_t_kil_12_m13_a_call_swept_before_it_was_sent_never_says_it_cost_nothing(
    tmp_path: Path,
) -> None:
    """The sweeper had charged its hold in full, which is final: the header says what it kept."""
    pauses = Pauses()
    async with open_stack(tmp_path, pipeline_kwargs={"sleep": pauses}) as s:
        s.fake.enqueue(Script(status=429), Script(status=429))
        await s.chat()
        task = asyncio.ensure_future(s.chat())
        await wait_until(lambda: pauses.waiting == 1)
        assert len((await s.ledger.sweep_expired(s.clock.now() + 10**6)).expired) == 1
        await s.pipeline.renew_leases()
        r = await asyncio.wait_for(task, 5)
        assert r.status_code == 503 and r.json()["error"]["code"] == "ledger_unavailable"
        hold = s.observer.held[1].hold
        assert r.headers["x-spendgate-cost"] == hold.format()
        assert await s.totals() == (hold.nano, 0)


# --- a stream that outlasts its session's idle time (no restart under it since ADR-0050) --------


@async_test
async def test_t_kil_10_m31_a_switch_on_a_session_stops_a_stream_that_outlasts_its_idle_time(
    tmp_path: Path,
) -> None:
    """The stream keeps its session from going idle (ADR-0050): one switch stops both calls."""
    defaults = SessionDefaults(idle_seconds=100, max_steps=50)
    async with gated(tmp_path, session_defaults=defaults) as (s, up):
        before = await AsgiCall(s.app, CHAT, BODY, s.secret, SESSION).start()
        up.streams[0].put(chat_chunk("a"))
        assert await before.chunk() == chat_chunk("a")
        old = await session_of(s)
        for _ in range(6):
            s.clock.advance(seconds=20)
            await beat(s)
        after = await AsgiCall(s.app, CHAT, BODY, s.secret, SESSION).start()
        assert await session_of(s) == old
        await engage(s, KillTarget.SCOPE, old)
        await beat(s)
        for call in (before, after):
            assert "kill switch" in (await call.read_all()).decode()
            await call.finish()


# --- T-KIL-13: the admin API and the CLI ------------------------------------------------------


@pytest.mark.parametrize("by", ["path", "id"])
@async_test
async def test_t_kil_13_m29_a_switch_on_a_session_made_through_the_api_stops_it(
    tmp_path: Path, by: str
) -> None:
    async with open_admin(tmp_path, session_defaults=ON) as a:
        assert await chat_as(a, a.stack.secret, "s") == 200
        key = (await a.stack.ledger.list_keys(a.stack.scope.id))[0]
        path = f"{PATH}/session:{key.id}:s"
        scope = await a.ok("GET", f"{BASE}/scopes/{quote(path, safe='')}")
        ref = path if by == "path" else scope["id"]
        body = {"target_kind": "scope", "target_ref": ref, "reason": "loop"}
        made = await a.ok("POST", f"{BASE}/kill-switches", 201, json=body)
        assert made["target_ref"] == scope["id"]
        assert await chat_as(a, a.stack.secret, "s") == 503
        assert await chat_as(a, a.stack.secret, "t") == 200
        await a.ok("DELETE", f"{BASE}/kill-switches/{made['id']}", 204)
        assert await chat_as(a, a.stack.secret, "s") == 200


@async_test
async def test_t_kil_13_m30_the_api_refuses_a_switch_that_could_stop_nothing(
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path, session_defaults=SessionDefaults(idle_seconds=60)) as a:
        assert await chat_as(a, a.stack.secret, "s") == 200
        old = await session_of(a.stack)
        a.stack.clock.advance(seconds=61)
        assert await chat_as(a, a.stack.secret, "s") == 200
        assert await session_of(a.stack) != old
        body = {"target_kind": "scope", "target_ref": old, "reason": "loop"}
        err = await a.error("POST", f"{BASE}/kill-switches", 400, json=body)
        assert err["code"] == "invalid_request" and "restarted" in str(err["message"])
        for kind in ("scope", "key"):
            gone = {"target_kind": kind, "target_ref": "nope", "reason": "r"}
            await a.error("POST", f"{BASE}/kill-switches", 404, json=gone)
        for kind in ("provider", "model"):
            gone = {"target_kind": kind, "target_ref": "nope", "reason": "r"}
            await a.error("POST", f"{BASE}/kill-switches", 400, json=gone)
        assert (await a.ok("GET", f"{BASE}/kill-switches"))["data"] == []
