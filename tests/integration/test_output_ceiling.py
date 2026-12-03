"""M-15: every adapter forwards exactly one output ceiling, the one the hold was sized with.

A chat request may name both `max_tokens` and `max_completion_tokens`. The hold takes the smaller;
a provider that honours the larger (OpenAI and Azure OpenAI prefer `max_completion_tokens`) would
otherwise bill output the hold never covered. Each case checks the ceiling in the upstream body
and that the hold equals the hold of a request that names that ceiling alone, so the two agree.
"""

from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from spendgate.ledger.key_types import KeySpec
from tests.integration.harness import CHAT, MESSAGES_PATH, MODELS, NOW_MS, async_test, open_stack
from tests.unit.audio_builders import wav

RESPONSES = "/v1/responses"
AZURE = """\
  azure-luna:
    catalog_id: azure_openai/gpt-6-luna
    deployments:
      - provider: azure_openai
        base_url: "https://azure.upstream.test"
        credential: "env:OPENAI_KEY"
"""
USER = [{"role": "user", "content": "hi"}]

type Reader = Callable[[Mapping[str, object]], object]


def _openai_chat(body: Mapping[str, object]) -> object:
    assert "max_tokens" not in body  # never a second, larger field
    return body["max_completion_tokens"]


def _openai_responses(body: Mapping[str, object]) -> object:
    return body["max_output_tokens"]


def _anthropic(body: Mapping[str, object]) -> object:
    return body["max_tokens"]


def _bedrock(body: Mapping[str, object]) -> object:
    config = body["inferenceConfig"]
    assert isinstance(config, Mapping)
    return config["maxTokens"]


def _google(body: Mapping[str, object]) -> object:
    config = body["generationConfig"]
    assert isinstance(config, Mapping)
    return config["maxOutputTokens"]


# (route, path, the request without a ceiling, where the upstream body carries the ceiling)
ADAPTERS: list[tuple[str, str, dict[str, object], Reader]] = [
    ("alpha", CHAT, {"messages": USER}, _openai_chat),
    ("azure-luna", CHAT, {"messages": USER}, _openai_chat),
    ("bedrock-haiku", CHAT, {"messages": USER}, _bedrock),
    ("gemini", CHAT, {"messages": USER}, _google),
    ("alpha", RESPONSES, {"input": "hi"}, _openai_responses),
    ("azure-luna", RESPONSES, {"input": "hi"}, _openai_responses),
    ("haiku", MESSAGES_PATH, {"messages": USER}, _anthropic),
]
CHAT_CEILINGS: list[tuple[str, dict[str, object], int | None]] = [
    ("none", {}, None),
    ("max_tokens", {"max_tokens": 40}, 40),
    ("max_completion_tokens", {"max_completion_tokens": 40}, 40),
    ("both, larger completion", {"max_tokens": 1, "max_completion_tokens": 30_000}, 1),
    ("both, larger max_tokens", {"max_tokens": 30_000, "max_completion_tokens": 3}, 3),
]  # fmt: skip
FIELD = {CHAT: "max_completion_tokens", RESPONSES: "max_output_tokens", MESSAGES_PATH: "max_tokens"}
CASES = [
    pytest.param(route, path, base, read, extra, want, id=f"{route}{path}: {name}")
    for route, path, base, read in ADAPTERS
    for name, extra, want in (
        CHAT_CEILINGS
        if path == CHAT
        else [("none", {}, None), ("one", {FIELD[path]: 40}, 40)]
    )
]  # fmt: skip


@pytest.mark.parametrize(("route", "path", "base", "read", "extra", "want"), CASES)
def test_m15_the_forwarded_ceiling_equals_the_held_one(  # noqa: PLR0913, PLR0917 - one case row
    tmp_path: Path, route: str, path: str, base: dict[str, object], read: Reader,
    extra: dict[str, object], want: int | None,
) -> None:  # fmt: skip
    _forwarded_equals_held(tmp_path, path, base | {"model": route}, read, extra, want)


@async_test
async def _forwarded_equals_held(  # noqa: PLR0913, PLR0917 - one case row
    tmp_path: Path, path: str, base: dict[str, object], read: Reader,
    extra: dict[str, object], want: int | None,
) -> None:  # fmt: skip
    async with open_stack(tmp_path, models=MODELS + AZURE) as s:
        r = await s.post(path, base | extra)
        assert r.status_code == 200, r.text
        forwarded = read(s.fake.requests[-1].json())
        assert isinstance(forwarded, int)
        if want is not None:
            assert forwarded == want
        # The same request naming only the forwarded ceiling: the same hold, so it held that.
        alone = await s.post(path, base | {FIELD[path]: forwarded})
        assert alone.status_code == 200, alone.text
        assert read(s.fake.requests[-1].json()) == forwarded
        first, second = s.observer.held[-2:]
        assert first.hold == second.hold


AZURE_STT = """\
  azure-stt:
    catalog_id: azure_openai/gpt-4o-transcribe
    deployments:
      - provider: azure_openai
        base_url: "https://azure.upstream.test"
        credential: "env:OPENAI_KEY"
"""
TTS_TOKENS = """\
  - id: openai/tts-tokens-test
    mode: speech
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    meters: {input_per_mtok: "0.6", audio_output_per_mtok: "12"}
    limits: {max_output_tokens: 2000}
"""
TTS_ROUTE = """\
  tts-tokens:
    catalog_id: openai/tts-tokens-test
    deployments: [{provider: openai, base_url: "https://a.upstream.test"}]
"""
UTTERANCE_NANO_USD = 2000 * 12_000  # the 2,000-token ceiling at 12 USD per million audio tokens


@pytest.mark.parametrize("default", [None, 10])
@pytest.mark.parametrize("cap", [None, 10])
@async_test
async def test_m26_token_billed_speech_holds_its_output_ceiling(
    tmp_path: Path, cap: int | None, default: int | None
) -> None:
    """No speech field bounds the audio, so neither the key nor the defaults may lower the hold.

    With neither set this is a regression guard: 0.6.0 held the entry's limit too.
    """
    models = f"defaults: {{max_output_tokens: {default}}}\n" if default else ""
    models += MODELS + TTS_ROUTE
    async with open_stack(tmp_path, models=models, catalog_override=TTS_TOKENS) as s:
        key = s.secret
        if cap is not None:
            spec = KeySpec(s.scope.id, "capped", max_output_tokens=cap)
            key = (await s.keys.create_key(spec, actor="test", now=NOW_MS)).secret
        body: dict[str, object] = {"model": "tts-tokens", "input": "hello", "voice": "alloy"}
        assert (await s.post("/v1/audio/speech", body, key=key)).status_code == 200
        sent = s.fake.requests[-1].json()
        assert not any(name in sent for name in ("max_tokens", "max_output_tokens"))
        (settled,) = s.observer.settled
        assert settled.hold.nano > UTTERANCE_NANO_USD
        assert settled.charged == settled.hold  # the answer is audio without usage


@async_test
async def test_m26_the_output_ceiling_of_speech_counts_towards_tpm(tmp_path: Path) -> None:
    """A key whose `tpm` is below the entry's limit cannot use the model at all."""
    async with open_stack(tmp_path, models=MODELS + TTS_ROUTE, catalog_override=TTS_TOKENS) as s:
        spec = KeySpec(s.scope.id, "capped", max_output_tokens=10, tpm=1000)
        key = (await s.keys.create_key(spec, actor="test", now=NOW_MS)).secret
        body: dict[str, object] = {"model": "tts-tokens", "input": "hello", "voice": "alloy"}
        refused = await s.post("/v1/audio/speech", body, key=key)
        assert refused.status_code == 413
        assert refused.json()["error"]["code"] == "request_too_large"
        s.assert_no_contact()


@async_test
async def test_m26_the_output_ceiling_of_speech_counts_towards_the_per_call_ceiling(
    tmp_path: Path,
) -> None:
    """The key's own `max_output_tokens` no longer brings the call under its per-call ceiling."""
    async with open_stack(tmp_path, models=MODELS + TTS_ROUTE, catalog_override=TTS_TOKENS) as s:
        spec = KeySpec(
            s.scope.id, "capped", max_output_tokens=10, per_call_ceiling_nano=UTTERANCE_NANO_USD
        )
        key = (await s.keys.create_key(spec, actor="test", now=NOW_MS)).secret
        body: dict[str, object] = {"model": "tts-tokens", "input": "hello", "voice": "alloy"}
        refused = await s.post("/v1/audio/speech", body, key=key)
        assert refused.status_code == 413
        assert "per-call ceiling" in refused.json()["error"]["message"]
        s.assert_no_contact()


STT_MINUTE = """\
  - id: openai/stt-test
    mode: transcription
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    meters: {audio_input_per_minute: "0.006", input_per_mtok: "10"}
"""
STT_ROUTE = """\
  stt:
    catalog_id: openai/stt-test
    deployments: [{provider: openai, base_url: "https://a.upstream.test"}]
"""


@async_test
async def test_m25_a_raised_transcription_hold_counts_towards_the_per_call_ceiling(
    tmp_path: Path,
) -> None:
    """Ten minutes are 0.06 USD by the minute and 0.30 USD as unsplit text tokens."""
    async with open_stack(tmp_path, models=MODELS + STT_ROUTE, catalog_override=STT_MINUTE) as s:
        spec = KeySpec(s.scope.id, "capped", per_call_ceiling_nano=100_000_000)
        key = (await s.keys.create_key(spec, actor="test", now=NOW_MS)).secret
        refused = await s.client.post(
            "/v1/audio/transcriptions",
            files={"file": ("a.wav", wav(600.0, rate=1000), "audio/wav")},
            data={"model": "stt"},
            headers={"Authorization": f"Bearer {key}"},
        )
        assert refused.status_code == 413
        assert "per-call ceiling" in refused.json()["error"]["message"]
        s.assert_no_contact()


TRANSCRIPT_NANO_USD = 2000 * 13_200  # the 2,000-token ceiling at 13.2 USD per million output


@async_test
async def test_m19_a_token_billed_transcription_holds_its_output_ceiling(tmp_path: Path) -> None:
    # The bundled entry bills the transcript per token, and no transcription field can bound it.
    async with open_stack(tmp_path, models=MODELS + AZURE_STT) as s:
        await s.client.post(
            "/v1/audio/transcriptions",
            files={"file": ("a.wav", wav(2.0), "audio/wav")},
            data={"model": "azure-stt"},
            headers={"Authorization": f"Bearer {s.secret}"},
        )
        (held,) = s.observer.held
        assert held.hold.nano > TRANSCRIPT_NANO_USD  # the audio alone is under 2,000 nano-USD
