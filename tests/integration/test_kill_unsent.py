"""A call whose request has not left is stopped for free, whatever it is waiting for (M-31, M-13).

T-KIL-14: queued for a connection, connecting, in the TLS handshake, or asking a proxy for a
tunnel. Real httpx and httpcore on a network without sockets (`tests/fakes/network.py`).
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from spendgate.core.failures import StopReason
from spendgate.core.money import Money
from spendgate.core.outcomes import Outcome, ReservationState
from spendgate.core.policy import KillSwitch, KillTarget
from spendgate.ledger.port import MoneyLedger
from spendgate.local.runtime import Call, Runtime
from spendgate.pipeline.departure import ReportingSender
from tests.conftest import FakeClock
from tests.fakes.network import Network
from tests.integration.harness import CHAT, NOW_MS, Stack, async_test, open_stack, wait_until
from tests.integration.stream_rig import AsgiCall
from tests.integration.test_calls_error_code import codes
from tests.integration.test_gateway_stream_stops import beat, engage
from tests.integration.test_gateway_streaming import BODY, priced
from tests.integration.test_kill_in_flight import Beats, Unreadable, unreadable
from tests.integration.test_local_support import settings_in

BUFFERED = {k: v for k, v in BODY.items() if k != "stream"}


@asynccontextmanager
async def stack(
    tmp_path: Path,
    connections: int = 10,
    *,
    proxy: bool = False,
    wrap_ledger: Callable[[MoneyLedger], MoneyLedger] | None = None,
    **kw: object,
) -> AsyncIterator[tuple[Stack, Network]]:
    net = Network()
    client = net.client(connections, proxy=proxy)
    try:
        async with open_stack(
            tmp_path,
            pipeline_kwargs={"sender": ReportingSender(client), **kw},
            wrap_ledger=wrap_ledger,
        ) as s:
            yield s, net
    finally:
        net.answers.set()
        await client.aclose()


def start(s: Stack, *, stream: bool) -> "asyncio.Task[AsgiCall]":
    body = BODY if stream else BUFFERED
    return asyncio.ensure_future(AsgiCall(s.app, CHAT, body, s.secret).start())


async def finished(task: "asyncio.Task[AsgiCall]") -> AsgiCall:
    call = await asyncio.wait_for(task, 5)
    await call.read_all()
    await call.finish()
    return call


async def free(s: Stack, n: int, call: AsgiCall) -> None:
    """Call `n` ended `kill_switch` at cost 0: released, with no attempt on the record."""
    assert call.status == 503 and b"kill_switch" in call.body
    assert call.headers["x-spendgate-cost"].startswith("0.0000")
    rid = s.observer.held[n].request_id
    res = await s.ledger.get_reservation(rid)
    assert res is not None and res.state is ReservationState.RELEASED
    assert await s.ledger.get_calls(rid) == ()


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "stream"])
@async_test
async def test_t_kil_14_m31_a_call_queued_for_a_connection_is_stopped_unsent_and_free(
    tmp_path: Path, stream: bool
) -> None:
    """The stop itself frees the connection: it cuts the stream that has it. The call that waits
    for it must not go out on it."""
    async with stack(tmp_path, connections=1) as (s, net):
        holder = start(s, stream=True)
        await wait_until(lambda: len(net.requests) == 1)
        queued = start(s, stream=stream)
        await wait_until(lambda: len(s.observer.held) == 2)
        await engage(s, KillTarget.GLOBAL, "")
        await beat(s)
        await free(s, 1, await finished(queued))
        assert (await finished(holder)).status == 503
        assert len(net.requests) == 1
        hold = s.observer.held[0].hold.nano
        assert await s.totals() == (hold, 0)  # the one that was sent, and nothing else


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "stream"])
@async_test
async def test_t_kil_14_m31_a_queued_call_nobody_can_check_is_told_to_retry_not_that_it_failed(
    tmp_path: Path, stream: bool
) -> None:
    """Its request never left, so what failed is the ledger: 503 with a retry, not the 502 of a call
    the provider may have begun. The one that holds the connection was sent: 502."""
    made: list[Unreadable] = []
    async with stack(tmp_path, connections=1, wrap_ledger=unreadable(made)) as (s, net):
        holder = start(s, stream=True)
        await wait_until(lambda: len(net.requests) == 1)
        queued = start(s, stream=stream)
        await wait_until(lambda: len(s.observer.held) == 2)
        made[0].down = True
        await Beats(s).run(3)  # two failed reads or more, and a lease since the holds' own
        call = await finished(queued)
        assert (call.status, call.headers.get("x-should-retry")) == (503, None)  # may retry
        assert call.headers["retry-after"] == "5"
        assert b"ledger_unavailable" in call.body
        assert (await finished(holder)).status == 502
        assert len(net.requests) == 1 and await s.totals() == (s.observer.held[0].hold.nano, 0)


WAITS = {
    "connect": lambda net: net.connect,
    "tls": lambda net: net.tls,
    "tunnel": lambda net: net.tunnel,
}


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "stream"])
@pytest.mark.parametrize("where", list(WAITS))
@async_test
async def test_t_kil_14_m31_a_call_that_is_still_connecting_is_stopped_unsent_and_free(
    tmp_path: Path, where: str, stream: bool
) -> None:
    async with stack(tmp_path, proxy=where == "tunnel") as (s, net):
        WAITS[where](net).clear()
        task = start(s, stream=stream)
        await wait_until(lambda: net.connecting == 1)
        for _ in range(20):
            await asyncio.sleep(0)  # into the wait itself
        await engage(s, KillTarget.GLOBAL, "")
        await beat(s)
        await free(s, 0, await finished(task))
        WAITS[where](net).set()
        assert net.requests == [] and await s.totals() == (0, 0)


@pytest.mark.parametrize("proxy", [False, True], ids=["direct", "proxy"])
@async_test
async def test_t_kil_14_m13_once_the_request_has_left_a_stopped_stream_costs_the_full_hold(
    tmp_path: Path, proxy: bool
) -> None:
    async with stack(tmp_path, proxy=proxy) as (s, net):
        task = start(s, stream=True)
        await wait_until(lambda: len(net.requests) == 1)
        await engage(s, KillTarget.GLOBAL, "")
        await beat(s)
        assert (await finished(task)).status == 503
        assert await s.totals() == (s.observer.held[0].hold.nano, 0)
        rid = s.observer.held[0].request_id
        assert codes(tmp_path, rid) == [(Outcome.STREAM_BROKEN, StopReason.KILL_SWITCH)]


@pytest.mark.parametrize("proxy", [False, True], ids=["direct", "proxy"])
@async_test
async def test_t_kil_14_m31_once_the_request_has_left_a_buffered_call_finishes(
    tmp_path: Path, proxy: bool
) -> None:
    async with stack(tmp_path, proxy=proxy) as (s, net):
        task = start(s, stream=False)
        await wait_until(lambda: len(net.requests) == 1)
        await engage(s, KillTarget.GLOBAL, "")
        await beat(s)
        net.answers.set()
        assert (await finished(task)).status == 200
        assert await s.totals() == (priced(s), 0)


@async_test
async def test_t_kil_14_m13_a_request_on_a_connection_used_before_has_left_too(
    tmp_path: Path,
) -> None:
    """No connect and no tunnel come first this time."""
    async with stack(tmp_path, connections=1, proxy=True) as (s, net):
        net.answers.set()
        assert (await finished(start(s, stream=False))).status == 200
        net.answers.clear()
        task = start(s, stream=True)
        await wait_until(lambda: len(net.requests) == 2)
        await engage(s, KillTarget.GLOBAL, "")
        await beat(s)
        assert (await finished(task)).status == 503
        assert await s.totals() == (priced(s) + s.observer.held[1].hold.nano, 0)


@async_test
async def test_m13_a_client_that_leaves_before_the_request_left_pays_nothing(
    tmp_path: Path,
) -> None:
    async with stack(tmp_path) as (s, net):
        net.connect.clear()
        raw = AsgiCall(s.app, CHAT, BODY, s.secret)
        task = asyncio.ensure_future(raw.start())
        await wait_until(lambda: net.connecting == 1)
        assert raw._task is not None
        raw._task.cancel()
        await asyncio.gather(raw._task, return_exceptions=True)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await s.pipeline.drain()
        assert await s.totals() == (0, 0) and net.requests == []


@async_test
async def test_m13_a_deadline_before_the_request_left_costs_nothing(tmp_path: Path) -> None:
    async with stack(tmp_path, max_request_seconds=0.05) as (s, net):
        net.connect.clear()
        call = await finished(start(s, stream=False))
        assert call.status == 504 and await s.totals() == (0, 0)


@async_test
async def test_t_kil_14_m13_a_client_that_somebody_else_built_is_never_taken_for_unsent(
    tmp_path: Path,
) -> None:
    """Nobody says when a request leaves there, so a call that is under way counts as sent."""
    net = Network()
    client = net.client()
    async with open_stack(tmp_path, pipeline_kwargs={"sender": client}) as s:
        net.connect.clear()
        task = start(s, stream=True)
        await wait_until(lambda: net.connecting == 1)
        await engage(s, KillTarget.GLOBAL, "")
        await beat(s)
        assert (await finished(task)).status == 503
        assert await s.totals() == (s.observer.held[0].hold.nano, 0)
    await client.aclose()


@pytest.mark.parametrize("ours", [True, False], ids=["own-client", "given-client"])
@async_test
async def test_t_kil_14_m31_library_mode_stops_an_unsent_call_for_free(
    tmp_path: Path, ours: bool
) -> None:
    """With the client it builds itself. A given one may have any transport: it counts as sent."""
    net, clock = Network(), FakeClock(NOW_MS)
    cap = Money.from_amount("10", "USD")
    given = None if ours else net.client()
    runtime = Runtime(
        settings_in(tmp_path), tmp_path / "local.db", cap, client=given, now_ms=clock.now
    )
    if ours:
        net.under(runtime._client)
    pipeline = await runtime.start()
    try:
        net.connect.clear()
        raw = httpx.Request("POST", "http://x", json=BODY).read()
        call = Call("POST", CHAT, {"content-type": "application/json"}, raw, None)
        pending = asyncio.ensure_future(runtime.handle(call))
        await wait_until(lambda: net.connecting == 1)
        switch = KillSwitch(KillTarget.GLOBAL)
        await runtime._ledger.engage_kill_switch(switch, actor="t", reason="r", now=NOW_MS)
        await pipeline.renew_leases()
        await pipeline.watch_streams()
        reply = await asyncio.wait_for(pending, 5)
        assert reply.status == 503
        assert (float(reply.headers["X-Spendgate-Cost"].split()[0]) == 0) is ours
    finally:
        await runtime.aclose()
        if given is not None:
            await given.aclose()


type Act = Callable[[Stack], Awaitable[None]]


class Stuck(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"error":'
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        pass


class ErrorHead(httpx.AsyncBaseTransport):
    def __init__(self, status: int) -> None:
        self.status, self.seen = status, 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.seen += 1
        headers = {"content-type": "application/json"}
        return httpx.Response(self.status, headers=headers, stream=Stuck())


@pytest.mark.parametrize("status", [429, 400, 500])
@async_test
async def test_t_kil_09_m13_a_stop_while_an_error_body_is_read_charges_by_its_status(
    tmp_path: Path, status: int
) -> None:
    """A `free_statuses` head says that nothing was done, body or not. No other status does."""
    up = ErrorHead(status)
    async with open_stack(
        tmp_path, pipeline_kwargs={"sender": httpx.AsyncClient(transport=up)}
    ) as s:
        task = start(s, stream=True)
        await wait_until(lambda: up.seen == 1)
        for _ in range(20):
            await asyncio.sleep(0)
        await engage(s, KillTarget.GLOBAL, "")
        await beat(s)
        assert (await finished(task)).status == 503
        hold = s.observer.held[0].hold.nano
        assert await s.totals() == ((0 if status == 429 else hold), 0)
        (row,) = await s.ledger.get_calls(s.observer.held[0].request_id)
        assert row.http_status == status
