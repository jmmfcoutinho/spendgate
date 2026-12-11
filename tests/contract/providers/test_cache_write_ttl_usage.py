"""The split of cache writes by lifetime, as the usage readers take it (M-54, T-PRV-04, ADR-0064).

Anthropic reports it in `usage.cache_creation` (`ephemeral_5m_input_tokens`,
`ephemeral_1h_input_tokens`), in a plain answer and in a stream's `message_start` (the recorded
live answers in `anthropic/fixtures/` carry it). A LiteLLM proxy relays it in
`prompt_tokens_details.cache_creation_token_details` (read in its source, `types/utils.py`). A split
that cannot be read is no split: every write is then priced at `cache_write_per_mtok`, the dearest,
and the rest of the usage is read as before.
"""

import json

import pytest

from spendgate.core.cost import Usage
from spendgate.providers import openai_shapes as shapes
from spendgate.providers.anthropic import AnthropicProvider
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import CleanRequest, Json, SseEvent, UpstreamResponse
from spendgate.providers.sse import serialise
from tests.contract.providers.openai.test_litellm_cache_writes import (
    FIVE_MIN,
    ONE_HOUR,
    litellm_usage,
    read,
)

ANTHROPIC = AnthropicProvider()
MESSAGES = CleanRequest("/v1/messages", "claude-sonnet-5-5", {}, output_ceiling=100)
STREAM = CleanRequest("/v1/messages", "claude-sonnet-5-5", {"stream": True}, output_ceiling=100)
WRITTEN = 1_000
BASE = Usage(input_tokens=WRITTEN + 10, output_tokens=5, cache_write_tokens=WRITTEN)


def anthropic_usage(split: Json, written: int = WRITTEN) -> dict[str, Json]:
    usage: dict[str, Json] = {
        "input_tokens": 10,
        "output_tokens": 5,
        "cache_creation_input_tokens": written,
        "cache_read_input_tokens": 0,
    }
    return usage | ({} if split is None else {"cache_creation": split})


def plain(usage: Json) -> Usage | None:
    body = json.dumps({"type": "message", "usage": usage}).encode()
    return ANTHROPIC.usage(MESSAGES, UpstreamResponse(200, {}, body))


def streamed(start: Json, delta_split: Json = None) -> Usage | None:
    """A stream whose `message_start` carries `start` and whose last delta may repeat a split."""
    relay = ANTHROPIC.relay(STREAM)
    delta: dict[str, Json] = {"output_tokens": 5, "cache_creation_input_tokens": WRITTEN}
    if delta_split is not None:
        delta["cache_creation"] = delta_split
    events = [
        ("message_start", {"type": "message_start", "message": {"usage": start}}),
        ("content_block_start", {"type": "content_block_start", "index": 0}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "message_delta",
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": delta},
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    for name, data in events:
        relay.feed(serialise(SseEvent(name, json.dumps(data))))
    relay.close()
    return relay.usage()


def split(five: int, hour: int) -> dict[str, Json]:
    return {"ephemeral_5m_input_tokens": five, "ephemeral_1h_input_tokens": hour}


def with_split(five: int, hour: int, usage: Usage = BASE) -> Usage:
    return Usage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cached_input_tokens=usage.cached_input_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        service_tier=usage.service_tier,
        cache_write_5m_tokens=five,
        cache_write_1h_tokens=hour,
    )


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("parts", [(WRITTEN, 0), (0, WRITTEN), (400, 600), (300, 0)])
def test_m54_anthropic_usage_carries_the_split_by_lifetime(
    parts: tuple[int, int], stream: bool
) -> None:
    usage = anthropic_usage(split(*parts))
    assert (streamed(usage) if stream else plain(usage)) == with_split(*parts)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "garbled",
    [
        "400",
        [400, 600],
        {"ephemeral_5m_input_tokens": "400"},
        {"ephemeral_1h_input_tokens": -1},
        {"ephemeral_1h_input_tokens": True},
        {"ephemeral_1h_input_tokens": 1.5},
        split(WRITTEN, 1),  # more than the writes
    ],
)
def test_m54_a_garbled_split_leaves_every_write_unsplit_and_the_usage_readable(
    garbled: Json, stream: bool
) -> None:
    usage = anthropic_usage(garbled)
    assert (streamed(usage) if stream else plain(usage)) == BASE


@pytest.mark.parametrize("stream", [False, True])
def test_m54_a_missing_or_null_split_is_no_split(stream: bool) -> None:
    for usage in (anthropic_usage(None), anthropic_usage(split(0, 0))):
        assert (streamed(usage) if stream else plain(usage)) == BASE
    nulls = anthropic_usage({"ephemeral_5m_input_tokens": 400, "ephemeral_1h_input_tokens": None})
    assert (streamed(nulls) if stream else plain(nulls)) == with_split(400, 0)


def test_m54_a_stream_whose_split_moves_between_events_reads_as_no_split() -> None:
    """Each count is kept at the most it was: 1-hour writes said to be 5-minute ones later sum
    above the writes, so all of them are priced at the fallback."""
    assert streamed(anthropic_usage(split(0, WRITTEN)), split(WRITTEN, 0)) == BASE
    assert streamed(anthropic_usage(split(0, WRITTEN)), split(0, WRITTEN)) == with_split(0, WRITTEN)
    assert streamed(anthropic_usage(split(0, WRITTEN)), "garbled") == BASE


@pytest.mark.parametrize("version", ["1.95", "1.80"])
def test_m54_a_litellm_answer_carries_the_split_by_lifetime(version: str) -> None:
    usage = read(litellm_usage(version), stream=False)
    assert usage is not None
    assert (usage.cache_write_5m_tokens, usage.cache_write_1h_tokens) == (FIVE_MIN, ONE_HOUR)
    assert usage.cache_write_tokens == FIVE_MIN + ONE_HOUR


@pytest.mark.parametrize("version", ["1.95", "1.80"])
def test_m54_a_litellm_stream_charges_every_write_at_the_fallback(version: str) -> None:
    """LiteLLM 1.113.2 rebuilds a stream's final usage without `iterations` (read in its source,
    `streaming_chunk_builder_utils.py`), so a split it filled in from them cannot be told apart:
    an OpenAI-shaped stream's split is not read, and every write is priced at the fallback."""
    usage = read(litellm_usage(version), stream=True)
    assert usage is not None
    assert usage.unsplit_writes == usage.cache_write_tokens == FIVE_MIN + ONE_HOUR


ITERATIONS: list[Json] = [
    {"type": "message", "input_tokens": 10, "output_tokens": 5},
    {"type": "compaction", "input_tokens": 10, "cache_creation_input_tokens": 600},
]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("where", ["usage", "nested"])
def test_m54_an_anthropic_answer_with_iterations_charges_every_write_at_the_fallback(
    stream: bool, where: str
) -> None:
    """Iterations may write without a split of their own, and LiteLLM counts those as 5-minute
    writes: an answer that reports any, wherever in its usage, is no split."""
    usage = anthropic_usage(split(400, 600))
    if where == "usage":
        usage["iterations"] = ITERATIONS
    else:
        usage["server_tool_use"] = {"detail": {"iterations": ITERATIONS}}
    assert (streamed(usage) if stream else plain(usage)) == BASE


def test_m54_an_anthropic_stream_whose_delta_reports_iterations_is_no_split() -> None:
    """Only the last delta reports iterations: the split `message_start` gave is not read."""
    relay = ANTHROPIC.relay(STREAM)
    start = anthropic_usage(split(400, 600))
    delta: dict[str, Json] = {"output_tokens": 5, "iterations": ITERATIONS}
    events = [
        ("message_start", {"type": "message_start", "message": {"usage": start}}),
        (
            "message_delta",
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": delta},
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    for name, data in events:
        relay.feed(serialise(SseEvent(name, json.dumps(data))))
    relay.close()
    assert relay.usage() == BASE


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("empty", [None, []])
def test_m54_an_empty_or_null_iterations_field_keeps_the_split(stream: bool, empty: Json) -> None:
    usage = anthropic_usage(split(400, 600)) | {"iterations": empty}
    assert (streamed(usage) if stream else plain(usage)) == with_split(400, 600)


@pytest.mark.parametrize("garbled", [ITERATIONS, "compaction", {"n": 2}])
def test_m54_a_litellm_answer_with_iterations_charges_every_write_at_the_fallback(
    garbled: Json,
) -> None:
    """LiteLLM 1.113.2 keeps `iterations` on a plain answer's usage (read in its source,
    `transformation.py` line 3427 and `types/utils.py` lines 2199-2200); its split may then count
    writes of unknown lifetime as 5-minute ones."""
    raw = litellm_usage("1.95") | {"iterations": garbled}
    usage = read(raw, stream=False)
    assert usage is not None
    assert usage.unsplit_writes == usage.cache_write_tokens == FIVE_MIN + ONE_HOUR


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("version", ["1.76", "1.60"])
def test_m54_a_litellm_answer_without_the_split_is_unsplit(version: str, stream: bool) -> None:
    usage = read(litellm_usage(version), stream)
    assert usage is not None and usage.unsplit_writes == usage.cache_write_tokens > 0


def test_m54_litellm_writes_of_another_lifetime_stay_unsplit() -> None:
    """LiteLLM's details also name 30-minute and 12-hour writes: priced at the fallback."""
    raw = litellm_usage("1.95", five_min=100, one_hour=200)
    details = raw["prompt_tokens_details"]
    assert isinstance(details, dict)
    details["cache_creation_token_details"] = split(100, 200) | {"ephemeral_12h_input_tokens": 50}
    usage = read(raw, stream=False)
    assert usage is not None
    assert (usage.cache_write_5m_tokens, usage.cache_write_1h_tokens) == (100, 200)
    assert usage.unsplit_writes == 50


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("garbled", [{"ephemeral_1h_input_tokens": "2"}, "split"])
def test_m54_a_garbled_litellm_split_is_unreadable_as_every_write_counter(
    garbled: Json, stream: bool
) -> None:
    """Unchanged from M-50: a write count in the details that is no count, or details that are
    no object, make the usage unreadable, so the call is charged its hold."""
    raw = litellm_usage("1.95")
    details = raw["prompt_tokens_details"]
    assert isinstance(details, dict)
    details["cache_creation_token_details"] = garbled
    assert read(raw, stream) is None
    assert OpenAIProvider().usage(CleanRequest(shapes.CHAT, "m", {}), _answer(raw)) is None


def _answer(usage: Json) -> UpstreamResponse:
    choice = {
        "index": 0,
        "message": {"role": "assistant", "content": "Hi"},
        "finish_reason": "stop",
    }
    body = {"id": "c", "object": "chat.completion", "choices": [choice], "usage": usage}
    return UpstreamResponse(200, {}, json.dumps(body).encode())
