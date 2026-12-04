"""What the size of an answer, a line or an event says about the deployment: nothing (ADR-0043).

The caller's own text and chosen output size set those sizes, and the breaker is shared by every
key. A stream is one result: its head is an answer, and if the provider breaks it later, that same
result becomes a failure.
The charge of a cut stream is what it was: its final usage if seen, else the full hold (M-13).
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from spendgate.core.failures import StopReason
from spendgate.core.outcomes import Outcome
from spendgate.core.policy import KillSwitch, KillTarget
from spendgate.ledger.key_types import KeySpec
from spendgate.pipeline.model import CHAT as CHAT_ENDPOINT
from spendgate.providers.port import SseLimits
from tests.integration.harness import CHAT, NOW_MS, Stack, async_test, open_stack
from tests.integration.stream_rig import (
    DONE,
    AsgiCall,
    GatedStream,
    chat_chunk,
    chat_usage,
    sse,
)
from tests.integration.test_calls_error_code import codes
from tests.integration.uploads import Body, bearer, second_key

RESPONSES = "/v1/responses"
MIB = 1024 * 1024
TRIPS = 5
BUFFERED: dict[str, object] = {
    "model": "alpha-one", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}],
}  # fmt: skip
STREAMED = BUFFERED | {"stream": True}
RESPONSES_USAGE = {
    "input_tokens": 20, "output_tokens": 5, "total_tokens": 25,
    "input_tokens_details": {"cached_tokens": 0},
    "output_tokens_details": {"reasoning_tokens": 0},
}  # fmt: skip


class Upstream(httpx.AsyncBaseTransport):
    """Echoes a Responses request's instructions, as OpenAI does; gates every chat stream."""

    def __init__(self) -> None:
        self.down = False
        self.answer: bytes | None = None
        self.raises: Exception | None = None
        self.calls = 0
        self.streams: list[GatedStream] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        if self.down:
            return httpx.Response(500, content=b"{}")
        if request.url.path.endswith("/audio/speech") and self.answer is not None:
            return httpx.Response(200, content=self.answer)
        body = json.loads(await request.aread())
        if request.url.path.endswith("/responses"):
            return httpx.Response(200, content=b"".join(_responses(body.get("instructions"))))
        said = (body.get("messages") or [{}])[0].get("content")
        if said in {"poison", "429"}:
            return httpx.Response(429 if said == "429" else 500, content=b"{}")
        if body.get("stream"):
            self.streams.append(GatedStream())
            return httpx.Response(200, stream=self.streams[-1])
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        tier = {"service_tier": "default"}  # every answer names it (M-46)
        return httpx.Response(200, json={"choices": [], "usage": usage, **tier})


def _responses(instructions: object) -> list[bytes]:
    head = {"id": "r", "instructions": instructions, "usage": None}
    last = {"id": "r", "instructions": instructions, "output": [], "usage": RESPONSES_USAGE}
    last["service_tier"] = "default"  # the terminal event names the tier (M-46)
    return [
        sse({"type": "response.created", "response": head}, "response.created"),
        sse({"type": "response.output_text.delta", "delta": "hi"}, "response.output_text.delta"),
        sse({"type": "response.completed", "response": last}, "response.completed"),
    ]


@asynccontextmanager
async def opened(
    tmp_path: Path, max_json_body: int | None = None, **kwargs: object
) -> AsyncIterator[tuple[Stack, Upstream]]:
    up = Upstream()
    client = httpx.AsyncClient(transport=up)
    sender = {"sender": client, **kwargs}
    async with open_stack(tmp_path, max_json_body=max_json_body, pipeline_kwargs=sender) as s:
        yield s, up
    await client.aclose()


async def served(s: Stack, up: Upstream, key: str) -> bool:
    before = up.calls
    status = (await s.post(CHAT, BUFFERED, key=key)).status_code
    assert (status, up.calls - before) in {(200, 1), (503, 0)}
    return status == 200


async def half_open(s: Stack, up: Upstream) -> None:
    up.down = True
    for _ in range(TRIPS):
        assert (await s.post(CHAT, BUFFERED)).status_code == 502
    up.down = False
    s.clock.advance(seconds=6)


# --- sizes the caller causes ----------------------------------------------------------------------


async def instruct(s: Stack, size: int) -> httpx.Response:
    body = {"model": "alpha-one", "input": "hi", "max_output_tokens": 16, "stream": True}
    return await s.post(RESPONSES, body | {"instructions": "a " * (size // 2)})


@pytest.mark.parametrize("size", [60_000, 70_000, 1_000_000])
@async_test
async def test_t_brk_02_an_event_below_the_event_limit_is_relayed_and_booked_from_its_usage(
    tmp_path: Path, size: int
) -> None:
    """An SSE event is one line: the line limit must not be a lower, undocumented event limit."""
    async with opened(tmp_path) as (s, _):
        answer = await instruct(s, size)
        assert "response.completed" in answer.text and '"error"' not in answer.text
        assert [a.outcome for a in s.observer.attempts] == [Outcome.OK]
        assert (await s.totals()) == (4500, 0)  # 20 tokens in, 5 out: not the hold


@async_test
async def test_t_brk_02_streams_over_the_event_limit_do_not_refuse_another_key(
    tmp_path: Path,
) -> None:
    # An echo over the 1 MiB event limit needs a JSON body over 1 MiB: the cap is set to 4 MiB
    # here so that this holds whatever the default.
    async with opened(tmp_path, max_json_body=4 * 1024 * 1024) as (s, up):
        victim = await second_key(s)
        for _ in range(3):  # three used to open it: a success and a failure each
            assert '"error"' in (await instruct(s, 1_100_000)).text
            assert s.observer.attempts[-1].outcome is Outcome.STREAM_BROKEN
        await s.pipeline.drain()
        holds = sum(held.hold.nano for held in s.observer.held)
        assert await s.totals() == (holds, 0)  # each cut stream is charged in full, as before
        assert await served(s, up, victim)


@pytest.mark.parametrize(
    "limits",
    [SseLimits(max_events=1), SseLimits(max_stream_bytes=500), SseLimits(max_event_bytes=400)],
    ids=["events", "stream_bytes", "event_bytes"],
)
@async_test
async def test_t_brk_02_no_stream_limit_counts_towards_the_breaker(
    tmp_path: Path, limits: SseLimits
) -> None:
    async with opened(tmp_path, stream_limits=limits) as (s, up):
        victim = await second_key(s)
        for _ in range(2 * TRIPS):
            assert '"error"' in (await instruct(s, 1_000)).text
        assert await served(s, up, victim)


@async_test
async def test_t_brk_02_a_stream_over_a_limit_is_the_answer_its_head_was(tmp_path: Path) -> None:
    """It proves that the provider answers, like a 400 would, and nothing against it."""
    async with opened(tmp_path) as (s, up):
        victim = await second_key(s)
        await half_open(s, up)
        assert '"error"' in (await instruct(s, 1_100_000)).text
        assert await served(s, up, victim) and await served(s, up, victim)


@async_test
async def test_t_brk_02_answers_over_the_size_cap_do_not_refuse_another_key(tmp_path: Path) -> None:
    async with opened(tmp_path) as (s, up):
        victim = await second_key(s)
        up.answer = b"\0" * (64 * MIB + 1)
        speech: dict[str, object] = {
            "model": "tts",
            "input": "9" * 100,
            "voice": "alloy",
            "response_format": "pcm",
        }
        for _ in range(TRIPS):
            assert (await s.post("/v1/audio/speech", speech)).status_code == 502
        holds = sum(held.hold.nano for held in s.observer.held)
        assert await s.totals() == (holds, 0)  # charged in full, as before
        up.answer = b"\0"
        assert (await s.post("/v1/audio/speech", speech, key=victim)).status_code == 200


@async_test
async def test_t_brk_02_a_full_connection_pool_does_not_refuse_another_key(tmp_path: Path) -> None:
    """A pool timeout says our own pool was full (slow calls of anyone, to any provider)."""
    async with opened(tmp_path) as (s, up):
        victim = await second_key(s)
        up.raises = httpx.PoolTimeout("no connection free")
        for _ in range(TRIPS):
            assert (await s.post(CHAT, BUFFERED)).status_code == 502
        up.raises = None
        assert await s.totals() == (0, 0)
        assert await served(s, up, victim)


@async_test
async def test_t_brk_01_one_key_cannot_take_a_deployment_away_with_streams_and_a_cancel(
    tmp_path: Path,
) -> None:
    """The chain of both faults: oversize streams, the cooldown, then one cancelled probe."""
    async with opened(tmp_path) as (s, up):
        victim = await second_key(s)
        for _ in range(3):
            await instruct(s, 1_100_000)
        s.clock.advance(seconds=6)
        call = AsgiCall(s.app, CHAT, STREAMED, s.secret)
        await call.start()
        await call.disconnect()
        for hours in (0, 1, 24):
            s.clock.advance(seconds=hours * 3600)
            assert await served(s, up, victim)


# --- one verdict per stream, however it ends ------------------------------------------------------

type End = Callable[[Stack, AsgiCall, GatedStream], Awaitable[None]]


async def normal(_s: Stack, call: AsgiCall, stream: GatedStream) -> None:
    for frame in (chat_usage(), DONE):
        stream.put(frame)
    stream.end()
    await call.read_all()


async def without_usage(_s: Stack, call: AsgiCall, stream: GatedStream) -> None:
    stream.end()
    await call.read_all()


async def cut(_s: Stack, call: AsgiCall, stream: GatedStream) -> None:
    stream.cut()
    await call.read_all()


async def malformed(_s: Stack, call: AsgiCall, stream: GatedStream) -> None:
    stream.put(b"data: \xff\xfe\n\n")
    await call.read_all()


async def half_an_event(_s: Stack, call: AsgiCall, stream: GatedStream) -> None:
    stream.put(b"data: {")
    stream.end()
    await call.read_all()


async def over_a_limit(_s: Stack, call: AsgiCall, stream: GatedStream) -> None:
    stream.put(b"data: " + b"x" * (2 * MIB) + b"\n\n")
    await call.read_all()


async def client_leaves(_s: Stack, call: AsgiCall, _stream: GatedStream) -> None:
    await call.disconnect()


async def kill_switch(s: Stack, call: AsgiCall, _stream: GatedStream) -> None:
    switch = KillSwitch(KillTarget.GLOBAL)
    sid = await s.ledger.engage_kill_switch(switch, actor="t", reason="t", now=s.clock.now())
    await s.pipeline.watch_streams()
    await call.read_all()
    await s.ledger.lift_kill_switch(sid, actor="t", now=s.clock.now())


async def lease_lost(s: Stack, call: AsgiCall, _stream: GatedStream) -> None:
    leases = s.pipeline._leases
    leases.renewed(s.clock.now(), leases.watched(), frozenset())
    await call.read_all()


async def renewal_failed(s: Stack, call: AsgiCall, _stream: GatedStream) -> None:
    s.pipeline._leases.failed(s.pipeline._leases.watched())
    await call.read_all()


async def lease_expiring(s: Stack, call: AsgiCall, stream: GatedStream) -> None:
    s.clock.advance(seconds=50)  # inside one heartbeat of the end of its lease
    stream.put(chat_chunk("late"))
    await call.read_all()


async def too_long(s: Stack, call: AsgiCall, _stream: GatedStream) -> None:
    s.pipeline._leases.expire(s.clock.now() + 901_000)
    await call.read_all()


async def session_time(s: Stack, call: AsgiCall, _stream: GatedStream) -> None:
    (body,) = s.pipeline._leases.open()
    body.abort(StopReason.SESSION_TIME)
    await call.read_all()


async def relay_bug(s: Stack, call: AsgiCall, stream: GatedStream) -> None:
    (body,) = s.pipeline._leases.open()

    def boom(_chunk: bytes) -> bytes:
        raise TypeError("injected")

    body._live.relay.feed = boom  # type: ignore[attr-defined]
    stream.put(chat_chunk("x"))
    await call.read_all()


async def close_bug(s: Stack, call: AsgiCall, stream: GatedStream) -> None:
    (body,) = s.pipeline._leases.open()

    def boom() -> bytes:
        raise TypeError("injected")

    body._live.relay.close = boom  # type: ignore[attr-defined]
    stream.end()
    await call.read_all()


async def shutdown(s: Stack, call: AsgiCall, _stream: GatedStream) -> None:
    await s.pipeline.aclose()


async def half_a_data_event(_s: Stack, call: AsgiCall, stream: GatedStream) -> None:
    stream.put(b"data: {}\n")  # the line is whole, the blank line after it never comes
    stream.end()
    await call.read_all()


async def inside_a_data_line(_s: Stack, call: AsgiCall, stream: GatedStream) -> None:
    stream.put(b'data: {"choi')
    stream.cut()
    await call.read_all()


KEPT: list[End] = [
    normal, without_usage, client_leaves, kill_switch, lease_lost, renewal_failed, lease_expiring,
    too_long, session_time, shutdown, over_a_limit, relay_bug, close_bug,
]  # fmt: skip
BROKE: list[End] = [cut, malformed, half_an_event, half_a_data_event, inside_a_data_line]


async def stream(s: Stack, up: Upstream, end: End, *, relayed: bool = True) -> None:
    call = await AsgiCall(s.app, CHAT, STREAMED, s.secret).start()
    assert call.status == 200
    gate = up.streams[-1]
    if relayed:
        gate.put(chat_chunk("a"))
        assert await call.chunk() == chat_chunk("a")
    await end(s, call, gate)
    await s.pipeline.drain()


@pytest.mark.parametrize("end", KEPT + BROKE)
@async_test
async def test_t_brk_03_a_stream_is_one_failure_or_none(tmp_path: Path, end: End) -> None:
    """Five streams the provider broke are five failures of five; any other five open nothing."""
    async with opened(tmp_path) as (s, up):
        victim = await second_key(s)
        for _ in range(TRIPS):  # not four: each is one result, below the minimum of five
            await stream(s, up, end)
        assert await served(s, up, victim) is (end not in BROKE)


@pytest.mark.parametrize("end", BROKE)
@async_test
async def test_t_brk_03_a_stream_the_provider_broke_is_not_a_success_too(
    tmp_path: Path, end: End
) -> None:
    """Four good calls and four broken streams are half of eight, the threshold: it opens."""
    async with opened(tmp_path) as (s, up):
        victim = await second_key(s)
        for _ in range(4):
            assert await served(s, up, victim)
        for _ in range(4):
            await stream(s, up, end)
        assert not await served(s, up, victim)


@pytest.mark.parametrize("relayed", [True, False], ids=["some_output", "no_output"])
@pytest.mark.parametrize("end", KEPT + BROKE)
@async_test
async def test_t_brk_03_no_ending_of_a_stream_leaves_a_probe_out(
    tmp_path: Path, end: End, relayed: bool
) -> None:
    async with opened(tmp_path) as (s, up):
        victim = await second_key(s)
        await half_open(s, up)
        await stream(s, up, end, relayed=relayed)
        assert await served(s, up, victim)


@async_test
async def test_a_relay_that_raises_at_the_end_is_settled_as_our_own_fault(tmp_path: Path) -> None:
    async with opened(tmp_path) as (s, up):
        await stream(s, up, close_bug)
        assert s.observer.attempts[-1].outcome is Outcome.STREAM_BROKEN
        assert codes(tmp_path, s.observer.held[0].request_id) == [("stream_broken", "relay_error")]
        assert await s.totals() == (s.observer.held[0].hold.nano, 0)
        assert s.observer.internal[0].fault.where == "stream.relay"


@async_test
async def test_t_brk_03_a_running_probe_stream_does_not_hold_the_others_back(
    tmp_path: Path,
) -> None:
    async with opened(tmp_path) as (s, up):
        victim = await second_key(s)
        await half_open(s, up)
        long = await AsgiCall(s.app, CHAT, STREAMED, s.secret).start()
        other = await AsgiCall(s.app, CHAT, STREAMED, victim).start()
        assert (long.status, other.status) == (200, 200)
        await asyncio.gather(long.disconnect(), other.disconnect())


@async_test
async def test_t_brk_03_a_stream_nobody_reads_or_closes_leaves_nothing_behind(
    tmp_path: Path,
) -> None:
    """The handler died between the reply and the first read: nothing will end this stream soon. Its
    head is one result in the window, like any other, and ages out of it."""
    async with opened(tmp_path) as (s, up):
        victim = await second_key(s)
        await half_open(s, up)
        raw = json.dumps(STREAMED).encode()
        for _ in range(10):
            reply = await s.pipeline.serve(CHAT_ENDPOINT, bearer(s), Body([raw]))
            assert reply.stream is not None
        assert await served(s, up, victim)
        health = s.pipeline._router.targets("alpha-one")[0].shared.health
        assert health._probe is None and len(health._results) == 11
        s.clock.advance(seconds=61)  # the window; the ten streams are still open
        up.down = True
        for _ in range(TRIPS):  # ten that still counted would be ten good results of fifteen
            assert (await s.post(CHAT, BUFFERED, key=victim)).status_code == 502
        assert not await served(s, up, victim)


@async_test
async def test_t_brk_06_a_provider_that_cuts_every_stream_after_40_s_opens_the_breaker(
    tmp_path: Path,
) -> None:
    async with opened(tmp_path) as (s, up):
        leases, refused = s.pipeline._leases, 0
        running: list[tuple[int, AsgiCall, GatedStream]] = []
        for n in range(100):  # one stream every 4 s
            call = await AsgiCall(s.app, CHAT, STREAMED, s.secret).start()
            if call.status == 200:
                running.append((n + 10, call, up.streams[-1]))
            else:
                refused += 1
                await call.disconnect()
            s.clock.advance(seconds=4)
            leases.renewed(s.clock.now(), leases.watched(), leases.watched())
            while running and running[0][0] <= n:
                _, ended, gate = running.pop(0)
                await cut(s, ended, gate)
        assert refused >= 20
        await asyncio.gather(*(call.disconnect() for _, call, _ in running))


# --- long streams in flight together with fast failures -------------------------------------------


async def under_attack(  # noqa: PLR0913, PLR0917 - a scenario with its knobs
    s: Stack, up: Upstream, victim: str, per_second: int, stream_s: int, message: str
) -> tuple[int, int]:
    """(served, refused) of a victim's long streams over 40 s, against one bad call a second."""
    running: list[tuple[int, AsgiCall, GatedStream]] = []
    served_, refused = 0, 0
    bad = BUFFERED | {"messages": [{"role": "user", "content": message}]}
    for second in range(40):
        for _ in range(per_second):
            call = await AsgiCall(s.app, CHAT, STREAMED, victim).start()
            if call.status == 200:
                served_ += 1
                running.append((second + stream_s, call, up.streams[-1]))
            else:
                refused += 1
                await call.disconnect()
        await s.post(CHAT, bad)
        s.clock.advance(seconds=1)
        for item in [r for r in running if r[0] <= second]:
            running.remove(item)
            await normal(s, item[1], item[2])
    await asyncio.gather(*(call.disconnect() for _, call, _ in running))
    return served_, refused


@async_test
async def test_t_brk_05_one_keys_failures_do_not_close_a_healthy_streaming_deployment(
    tmp_path: Path,
) -> None:
    async with opened(tmp_path) as (s, up):
        victim = await second_key(s)
        s.clock.advance(seconds=6)
        assert await under_attack(s, up, victim, 2, 6, "poison") == (80, 0)


@pytest.mark.parametrize("message", ["poison", "429"])
@async_test
async def test_t_brk_05_one_keys_failures_do_not_keep_it_shut_after_an_outage(
    tmp_path: Path, message: str
) -> None:
    async with opened(tmp_path) as (s, up):
        victim = await second_key(s)
        await half_open(s, up)
        assert await under_attack(s, up, victim, 3, 4, message) == (120, 0)


@async_test
async def test_t_brk_03_two_gateways_hear_only_their_own_streams(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    async with opened(tmp_path / "a") as (one, up), opened(tmp_path / "b") as (two, other_up):
        made = await one.keys.create_key(KeySpec(one.scope.id, "v"), actor="t", now=NOW_MS)
        for _ in range(TRIPS):
            await stream(one, up, cut)
        assert not await served(one, up, made.secret)
        assert await served(two, other_up, two.secret)
