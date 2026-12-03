"""M-13: a Gemini stream whose usage holds an invalid counter is unreadable: the full hold.

The relay keeps only the counters of `usageMetadata` (T-BRK-04). One that is present but no count
must stay a fault: dropped, it would read as 0 and the call would be booked for less than it cost.
"""

import json
from pathlib import Path

import httpx
import pytest

from spendgate.core.outcomes import Outcome
from spendgate.providers.google_stream import ChatStream
from spendgate.providers.port import SseEvent
from tests.integration.harness import CHAT, async_test, open_stack

COUNTERS = [
    "promptTokenCount", "toolUsePromptTokenCount", "cachedContentTokenCount",
    "candidatesTokenCount", "thoughtsTokenCount", "totalTokenCount",
]  # fmt: skip
INVALID = ["900", -1, 2**63, 1.5, None, True, [], {}]
GOOD: dict[str, object] = {"promptTokenCount": 5, "candidatesTokenCount": 1}


def last_chunk(usage: dict[str, object]) -> str:
    parts = {"content": {"parts": [{"text": "a"}]}, "finishReason": "STOP"}
    return json.dumps({"candidates": [parts], "usageMetadata": usage})


@pytest.mark.parametrize("counter", COUNTERS)
@pytest.mark.parametrize("value", INVALID, ids=str)
def test_m13_an_invalid_gemini_counter_makes_the_usage_unreadable(
    counter: str, value: object
) -> None:
    stream = ChatStream("m", "i", 1)
    stream.feed(SseEvent(None, last_chunk(GOOD | {counter: value})))
    assert stream.usage() is None


def test_m13_the_same_usage_without_the_invalid_counter_is_read() -> None:
    stream = ChatStream("m", "i", 1)
    stream.feed(SseEvent(None, last_chunk(GOOD | {"somethingElse": "900"})))
    usage = stream.usage()
    assert usage is not None and (usage.input_tokens, usage.output_tokens) == (5, 1)


@pytest.mark.parametrize("counter", COUNTERS)
@async_test
async def test_m13_a_gemini_stream_with_an_invalid_counter_is_charged_the_full_hold(
    tmp_path: Path, counter: str
) -> None:
    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"data: {last_chunk(GOOD | {counter: '900'})}\n\n")

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    async with open_stack(tmp_path, pipeline_kwargs={"sender": client}) as s:
        messages = [{"role": "user", "content": "hi"}]
        body: dict[str, object] = {"model": "gemini", "max_tokens": 50, "messages": messages}
        assert (await s.post(CHAT, body | {"stream": True})).status_code == 200
        await s.pipeline.aclose()
        assert s.observer.settled[0].outcome is Outcome.OK_NO_USAGE
        assert await s.totals() == (s.observer.held[0].hold.nano, 0)
    await client.aclose()
