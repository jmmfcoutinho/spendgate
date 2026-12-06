"""The input part of a hold covers what a prompt of at most the estimate can be billed (M-28).

`steps` prices it as the same estimate without its output, so it takes the same price tier and the
dearest input meter. The proof is against the estimate: text chosen to beat it (M-14) beats this
charge by the same factor, as it beats any charge without usage.
"""

import json
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from importlib import resources
from pathlib import Path

import pytest
import yaml

from spendgate.config import Settings, load
from spendgate.core.catalog import PriceEntry, parse
from spendgate.core.cost import Estimate, Usage, actual_cost, worst_case
from spendgate.core.health import HealthConfig
from spendgate.core.outcomes import Least
from spendgate.core.policy import KeyPolicy
from spendgate.pipeline import steps
from spendgate.pipeline.adapters import build_providers
from spendgate.pipeline.candidates import Router
from spendgate.pipeline.model import CHAT, SPEECH, TRANSCRIPTIONS, Endpoint, Inbound
from spendgate.pipeline.settle import Pricing
from spendgate.pipeline.steps import Context, Prepared
from spendgate.providers.azure_openai import AzureOpenAIProvider
from spendgate.providers.azure_speech import AzureSpeech
from spendgate.providers.port import Json, Provider, UpstreamResponse
from tests.integration.harness import ENV, NOW_MS
from tests.unit.audio_builders import wav

_RAW = resources.files("spendgate").joinpath("catalog/prices.yaml").read_bytes()
_ENTRIES: list[PriceEntry] = []


def azure_text_entries() -> list[PriceEntry]:
    if not _ENTRIES:
        raw = yaml.safe_load(_RAW)
        catalog = parse([raw], "00" * 32, ledger_currency="USD")
        for e in raw["models"]:
            if e["id"].startswith("azure_openai/") and e["mode"] in ("chat", "responses"):
                model, region = e["id"].partition("/")[2], (e.get("regions") or [None])[0]
                since = datetime.fromisoformat(f"{e['effective_from']}T00:00:00+00:00")
                when = max(1_795_000_000_000, int(since.timestamp()) * 1000)  # a newer model too
                _ENTRIES.append(catalog.lookup("azure_openai", model, when, region))
    return _ENTRIES


@pytest.mark.parametrize("output", [0, 1, 128_000])
def test_m28_the_input_part_covers_the_prompt_and_never_passes_the_hold(output: int) -> None:
    entries = azure_text_entries()
    assert any(e.long_context for e in entries)
    for entry in entries:
        edge = entry.long_context.threshold_input_tokens if entry.long_context else 200_000
        for tokens in (0, 1, 999, edge * 4 // 5, edge, edge + 1):
            estimate = Estimate(
                input_tokens=tokens, max_output_tokens=output, input_tokens_bound=tokens
            )
            part = worst_case(entry, replace(estimate, max_output_tokens=0))
            assert part <= worst_case(entry, estimate)
            for bill in (
                Usage(input_tokens=tokens),
                Usage(input_tokens=tokens, cached_input_tokens=tokens),
                Usage(input_tokens=tokens, cache_write_tokens=tokens),
            ):
                assert actual_cost(entry, bill) <= part


# --- the code that prices it -------------------------------------------------------------------

CONFIG = """\
server: {listen: "127.0.0.1:8080", key_pepper: "env:TEST_PEPPER"}
ledger: {currency: USD, backend: {kind: sqlite, path: ./l.db}}
providers:
  azure_openai: {base_url: "https://a.openai.azure.com", credential: "env:OPENAI_KEY"}
models:
  az: {catalog_id: azure_openai/global.gpt-6.2-astra,
       deployments: [{provider: azure_openai, model: prod}]}
"""
MODEL = "global.gpt-6.2-astra"


def priced(settings: Settings, text: str, ceiling: int) -> Pricing:
    """What `steps` holds for a prompt, through its own code (`prepare`, so `_price`)."""
    body: dict[str, Json] = {
        "model": "az",
        "max_tokens": ceiling,
        "messages": [{"role": "user", "content": text}],
    }
    sent = len(json.dumps(body).encode())  # what the client wrote; the sent body may not outgrow it
    context = Context(
        settings, {"azure_openai": AzureOpenAIProvider()}, Inbound(CHAT, {}, body, {}, sent),
        KeyPolicy("k", "s"), "sg_req_x", NOW_MS,
    )  # fmt: skip
    made = steps.prepare(context)
    assert isinstance(made, Prepared)
    return made.pricing


@pytest.mark.parametrize("words", [1, 2_000, 70_000])
def test_m28_steps_prices_the_input_part_as_the_hold_without_its_output(
    tmp_path: Path, words: int
) -> None:
    """Against the holds themselves: the hold is linear in the ceiling, so two of them give what it
    would be with no output. 70,000 words are over the long-context threshold by their bytes alone,
    so a part priced at the short tier, or on fewer tokens, does not match."""
    (tmp_path / "s.yaml").write_text(CONFIG)
    settings = load(tmp_path / "s.yaml", env=ENV)
    text = "word " * words
    one, two = priced(settings, text, 1_000), priced(settings, text, 2_000)
    assert one.worst_input is not None and one.worst_input == two.worst_input
    expected = one.worst.nano - (two.worst.nano - one.worst.nano)
    assert abs(one.worst_input.nano - expected) <= 2  # each hold is rounded up to a nano
    entry = one.entry
    assert entry.long_context is not None
    real = Usage(input_tokens=words + 10)  # about one token a word
    assert settings.catalog.in_ledger(actual_cost(entry, real)) <= one.worst_input
    if words == 70_000:
        plain = actual_cost(entry, Usage(input_tokens=words))
        assert one.worst_input.nano > 1.5 * plain.nano  # the long tier


def _tokens(meters: dict[str, object]) -> bool:
    return any(name.endswith("_per_mtok") for name in meters)


def untokened_entries() -> list[PriceEntry]:
    """The bundled entries billed by characters or audio time."""
    raw = yaml.safe_load(_RAW)
    catalog = parse([raw], "00" * 32, ledger_currency="USD")
    found = []
    for e in raw["models"]:
        if e["mode"] in ("speech", "transcription") and not _tokens(e["meters"]):
            provider, _, model = e["id"].partition("/")
            region = (e.get("regions") or [None])[0]
            found.append(catalog.lookup(provider, model, 1_797_000_000_000, region))
    return found


def test_m28_a_meter_without_an_output_side_has_the_hold_as_its_input_part() -> None:
    """Characters and audio seconds are sent by the caller; what comes back adds nothing to them."""
    entries = untokened_entries()
    assert {e.provider for e in entries} == {
        "openai",
        "azure_openai",
        "azure_speech",
        "elevenlabs",
    }
    for entry in entries:
        estimate = Estimate(
            characters=4_000 if entry.meters.per_1k_characters is not None else 0,
            audio_seconds=Decimal(61 if entry.meters.audio_input_per_minute is not None else 0),
        )
        whole = worst_case(entry, estimate)
        assert whole.nano > 0
        assert worst_case(entry, replace(estimate, max_output_tokens=0)) == whole
        bill = Usage(characters=estimate.characters, audio_seconds=estimate.audio_seconds)
        assert actual_cost(entry, bill) == whole


SPEECH_CONFIG = """\
server: {listen: "127.0.0.1:8080", key_pepper: "env:TEST_PEPPER"}
ledger: {currency: USD, backend: {kind: sqlite, path: ./l.db}}
providers:
  elevenlabs: {base_url: "https://api.elevenlabs.io", credential: "env:OPENAI_KEY"}
  azure_speech: {base_url: "https://a.cognitiveservices.azure.com", credential: "env:OPENAI_KEY"}
  azure_openai: {base_url: "https://a.openai.azure.com", credential: "env:OPENAI_KEY"}
elevenlabs: {voices: {"21m00Tcm4TlvDq8ikWAM": 1}}
models:
  voice: {catalog_id: elevenlabs/eleven_v4,
          deployments: [{provider: elevenlabs, model: eleven_v4}]}
  scribe: {catalog_id: azure_speech/azure-speech,
           deployments: [{provider: azure_speech, model: azure-speech}]}
  tts: {catalog_id: azure_openai/global.tts,
        deployments: [{provider: azure_openai, model: tts}]}
  audio: {catalog_id: azure_openai/whisper,
          deployments: [{provider: azure_openai, model: whisper}]}
"""
VOICE = "21m00Tcm4TlvDq8ikWAM"
SPOKEN: dict[str, tuple[Endpoint, dict[str, Json], bool]] = {
    "voice": (SPEECH, {"input": "hello there", "voice": VOICE}, False),
    "tts": (SPEECH, {"input": "hello there", "voice": "alloy"}, False),
    "scribe": (TRANSCRIPTIONS, {}, True),
    "audio": (TRANSCRIPTIONS, {}, True),
}


@pytest.mark.parametrize("alias", SPOKEN)
@pytest.mark.parametrize("status", [400, 403, 404, 409, 413, 422])
def test_m28_speech_and_audio_rejections_cost_what_the_caller_sent(
    tmp_path: Path, alias: str, status: int
) -> None:
    """Through the adapters and `steps`: whichever part an adapter names, it is the whole hold."""
    (tmp_path / "s.yaml").write_text(SPEECH_CONFIG)
    settings = load(tmp_path / "s.yaml", env=ENV)
    providers: dict[str, Provider] = {
        "elevenlabs": build_providers(settings)["elevenlabs"], "azure_speech": AzureSpeech(),
        "azure_openai": AzureOpenAIProvider(),
    }  # fmt: skip
    endpoint, fields, upload = SPOKEN[alias]
    files = {"file": wav(seconds=3)} if upload else {}
    inbound = Inbound(endpoint, {}, {"model": alias, **fields}, files)
    made = steps.prepare(
        Context(settings, providers, inbound, KeyPolicy("k", "s"), "sg_req_x", NOW_MS)
    )
    assert isinstance(made, Prepared), made
    assert made.pricing.worst.nano > 0 and made.pricing.worst_input == made.pricing.worst
    target = Router(settings.routes, HealthConfig()).targets(alias)[0].deployment
    body = b'{"error": {"code": "x", "message": "rejected", "type": "invalid_request_error"}}'
    least = made.provider.least(made.request, target, UpstreamResponse(status, {}, body))
    if alias == "scribe" and status == 403:
        assert least is Least.NOTHING  # a refused key
    else:
        assert least is not Least.NOTHING
        assert made.pricing.at_least(least) == made.pricing.worst
