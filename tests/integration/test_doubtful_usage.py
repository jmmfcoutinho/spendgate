"""A reading that cannot be trusted costs the larger of the hold and what was reported (M-39, M-40).

Dropping it would charge the hold alone, which a host that reports more than the hold (a hidden
prompt, an estimate that was beaten) could stay under on every call.
"""

from pathlib import Path

import pytest

from spendgate.core.cost import Usage, actual_cost
from spendgate.core.outcomes import Outcome
from tests.fakes import Script
from tests.fakes.frames import eventstream_frame
from tests.integration.harness import CHAT, MESSAGES_PATH, Stack, async_test, open_stack
from tests.integration.stream_rig import sse
from tests.integration.test_rejected_calls_cost import (
    MODELS,
    MSG,
    VOICE,
    entry_of,
    held,
    reply,
    stack,
)
from tests.unit.audio_builders import wav

HOLD, REPORTED = 58_400, 100_225_000  # nano-USD: the hold of "hi", and 200,000 in and 90 out


def event(kind: str, **fields: object) -> bytes:
    return sse({"type": kind, **fields}, kind)


def start(**counts: int) -> bytes:
    usage = {"input_tokens": 200_000, "output_tokens": 1, **counts}
    return event("message_start", message={"usage": usage})


def delta(stop: object = "end_turn", **counts: object) -> bytes:
    return event(
        "message_delta", delta={"stop_reason": stop}, usage={"output_tokens": 90, **counts}
    )


TEXT = event("content_block_delta", index=0, delta={"type": "text_delta", "text": "x"})
DOUBTFUL: dict[str, bytes] = {
    "input_falls": start() + delta(input_tokens=199_999),
    "no_stop_reason": start() + event("message_delta", delta={}, usage={"output_tokens": 90}),
    "text_after_the_stop": start() + delta() + TEXT,
    "output_falls": start() + delta() + delta(output_tokens=1),
    "unreadable_later": start() + delta() + delta(output_tokens="x"),
    "usage_is_no_object": start() + delta() + event("message_delta", delta={}, usage="x"),
}


async def streamed(s: Stack, path: str, model: str, body: bytes, kind: str) -> int:
    s.fake.enqueue(Script(status=200, body=body, headers=(("content-type", kind),)))
    sent: dict[str, object] = {"model": model, "messages": MSG, "max_tokens": 100, "stream": True}
    assert (await s.post(path, sent)).status_code == 200
    (row,) = await s.ledger.get_calls(s.observer.settled[-1].request_id)
    assert row.charged_nano == (await s.totals())[0]
    return row.charged_nano


def price(s: Stack, alias: str, usage: Usage) -> int:
    return s.settings.catalog.in_ledger(actual_cost(entry_of(s, alias), usage)).nano


@async_test
async def test_m39_a_stream_as_documented_is_charged_what_it_reports(tmp_path: Path) -> None:
    async with stack(tmp_path) as s:
        body = start() + delta()
        assert await streamed(s, MESSAGES_PATH, "haiku-elsewhere", body, SSE) == REPORTED
        assert held(s) == HOLD


SSE = "text/event-stream"


@pytest.mark.parametrize("case", DOUBTFUL)
@async_test
async def test_m39_a_doubtful_stream_is_charged_the_usage_it_reported_above_the_hold(
    tmp_path: Path, case: str
) -> None:
    async with stack(tmp_path) as s:
        charged = await streamed(s, MESSAGES_PATH, "haiku-elsewhere", DOUBTFUL[case], SSE)
        assert (held(s), charged) == (HOLD, REPORTED)


@pytest.mark.parametrize("case", ["input_falls", "no_stop_reason", "text_after_the_stop"])
@async_test
async def test_m39_a_doubtful_stream_is_charged_the_hold_where_it_reported_less(
    tmp_path: Path, case: str
) -> None:
    small = DOUBTFUL[case].replace(b"200000", b"20").replace(b"199999", b"19")
    async with stack(tmp_path) as s:
        charged = await streamed(s, MESSAGES_PATH, "haiku-elsewhere", small, SSE)
        assert charged == held(s) == HOLD
        assert s.observer.settled[-1].outcome is Outcome.OK


def chat_end(prompt: int, completion: int) -> bytes:
    usage = {"prompt_tokens": prompt, "completion_tokens": completion}
    return sse({"choices": [], "usage": usage, "service_tier": "default"})  # M-46


CHAT_TEXT = sse({"choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": None}]})
CHAT_DOUBTFUL: dict[str, bytes] = {
    "falls": chat_end(1_000_000, 500_000) + chat_end(999_999, 500_000),
    "text_after": chat_end(1_000_000, 500_000) + CHAT_TEXT,
    "unreadable_later": chat_end(1_000_000, 500_000)
    + sse({"choices": [], "usage": {"prompt_tokens": "x"}}),
    "unreadable_first": sse({"choices": [], "usage": {"prompt_tokens": "x"}})
    + chat_end(1_000_000, 500_000),
    "garbage_after": chat_end(1_000_000, 500_000) + b"data: not json\n\n",
}


@pytest.mark.parametrize("model", ["alpha", "az"])
@pytest.mark.parametrize("case", CHAT_DOUBTFUL)
@async_test
async def test_m39_a_doubtful_chat_stream_is_charged_the_usage_it_reported_above_the_hold(
    tmp_path: Path, model: str, case: str
) -> None:
    async with stack(tmp_path, budget="100") as s:
        charged = await streamed(s, CHAT, model, CHAT_DOUBTFUL[case] + b"data: [DONE]\n\n", SSE)
        usage = Usage(input_tokens=1_000_000, output_tokens=500_000)
        assert charged == price(s, model, usage) > held(s)


def metadata(inp: object, out: object) -> bytes:
    return eventstream_frame("metadata", {"usage": {"inputTokens": inp, "outputTokens": out}})


STOP = eventstream_frame("messageStop", {"stopReason": "end_turn"})
BEDROCK_TEXT = eventstream_frame(
    "contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "x"}}
)
BEDROCK_DOUBTFUL: dict[str, bytes] = {
    "falls": STOP + metadata(200_000, 90) + metadata(199_999, 90),
    "text_after": STOP + metadata(200_000, 90) + BEDROCK_TEXT,
    "unreadable_later": STOP + metadata(200_000, 90) + metadata("x", 1),
}


@pytest.mark.parametrize("case", BEDROCK_DOUBTFUL)
@async_test
async def test_m39_a_doubtful_bedrock_stream_is_charged_the_usage_it_reported_above_the_hold(
    tmp_path: Path, case: str
) -> None:
    async with stack(tmp_path) as s:
        kind = "application/vnd.amazon.eventstream"
        charged = await streamed(s, CHAT, "bedrock-haiku", BEDROCK_DOUBTFUL[case], kind)
        usage = Usage(input_tokens=200_000, output_tokens=90)
        assert charged == price(s, "bedrock-haiku", usage) > held(s)


STT = """\
  - id: azure_openai/stt-test
    mode: transcription
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    meters: {audio_input_per_minute: "0.001", audio_input_per_mtok: "6", input_per_mtok: "2.5",
             output_per_mtok: "10"}
    limits: {max_output_tokens: 2000}
"""
# The share of the input called text and audio, and whether that is believed.
SPLITS: dict[str, tuple[tuple[float, float] | None, bool]] = {
    "split": ((0.04, 0.96), True),
    "some_unexplained": ((0, 0.1), True),
    "absent": (None, False),
    "zero_audio": ((0, 0), False),
    "all_text": ((1, 0), False),
}


@pytest.mark.parametrize("case", SPLITS)
@pytest.mark.parametrize("tokens", [10_000, 100])
@async_test
async def test_m40_an_unsplit_transcription_costs_the_hold_or_all_of_it_as_audio(
    tmp_path: Path, case: str, tokens: int
) -> None:
    shares, believed = SPLITS[case]
    usage: dict[str, object] = {"type": "tokens", "input_tokens": tokens, "output_tokens": 100}
    text = 0
    if shares:
        text, audio = (int(tokens * share) for share in shares)
        usage["input_token_details"] = {"text_tokens": text, "audio_tokens": audio}
    text = text if believed else 0
    cost = text * 2_500 + (tokens - text) * 6_000 + 100 * 10_000
    models = """\
  stt:
    catalog_id: azure_openai/stt-test
    deployments:
      - {provider: azure_openai, base_url: "https://a.openai.azure.com",
         credential: "env:OPENAI_KEY", model: prod}
"""
    async with open_stack(tmp_path, models=MODELS + models, catalog_override=VOICE + STT) as s:
        s.fake.enqueue(reply(200, {"text": "hi", "usage": usage}))
        answer = await s.client.post(
            "/v1/audio/transcriptions",
            files={"file": ("a.wav", wav(2.0), "audio/wav")},
            data={"model": "stt"},
            headers={"Authorization": f"Bearer {s.secret}"},
        )
        assert answer.status_code == 200
        charged, _ = await s.totals()
        # 2 s of audio and the 2,000-token ceiling: below 10,000 tokens, above 100
        assert (cost > held(s)) is (tokens == 10_000)
        assert charged == (cost if believed else max(cost, held(s)))
