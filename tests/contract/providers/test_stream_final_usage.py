"""The `StreamRelay.usage()` contract (M-13): only FINAL, end-of-stream usage is reported.

Every streaming adapter gets a stream that carries usage mid-stream and then ends without its final
usage event (a cut, cancel or gateway stop). `usage()` must be None so the pipeline charges the full
hold. The pipeline trusts this contract rather than ignoring usage on every broken ending, because
a stream cut just after its final usage arrived is correctly charged that usage.
"""

import contextlib
import json
from collections.abc import Callable
from dataclasses import replace
from importlib import resources
from typing import Any, cast

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st

from spendgate.core.catalog import PriceEntry, parse
from spendgate.core.cost import Usage, actual_cost
from spendgate.core.outcomes import Least
from spendgate.providers.anthropic import AnthropicProvider
from spendgate.providers.azure_openai import AzureOpenAIProvider
from spendgate.providers.bedrock import Bedrock
from spendgate.providers.final_usage import FinalUsage, lowers, most
from spendgate.providers.google import GoogleProvider
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import CleanRequest, Json, Provider, StreamBroken
from tests.fakes.frames import eventstream_frame

NOW = 1_794_000_000_000  # 2026-11-07


def _sse(payload: object, event: str | None = None) -> bytes:
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(payload)}\n\n".encode()


_CHAT_RUNNING = _sse(
    {
        "choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": None}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
    }
)
_RESPONSES_RUNNING = _sse(
    {
        "type": "response.in_progress",
        "response": {"usage": {"input_tokens": 10, "output_tokens": 1, "total_tokens": 11}},
    },
    "response.in_progress",
)
_ANTHROPIC_START = _sse(
    {"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 1}}},
    "message_start",
)
_GEMINI_RUNNING = _sse(
    {
        "candidates": [{"content": {"role": "model", "parts": [{"text": "x"}]}}],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 1},
    }
)
_BEDROCK_DELTA = eventstream_frame(
    "contentBlockDelta",
    {"contentBlockIndex": 0, "delta": {"text": "x"}, "usage": {"inputTokens": 10}},
)

# (provider, endpoint, a stream that carried usage mid-stream and then stopped)
CASES: dict[str, tuple[Callable[[], Provider], str, bytes]] = {
    "openai_chat": (OpenAIProvider, "/v1/chat/completions", _CHAT_RUNNING),
    "openai_responses": (OpenAIProvider, "/v1/responses", _RESPONSES_RUNNING),
    "azure_openai_chat": (AzureOpenAIProvider, "/v1/chat/completions", _CHAT_RUNNING),
    "azure_openai_responses": (AzureOpenAIProvider, "/v1/responses", _RESPONSES_RUNNING),
    "anthropic": (AnthropicProvider, "/v1/messages", _ANTHROPIC_START),
    "bedrock": (Bedrock, "/v1/chat/completions", _BEDROCK_DELTA),
    "google": (GoogleProvider, "/v1/chat/completions", _GEMINI_RUNNING),
}


@pytest.mark.parametrize("case", list(CASES))
def test_m13_mid_stream_usage_without_the_final_event_is_not_reported(case: str) -> None:
    make, endpoint, wire = CASES[case]
    body: dict[str, Json] = {"stream": True, "stream_options": {"include_usage": True}}
    req = CleanRequest(endpoint, "m", body, stream=True, response_id="r", created=1)
    relay = make().relay(req)
    relay.feed(wire)  # then the stream stops: close() is never called
    assert relay.usage() is None


# --- M-39: what makes a usage the final one -------------------------------------------------------


def _stop(output: int, **counts: int) -> bytes:
    delta = {"stop_reason": "end_turn", "stop_sequence": None}
    usage = {"output_tokens": output, **counts}
    return _sse({"type": "message_delta", "delta": delta, "usage": usage}, "message_delta")


_STOP_ALONE = _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, "message_delta")


def _block(kind: str) -> bytes:
    return _sse({"type": f"content_block_{kind}", "index": 1}, f"content_block_{kind}")


def _open_delta(usage: Json) -> bytes:
    return _sse({"type": "message_delta", "delta": {}, "usage": usage}, "message_delta")


def _chat_end(prompt: int, completion: int, **details: Json) -> bytes:
    usage = {"prompt_tokens": prompt, "completion_tokens": completion, **details}
    return _sse({"choices": [], "usage": usage})


def _responses_end(output: int, kind: str = "response.completed") -> bytes:
    usage = {"input_tokens": 10, "output_tokens": output}
    return _sse({"type": kind, "response": {"usage": usage}}, kind)


def _metadata(output: object, inp: object = 10) -> bytes:
    return eventstream_frame("metadata", {"usage": {"inputTokens": inp, "outputTokens": output}})


_LIST_METADATA = eventstream_frame("metadata", cast(Any, []))  # JSON, but no object
_BEDROCK_STOP = eventstream_frame("messageStop", {"stopReason": "end_turn"})
_REASONED = {"completion_tokens_details": {"reasoning_tokens": 90}}
_WRITTEN = {"prompt_tokens_details": {"cache_write_tokens": 10}}
_UNREADABLE_END = _sse({"choices": [], "usage": {"prompt_tokens": "x", "completion_tokens": 9}})


def _bare(prompt: int, completion: int) -> bytes:
    return _sse({"usage": {"prompt_tokens": prompt, "completion_tokens": completion}})


_CACHED = {"prompt_tokens_details": {"cached_tokens": 9}}

# (adapter, a stream whose last usage may not be the bill's, the most it reported of input and
# output): charged that or the hold, whichever is more
NOT_FINAL: dict[str, tuple[str, bytes, tuple[int, int] | None]] = {
    "anthropic_delta_before_the_stop": (
        "anthropic", _ANTHROPIC_START + _open_delta({"output_tokens": 10}), (10, 10),
    ),
    "anthropic_text_after_the_stop": (
        "anthropic", _ANTHROPIC_START + _stop(10) + _block("delta"), (10, 10),
    ),
    "anthropic_block_after_the_stop": (
        "anthropic", _ANTHROPIC_START + _stop(10) + _block("start"), (10, 10),
    ),
    "anthropic_unnamed_text_after_the_stop": (
        "anthropic",
        _ANTHROPIC_START + _stop(10) + _sse({"type": "content_block_delta", "index": 1}), (10, 10),
    ),
    "anthropic_misnamed_text_after_the_stop": (
        "anthropic",
        _ANTHROPIC_START + _stop(10)
        + _sse({"type": "content_block_delta", "index": 1}, "message"), (10, 10),
    ),
    "anthropic_unnamed_text_start_after_the_stop": (
        "anthropic",
        _ANTHROPIC_START + _stop(10) + _sse({"type": "content_block_start", "index": 1}), (10, 10),
    ),
    "anthropic_unnamed_usage": (
        "anthropic",
        _ANTHROPIC_START + _stop(10)
        + _sse({"type": "message_delta", "usage": {"output_tokens": 900}}), (10, 900),
    ),
    "anthropic_misnamed_usage": (
        "anthropic",
        _ANTHROPIC_START + _stop(10)
        + _sse({"type": "message_delta", "usage": {"output_tokens": 900}}, "message"), (10, 900),
    ),
    "anthropic_named_empty_text_after_the_stop": (
        "anthropic",
        _ANTHROPIC_START + _stop(10) + b"event: content_block_delta\ndata:\n\n", (10, 10),
    ),
    "anthropic_garbage_after_the_stop": (
        "anthropic", _ANTHROPIC_START + _stop(10) + b"data: not json\n\n", (10, 10),
    ),
    "anthropic_garbage_for_a_delta": (
        "anthropic",
        _ANTHROPIC_START + _stop(10) + b"event: message_delta\ndata: not json\n\n" + _stop(10),
        (10, 10),
    ),
    "anthropic_empty_stop_reason": (
        "anthropic",
        _ANTHROPIC_START
        + _sse(
            {"type": "message_delta", "delta": {"stop_reason": ""}, "usage": {"output_tokens": 9}},
            "message_delta",
        ), (10, 9),
    ),
    "anthropic_new_stop_without_a_count": (
        "anthropic", _ANTHROPIC_START + _stop(10) + _block("start") + _STOP_ALONE, (10, 10),
    ),
    "anthropic_new_count_without_a_stop": (
        "anthropic",
        _ANTHROPIC_START + _stop(10) + _block("start") + _open_delta({"output_tokens": 12}),
        (10, 12),
    ),
    "anthropic_stop_reason_null": (
        "anthropic",
        _ANTHROPIC_START
        + _sse(
            {
                "type": "message_delta",
                "delta": {"stop_reason": None},
                "usage": {"output_tokens": 10},
            },
            "message_delta",
        ), (10, 10),
    ),
    "anthropic_output_falls": ("anthropic", _ANTHROPIC_START + _stop(900) + _stop(1), (10, 900)),
    "anthropic_input_falls": (
        "anthropic", _ANTHROPIC_START + _stop(10, input_tokens=1), (10, 10),
    ),
    "anthropic_unreadable_usage": (
        "anthropic", _ANTHROPIC_START + _stop(10) + _open_delta("none"), (10, 10),
    ),
    "anthropic_unreadable_count": (
        "anthropic", _ANTHROPIC_START + _stop(10) + _open_delta({"output_tokens": "x"}), (10, 10),
    ),
    "bedrock_unreadable_later": (
        "bedrock", _BEDROCK_STOP + _metadata(1) + _metadata("x", 9000), (10, 1),
    ),
    "bedrock_unreadable_first": (
        "bedrock", _BEDROCK_STOP + _metadata("x", 9000) + _metadata(1), (10, 1),
    ),
    "bedrock_output_falls": ("bedrock", _BEDROCK_STOP + _metadata(900) + _metadata(1), (10, 900)),
    "bedrock_input_falls": (
        "bedrock", _BEDROCK_STOP + _metadata(9, 900) + _metadata(9, 1), (900, 9),
    ),
    "bedrock_text_after": ("bedrock", _BEDROCK_STOP + _metadata(1) + _BEDROCK_DELTA, (10, 1)),
    "bedrock_falls_after_text": (
        "bedrock", _BEDROCK_STOP + _metadata(900) + _BEDROCK_DELTA + _metadata(1), (10, 900),
    ),
    "bedrock_block_after": (
        "bedrock",
        _BEDROCK_STOP + _metadata(1) + eventstream_frame("contentBlockStart", {"start": {}}),
        (10, 1),
    ),
    "bedrock_message_after": (
        "bedrock",
        _BEDROCK_STOP + _metadata(1) + eventstream_frame("messageStart", {"role": "assistant"}),
        (10, 1),
    ),
    "bedrock_metadata_of_another_shape": (
        "bedrock", _BEDROCK_STOP + _metadata(1) + _LIST_METADATA, (10, 1),
    ),
    "bedrock_unreadable_alone": ("bedrock", _BEDROCK_STOP + _metadata("x"), None),
    "chat_output_falls": ("openai_chat", _chat_end(10, 9000) + _chat_end(10, 1), (10, 9000)),
    "chat_input_falls": ("openai_chat", _chat_end(900, 9) + _chat_end(10, 9), (900, 9)),
    "chat_reasoning_falls": (
        "openai_chat", _chat_end(10, 90, **_REASONED) + _chat_end(10, 90), (10, 180),
    ),
    "chat_cached_falls": (
        "openai_chat", _chat_end(10, 9, **_CACHED) + _chat_end(10, 9), (19, 9),
    ),
    "chat_reasoning_rises": (
        "openai_chat", _chat_end(10, 90) + _chat_end(10, 90, **_REASONED), (10, 180),
    ),
    "chat_cached_rises": (
        "openai_chat", _chat_end(10, 9) + _chat_end(10, 9, **_CACHED), (19, 9),
    ),
    "chat_cache_write_rises_alone": (
        "openai_chat", _chat_end(10, 9) + _chat_end(10, 9, **_WRITTEN), (20, 9),
    ),
    "chat_falls_after_text": (
        "openai_chat", _chat_end(10, 9000) + _CHAT_RUNNING + _chat_end(10, 1), (10, 9000),
    ),
    "chat_text_after": ("openai_chat", _chat_end(10, 9) + _CHAT_RUNNING, (10, 9)),
    "chat_garbage_after": ("openai_chat", _chat_end(10, 9) + b"data: not json\n\n", (10, 9)),
    "chat_unreadable_later": ("openai_chat", _chat_end(10, 9) + _UNREADABLE_END, (10, 9)),
    "chat_unreadable_first": ("openai_chat", _UNREADABLE_END + _chat_end(10, 9), (10, 9)),
    "chat_unreadable_alone": ("openai_chat", _UNREADABLE_END, None),
    "chat_more_without_choices_after": (
        "openai_chat", _chat_end(10, 9) + _bare(10, 900), (10, 900),
    ),
    "chat_more_without_choices_before": (
        "openai_chat", _bare(10, 900) + _chat_end(10, 9), (10, 900),
    ),
    "azure_chat_output_falls": (
        "azure_openai_chat", _chat_end(10, 9000) + _chat_end(10, 1), (10, 9000),
    ),
    "responses_output_falls": (
        "openai_responses", _responses_end(9000) + _responses_end(1), (10, 9000),
    ),
    "responses_text_after": (
        "openai_responses", _responses_end(9) + _sse({"type": "response.output_text.delta"}),
        (10, 9),
    ),
}  # fmt: skip

# (adapter, a stream that ends as documented, possibly told twice): its usage is the charge
FINAL: dict[str, tuple[str, bytes, int]] = {
    # The gateway or the client may stop here: the answer is over, `message_stop` adds no tokens.
    "anthropic_cut_before_message_stop": ("anthropic", _ANTHROPIC_START + _stop(10), 10),
    "anthropic_two_deltas": (
        "anthropic", _ANTHROPIC_START + _open_delta({"output_tokens": 4}) + _stop(10), 10,
    ),
    "anthropic_usage_after_the_stop": (
        "anthropic", _ANTHROPIC_START + _stop(10) + _open_delta({"output_tokens": 12}), 12,
    ),
    "anthropic_counts_repeated": (
        "anthropic", _ANTHROPIC_START + _stop(10, input_tokens=10) + _stop(10), 10,
    ),
    "anthropic_text_then_a_new_stop": (
        "anthropic", _ANTHROPIC_START + _stop(10) + _block("start") + _stop(12), 12,
    ),
    "anthropic_delta_without_usage_after": (
        "anthropic", _ANTHROPIC_START + _stop(10) + _STOP_ALONE, 10,
    ),
    "anthropic_events_without_a_type": (
        "anthropic",
        _sse({"message": {"usage": {"input_tokens": 10}}}, "message_start")
        + _sse(
            {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 10}}, "message_delta",
        ), 10,
    ),
    "anthropic_ping_after": (
        "anthropic", _ANTHROPIC_START + _stop(10) + _sse({"type": "ping"}, "ping"), 10,
    ),
    "anthropic_message_stop_after": (
        "anthropic",
        _ANTHROPIC_START + _stop(10) + _sse({"type": "message_stop"}, "message_stop"), 10,
    ),
    "bedrock_repeated": ("bedrock", _BEDROCK_STOP + _metadata(9) + _metadata(9), 9),
    "bedrock_metadata_without_usage": (
        "bedrock",
        _BEDROCK_STOP + _metadata(9) + eventstream_frame("metadata", {"metrics": {}}), 9,
    ),
    "bedrock_grows": ("bedrock", _BEDROCK_STOP + _metadata(9) + _metadata(12), 12),
    "chat_done_after": ("openai_chat", _chat_end(10, 9) + b"data: [DONE]\n\n", 9),
    "chat_empty_data_after": ("openai_chat", _chat_end(10, 9) + b"data:\n\n", 9),
    "chat_blank_data_after": ("openai_chat", _chat_end(10, 9) + b"data:  \n\n", 9),
    "anthropic_done_after": ("anthropic", _ANTHROPIC_START + _stop(10) + b"data: [DONE]\n\n", 10),
    "anthropic_empty_data_after": ("anthropic", _ANTHROPIC_START + _stop(10) + b"data:\n\n", 10),
    "chat_same_without_choices": ("openai_chat", _bare(10, 4) + _chat_end(10, 9) + _bare(10, 9), 9),
    "chat_repeated": ("openai_chat", _chat_end(10, 9) + _chat_end(10, 9), 9),
    "chat_grows": ("openai_chat", _chat_end(10, 9) + _CHAT_RUNNING + _chat_end(10, 12), 12),
    "responses_repeated": ("openai_responses", _responses_end(9) + _responses_end(9), 9),
}  # fmt: skip


def _read(case: str, wire: bytes, step: int) -> tuple[Usage | None, Least]:
    make, endpoint, _ = CASES[case]
    body: dict[str, Json] = {"stream": True, "stream_options": {"include_usage": True}}
    relay = make().relay(CleanRequest(endpoint, "m", body, stream=True, response_id="r", created=1))
    with contextlib.suppress(StreamBroken):
        for at in range(0, len(wire), step):
            relay.feed(wire[at : at + step])
    return relay.usage(), relay.least()


@pytest.mark.parametrize("step", [1, 1 << 20])
@pytest.mark.parametrize("case", list(NOT_FINAL))
def test_m39_usage_that_may_not_be_the_last_word_is_charged_at_least_the_hold(
    case: str, step: int
) -> None:
    """The answer goes on, a later total is lower, or it cannot be read. What was reported is kept,
    at the most it was, so the charge is never below it."""
    slug, wire, expected = NOT_FINAL[case]
    usage, least = _read(slug, wire, step)
    assert least is Least.HOLD
    assert (None if usage is None else (usage.input_tokens, usage.output_tokens)) == expected


@pytest.mark.parametrize("step", [1, 1 << 20])
@pytest.mark.parametrize("case", list(FINAL))
def test_m39_an_answer_that_ended_is_charged_its_last_usage(case: str, step: int) -> None:
    slug, wire, output = FINAL[case]
    usage, least = _read(slug, wire, step)
    assert usage is not None and (usage.input_tokens, usage.output_tokens) == (10, output)
    assert least is Least.NOTHING


FULL = Usage(
    input_tokens=900,
    cached_input_tokens=100,
    cache_write_tokens=100,
    output_tokens=90,
    reasoning_tokens=40,
    audio_input_tokens=70,
    cached_audio_input_tokens=50,
    audio_output_tokens=60,
)
LOWER: dict[str, dict[str, Any]] = {
    "input": {"input_tokens": 899},
    "input_and_its_cached_share": {"input_tokens": 800, "cached_input_tokens": 0},
    "cached_rises": {"cached_input_tokens": 101},
    "cached_falls": {"cached_input_tokens": 99},
    "reasoning_rises": {"reasoning_tokens": 41},
    "cache_write": {"cache_write_tokens": 99},
    "plain_becomes_written": {"cache_write_tokens": 101},
    "output": {"output_tokens": 89},
    "reasoning": {"reasoning_tokens": 39},
    "audio_in": {"audio_input_tokens": 69},
    "cached_audio_in": {"cached_audio_input_tokens": 49},
    "audio_out": {"audio_output_tokens": 59},
    "one_falls_while_another_rises": {"input_tokens": 899, "output_tokens": 9000},
}


@pytest.mark.parametrize("case", list(LOWER))
def test_m39_a_later_usage_that_lowers_anything_that_costs_is_lower(case: str) -> None:
    assert lowers(FULL, replace(FULL, **LOWER[case]))


def test_m39_a_total_that_falls_is_lower_even_where_its_parts_cannot_show_it() -> None:
    """More cached tokens than input: no priced part moves, but a long-context price may."""
    before = Usage(input_tokens=200, cached_input_tokens=300)
    assert lowers(before, replace(before, input_tokens=100))
    assert lowers(Usage(output_tokens=50, reasoning_tokens=90), Usage(reasoning_tokens=90))


def test_m39_a_later_usage_that_is_equal_or_higher_is_not_lower() -> None:
    assert not lowers(None, FULL)
    assert not lowers(FULL, FULL)
    assert not lowers(FULL, replace(FULL, input_tokens=901, output_tokens=91))


COUNT = st.integers(0, 3000)
USAGE = st.builds(
    lambda plain, cached, written, text, thought, heard, said, heard_again: Usage(
        input_tokens=plain + cached + written,
        output_tokens=text + thought,
        cached_input_tokens=cached,
        cache_write_tokens=written,
        reasoning_tokens=thought,
        audio_input_tokens=heard,
        audio_output_tokens=said,
        cached_audio_input_tokens=heard_again,
    ),
    *[COUNT] * 8,
)
METERS = ("input", "cached_input", "cache_write", "output", "reasoning", "audio_input",
          "audio_output", "cached_audio_input")  # fmt: skip


@given(
    readings=st.lists(st.tuples(st.booleans(), USAGE), min_size=1, max_size=5),
    prices=st.lists(st.integers(0, 40), min_size=8, max_size=8),
    long=st.sampled_from([None, 0, 1500, 4000]),
)
def test_m39_a_doubtful_usage_costs_at_least_each_reading_whatever_the_prices(
    readings: list[tuple[bool, Usage]], prices: list[int], long: int | None
) -> None:
    row: dict[str, Any] = {
        "id": "openai/test",
        "mode": "chat",
        "currency": "USD",
        "effective_from": "2026-01-01",
        "source_url": "https://example.test/pricing",
        "verified": False,
        "meters": {f"{m}_per_mtok": str(p) for m, p in zip(METERS, prices, strict=True)},
        "limits": {"max_output_tokens": 2000},
    }
    if long:
        row["long_context"] = {
            "threshold_input_tokens": long, "input_multiplier": "2", "output_multiplier": "1.5",
        }  # fmt: skip
    entry = PriceEntry(**row)
    final = FinalUsage()
    for is_final, usage in readings:
        (final.take if is_final else final.aside)(usage)
    result = final.result()
    assert (result is None) is not any(is_final for is_final, _ in readings)
    if result is None:
        return
    if not final.doubtful:  # then it is the last one
        assert result == [u for is_final, u in readings if is_final][-1]
    for _, usage in readings:
        assert actual_cost(entry, result) >= actual_cost(entry, usage)


def test_m39_totals_that_only_grow_are_the_last_ones_and_not_the_sum_of_their_parts() -> None:
    final = FinalUsage()
    last = replace(FULL, input_tokens=950, output_tokens=95)  # every part grows or stays
    final.take(FULL)
    final.take(last)
    assert (final.result(), final.doubtful) == (last, False)


def test_m39_a_share_read_as_cached_first_and_then_not_is_doubtful() -> None:
    final = FinalUsage()
    final.take(FULL)
    final.take(replace(FULL, cached_input_tokens=0))
    assert final.doubtful
    # each part at its most: 800 plain (700, then 800), 100 cached and 100 written
    assert final.result() == replace(FULL, input_tokens=1000)


def test_m39_a_later_reading_is_not_trusted_where_a_cached_token_costs_more() -> None:
    """The bundled Bedrock price of nova-2-lite in ca-west-1 lists cached input above full input."""
    text = (resources.files("spendgate.catalog") / "prices.yaml").read_text(encoding="utf-8")
    model = "global.amazon.nova-2-lite-v1:0"
    (row,) = [
        m for m in yaml.safe_load(text)["models"]
        if m["id"] == f"bedrock/{model}" and m.get("regions") == ["ca-west-1"]
    ]  # fmt: skip
    entry = parse([{"catalog_version": 1, "models": [row]}], "0" * 64, ledger_currency="USD")
    price = entry.lookup("bedrock", model, NOW, "ca-west-1")
    cached = {"inputTokens": 0, "outputTokens": 10, "cacheReadInputTokens": 100_000}
    plain = {"inputTokens": 100_000, "outputTokens": 10}
    wire = b"".join(eventstream_frame("metadata", {"usage": u}) for u in (cached, plain))
    usage, least = _read("bedrock", _BEDROCK_STOP + wire, 1 << 20)
    first = Usage(input_tokens=100_000, cached_input_tokens=100_000, output_tokens=10)
    assert least is Least.HOLD
    assert usage is not None and actual_cost(price, usage) >= actual_cost(price, first)


def test_m39_the_most_of_one_reading_is_itself() -> None:
    assert most(None, FULL) == most(FULL, FULL) == FULL
