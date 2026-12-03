"""T-BRK-04: 16 hostile streams at once stay within a bounded memory, whatever shape they send.

The provider holds every stream just inside the 1 MiB event limit, in the shape that costs the
parser most, while the others do the same; then it sends on. Measured with `tracemalloc` (peak above
the open streams), as in `test_gateway_memory`. A stream may hold one unfinished event and one
outgoing one; parsing an event is transient and never concurrent (one event loop).
"""

import asyncio
import tracemalloc
from pathlib import Path

import pytest

from spendgate.pipeline.streaming import STREAM_LIMITS
from spendgate.providers.anthropic import AnthropicProvider
from spendgate.providers.google import GoogleProvider
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import CleanRequest, Provider, StreamRelay
from tests.integration.harness import CHAT, async_test, wait_until
from tests.integration.stream_rig import AsgiCall
from tests.integration.test_gateway_streaming import BODY, gated

MIB = 1024 * 1024
STREAMS = 16
CHUNK = 64 * 1024  # what httpx reads from a socket at most
ROOM = MIB - 4096  # just inside the event limit
EMOJI = "\N{GRINNING FACE}".encode()


def _repeat(piece: bytes, head: bytes = b"") -> bytes:
    return head + piece * ((ROOM - len(head)) // len(piece))


# An unfinished event, then the bytes that finish it.
SHAPES: dict[str, tuple[bytes, bytes]] = {
    "one_unfinished_line": (_repeat(b"x", b"data: "), b"\n\n"),
    "one_wide_line": (_repeat(b"x", b"data: " + EMOJI) + b"\n", b"\n"),  # four bytes per character
    "many_small_lines": (_repeat(b"data:" + EMOJI * 8 + b"\n"), b"\n"),  # one object per line
    "a_wide_event_name": (_repeat(b"x", b"event: " + EMOJI) + b"\n", b"data: x\n\n"),
    "line_and_half_a_line": (
        b"data: " + b"x" * (ROOM // 2) + b"\ndata: " + b"x" * (ROOM // 2 - 64),
        b"\n\n",
    ),
    "a_json_bomb": (_repeat(b"[],", b'data: {"usage":['), b"0]}\n\n"),  # 20 times its size, parsed
}


@pytest.mark.slow
@pytest.mark.parametrize("shape", SHAPES)
@async_test
async def test_t_brk_04_sixteen_streams_hold_a_bounded_amount(tmp_path: Path, shape: str) -> None:
    unfinished, rest = SHAPES[shape]
    chunks = [unfinished[i : i + CHUNK] for i in range(0, len(unfinished), CHUNK)]
    async with gated(tmp_path, budget="1000") as (s, up):
        calls = [await AsgiCall(s.app, CHAT, BODY, s.secret).start() for _ in range(STREAMS)]
        tracemalloc.start()
        try:
            for stream in up.streams:
                for chunk in chunks:
                    stream.put(chunk)
            await wait_until(lambda: all(g._queue.empty() for g in up.streams))
            for _ in range(
                50
            ):  # taken from the queue is not yet parsed: let every stream get there
                await asyncio.sleep(0)
            held = tracemalloc.get_traced_memory()[0]
            tracemalloc.reset_peak()
            for stream in up.streams:
                stream.put(rest)
                stream.cut()
            await asyncio.gather(*(call.read_all() for call in calls))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        print(f"\n{shape}: {held / MIB:.1f} MiB held, peak {peak / MIB:.1f} MiB")
        assert held < STREAMS * 1.5 * MIB
        assert peak < 128 * MIB  # a quarter of the reference container
        for call in calls:
            await call.finish()


@pytest.mark.slow
@async_test
async def test_t_brk_04_sixteen_endless_streams_hold_a_bounded_amount(tmp_path: Path) -> None:
    """Complete events without end, and clients that read: cut at the stream limit, never held."""
    event = b"data: " + b"x" * (CHUNK - 8) + b"\n\n"
    async with gated(tmp_path, budget="1000") as (s, up):
        calls = [await AsgiCall(s.app, CHAT, BODY, s.secret).start() for _ in range(STREAMS)]
        tracemalloc.start()
        try:
            peak = 0
            for _ in range(40):
                for stream, call in zip(up.streams, calls, strict=True):
                    stream.put(event)
                    await call.chunk()
                    call.body = b""
                peak = max(peak, tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
        assert peak < STREAMS * 1.5 * MIB
        await asyncio.gather(*(call.disconnect() for call in calls))


GEMINI_USAGE = (
    b'data: {"candidates":[{"content":{"parts":[{"text":"a"}]},"finishReason":"STOP"}],'
    b'"usageMetadata":{"promptTokenCount":3,"candidatesTokenCount":1,"x":['
)
LISTS, OBJECTS = b"[],", b"{},"


def _relays(provider: Provider, path: str, count: int) -> list[StreamRelay]:
    request = CleanRequest(path, "m", {}, stream=True, response_id="r", created=1)
    return [provider.relay(request, STREAM_LIMITS) for _ in range(count)]


KEPT_EVENTS: dict[str, tuple[Provider, str, bytes]] = {
    "gemini_objects": (GoogleProvider(), CHAT, _repeat(OBJECTS, GEMINI_USAGE) + b"0]}}\n\n"),
    "gemini_lists": (GoogleProvider(), CHAT, _repeat(LISTS, GEMINI_USAGE) + b"0]}}\n\n"),
    "gemini_text": (
        GoogleProvider(), CHAT, b'data: {"usageMetadata":"' + b"x" * ROOM + b'"}\n\n',
    ),
    "anthropic": (
        AnthropicProvider(), "/v1/messages",
        _repeat(OBJECTS, b'data: {"type":"message_delta","usage":{"output_tokens":1,"x":[')
        + b"0]}}\n\n",
    ),
    "openai_chat": (
        OpenAIProvider(), CHAT,
        _repeat(OBJECTS, b'data: {"choices":[],"usage":{"x":[') + b"0]}}\n\n",
    ),
    "openai_responses": (
        OpenAIProvider(), "/v1/responses",
        _repeat(OBJECTS, b'data: {"type":"response.completed","response":{"usage":{"x":[')
        + b"0]}}}\n\n",
    ),
}  # fmt: skip


@pytest.mark.slow
@pytest.mark.parametrize("case", KEPT_EVENTS)
def test_t_brk_04_no_adapter_keeps_a_parsed_event(case: str) -> None:
    """What a relay remembers between events is a few counters, not what came beside them."""
    provider, path, event = KEPT_EVENTS[case]
    relays = _relays(provider, path, STREAMS)
    tracemalloc.start()
    try:
        for relay in relays:
            relay.feed(event)
        held, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    print(f"\n{case}: {held / MIB:.2f} MiB held, peak {peak / MIB:.1f} MiB")
    assert held < MIB
    assert peak < 128 * MIB


def test_the_line_limit_is_the_event_limit() -> None:
    """An event is one line: a lower line limit would be an undocumented event limit."""
    assert STREAM_LIMITS.max_line_bytes == STREAM_LIMITS.max_event_bytes == MIB
