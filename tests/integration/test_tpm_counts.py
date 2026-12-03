"""What a key's `tpm` counts once the answer is in: every token, or the estimate (M-34, T-LED-06).

Admission reserves the worst case. The answer's own count replaces it, so a count that leaves out
audio, or an answer that counts no tokens at all (speech and minute-billed audio are billed by
other units), would give the key back tokens it used.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from spendgate.core.cost import Usage
from spendgate.core.limits import InMemoryLimitStore, used
from tests.integration.harness import MODELS, Stack, async_test, open_stack
from tests.unit.audio_builders import wav

TPM = 100_000
ENTRIES = """\
  - id: openai/transcribe-tokens
    mode: transcription
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    limits: {max_output_tokens: 2000}
    meters: {input_per_mtok: "1", output_per_mtok: "5", audio_input_per_mtok: "3"}
  - id: openai/tts-tokens
    mode: speech
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    limits: {max_output_tokens: 500}
    meters: {audio_output_per_mtok: "12"}  # token-billed speech (M-26)
  - id: openai/chat-audio
    mode: chat
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    limits: {max_output_tokens: 4000}
    meters: {input_per_mtok: "1", output_per_mtok: "5", audio_input_per_mtok: "3",
      audio_output_per_mtok: "12"}
"""
ROUTES = MODELS + "".join(
    f"""\
  {name}:
    catalog_id: openai/{name}
    deployments: [{{provider: openai, base_url: "https://a.upstream.test"}}]
"""
    for name in ("transcribe-tokens", "tts-tokens", "chat-audio")
)
SPLIT = {
    "type": "tokens", "input_tokens": 19_250, "output_tokens": 30, "total_tokens": 19_280,
    "input_token_details": {"text_tokens": 50, "audio_tokens": 19_200},
}  # fmt: skip
CHAT_AUDIO = {
    "prompt_tokens": 120, "completion_tokens": 900, "total_tokens": 1020,
    "prompt_tokens_details": {"audio_tokens": 100},
    "completion_tokens_details": {"audio_tokens": 800},
}  # fmt: skip


class Answer(httpx.AsyncBaseTransport):
    """One canned provider answer."""

    def __init__(self, usage: dict[str, object] | None, text: dict[str, object]) -> None:
        self.body = text | ({"usage": usage} if usage else {})

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        return httpx.Response(200, json=self.body, request=request)


@asynccontextmanager
async def stack(
    tmp_path: Path, usage: dict[str, object] | None, **text: object
) -> AsyncIterator[Stack]:
    async with httpx.AsyncClient(transport=Answer(usage, text)) as sender, open_stack(
        tmp_path, models=ROUTES, catalog_override=ENTRIES, tpm=TPM, budget="1000",
        pipeline_kwargs={"sender": sender},
    ) as s:  # fmt: skip
        yield s


def counted(s: Stack) -> int:
    """Tokens the key's window counts now."""
    store = s.pipeline._limits
    assert isinstance(store, InMemoryLimitStore)
    (state,) = (st for name, st in store._states.items() if name.startswith("tpm:"))
    return used(state)


async def transcribe(s: Stack, model: str) -> httpx.Response:
    return await s.client.post(
        "/v1/audio/transcriptions",
        files={"file": ("a.wav", wav(2.0), "audio/wav")},
        data={"model": model},
        headers={"Authorization": f"Bearer {s.secret}"},
    )


@async_test
async def test_t_led_06_m34_tpm_counts_the_audio_tokens_of_a_transcription(tmp_path: Path) -> None:
    async with stack(tmp_path, SPLIT, text="hello") as s:
        assert (await transcribe(s, "transcribe-tokens")).status_code == 200
        assert s.observer.settled[0].usage == Usage(50, 30, audio_input_tokens=19_200)
        assert counted(s) == 19_280


@async_test
async def test_t_led_06_m34_tpm_counts_the_audio_tokens_of_a_chat_answer(tmp_path: Path) -> None:
    choices = [{"index": 0, "message": {"role": "assistant", "content": "x"}}]
    async with stack(tmp_path, CHAT_AUDIO, choices=choices) as s:
        assert (await s.chat("chat-audio")).status_code == 200
        assert counted(s) == 120 + 900


@async_test
async def test_t_led_06_m34_tpm_counts_what_a_text_answer_reports(tmp_path: Path) -> None:
    async with open_stack(tmp_path, tpm=TPM) as s:
        assert (await s.chat()).status_code == 200
        usage = s.observer.settled[0].usage
        assert usage is not None
        assert counted(s) == usage.input_tokens + usage.output_tokens > 0


@async_test
async def test_t_led_06_m34_speech_that_reports_no_tokens_keeps_its_estimate(
    tmp_path: Path,
) -> None:
    """500 tokens held of a `tpm` of 600: the second call in the window does not fit."""
    async with open_stack(tmp_path, models=ROUTES, catalog_override=ENTRIES, tpm=600) as s:
        body: dict[str, object] = {"model": "tts-tokens", "input": "hello", "voice": "alloy"}
        assert (await s.post("/v1/audio/speech", body)).status_code == 200
        settled = s.observer.settled[0].usage
        assert settled == Usage(characters=5)
        assert counted(s) == 500
        second = await s.post("/v1/audio/speech", body)
        assert second.status_code == 429
        assert second.json()["error"]["details"]["limit"] == "tpm"
        s.clock.advance(seconds=61)  # the window passed: room again
        assert (await s.post("/v1/audio/speech", body)).status_code == 200


def test_t_led_06_m34_every_token_counter_is_counted_once_and_no_subset_twice() -> None:
    every = Usage(
        input_tokens=1,
        output_tokens=20,
        audio_input_tokens=300,
        cached_audio_input_tokens=4_000,
        audio_output_tokens=50_000,
        cached_input_tokens=1,  # the next three are subsets of the first two
        cache_write_tokens=1,
        reasoning_tokens=20,
        characters=9,
        images=9,
    )
    assert every.tokens == 54_321
