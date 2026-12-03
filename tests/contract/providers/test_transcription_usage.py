"""Token-billed transcription usage: audio and text tokens have their own prices (M-40, M-41).

OpenAI's reference types the split (`input_token_details`) and each of its counters as optional.
"""

import json
from decimal import Decimal
from importlib import resources
from typing import cast

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st

from spendgate.core.catalog import Catalog, PriceEntry, parse
from spendgate.core.cost import Usage, actual_cost
from spendgate.core.outcomes import Least
from spendgate.providers.azure_openai import AzureOpenAIProvider
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.openai_shapes import CHAT, EMBEDDINGS, RESPONSES, TRANSCRIPTIONS
from spendgate.providers.openai_usage import parse_usage
from spendgate.providers.port import (
    AuthMode,
    CleanRequest,
    Deployment,
    Json,
    Provider,
    UpstreamResponse,
)

NOW = 1_794_000_000_000  # 2026-11-07
ADAPTERS: list[Provider] = [OpenAIProvider(), AzureOpenAIProvider()]
NAMES = ["openai", "azure_openai"]


def tokens(
    details: Json, *, inp: int = 10_000, out: int = 100, key: str = "input_token_details"
) -> dict[str, Json]:
    return {"type": "tokens", "input_tokens": inp, "output_tokens": out, key: details}


def read(provider: Provider, usage: Json) -> Usage | None:
    body = json.dumps({"text": "hi", "usage": usage}).encode()
    req = CleanRequest(TRANSCRIPTIONS, "m", {}, files={"file": b"x"})
    return provider.usage(req, UpstreamResponse(200, {}, body))


def least(provider: Provider, usage: Json) -> Least:
    body = json.dumps({"text": "hi", "usage": usage}).encode()
    req = CleanRequest(TRANSCRIPTIONS, "m", {}, files={"file": b"x"})
    slug = provider.name
    target = Deployment(slug, f"https://{slug}.upstream.test", "m", AuthMode.API_KEY, "fake")
    return provider.least(req, target, UpstreamResponse(200, {}, body))


WITHOUT_AUDIO: dict[str, dict[str, Json]] = {
    "absent": {"type": "tokens", "input_tokens": 10_000, "output_tokens": 100},
    "null": tokens(None),
    "empty": tokens({}),
    "text_only": tokens({"text_tokens": 0}),
    "all_text": tokens({"text_tokens": 10_000}),
    "audio_null": tokens({"text_tokens": 0, "audio_tokens": None}),
    "audio_zero": tokens({"audio_tokens": 0}),
    "both_zero": tokens({"text_tokens": 0, "audio_tokens": 0}),
    "audio_zero_rest_text": tokens({"text_tokens": 10_000, "audio_tokens": 0}),
    "cached_only": tokens({"cached_tokens": 0}),
    "other_name": tokens({}, key="input_tokens_details"),
    "one_token": tokens({}, inp=1),
}


@pytest.mark.parametrize("provider", ADAPTERS, ids=NAMES)
@pytest.mark.parametrize("case", list(WITHOUT_AUDIO))
def test_m40_a_transcription_that_does_not_say_what_was_audio_is_all_audio_and_at_least_the_hold(
    provider: Provider, case: str
) -> None:
    """Read as text, 10,000 audio tokens of gpt-4o-transcribe cost 0.026 USD and not 0.061."""
    usage = WITHOUT_AUDIO[case]
    total = cast(int, usage["input_tokens"])
    assert read(provider, usage) == Usage(audio_input_tokens=total, output_tokens=100)
    assert least(provider, usage) is Least.HOLD


@pytest.mark.parametrize("provider", ADAPTERS, ids=NAMES)
@pytest.mark.parametrize("details", ["x", [], 5, {"audio_tokens": -1}, {"audio_tokens": 1.5},
                                     {"audio_tokens": "9"}, {"audio_tokens": 9, "text_tokens": -1},
                                     {"audio_tokens": 9, "text_tokens": True}])  # fmt: skip
def test_m40_a_split_that_is_no_count_is_unreadable(provider: Provider, details: Json) -> None:
    assert read(provider, tokens(details)) is None  # the full hold
    if not isinstance(details, dict):
        assert least(provider, tokens(details)) is Least.HOLD


@pytest.mark.parametrize("provider", ADAPTERS, ids=NAMES)
@pytest.mark.parametrize("endpoint", [RESPONSES, EMBEDDINGS, CHAT])
def test_m40_no_other_answer_is_taken_for_an_unsplit_transcription(
    provider: Provider, endpoint: str
) -> None:
    usage = {"input_tokens": 12, "output_tokens": 3}
    body = json.dumps({"usage": usage, "choices": []}).encode()
    target = Deployment(provider.name, "https://x.upstream.test", "m", credential="fake")
    answer = UpstreamResponse(200, {}, body)
    assert provider.least(CleanRequest(endpoint, "m", {}), target, answer) is Least.NOTHING


@pytest.mark.parametrize("provider", ADAPTERS, ids=NAMES)
@pytest.mark.parametrize(
    ("details", "text", "audio"),
    [
        ({"audio_tokens": 100, "text_tokens": 0}, 0, 10_000),
        ({"audio_tokens": 100}, 0, 10_000),
        ({"audio_tokens": 100, "text_tokens": None}, 0, 10_000),
        ({"audio_tokens": 100, "text_tokens": 400}, 400, 9_600),
        ({"audio_tokens": 9_600, "text_tokens": 400}, 400, 9_600),
        ({"audio_tokens": 9_600, "text_tokens": 9_600}, 400, 9_600),  # more than there is
        ({"audio_tokens": 12_000, "text_tokens": 400}, 0, 12_000),
    ],
)
def test_m40_tokens_that_neither_counter_covers_are_audio(
    provider: Provider, details: Json, text: int, audio: int
) -> None:
    usage = Usage(input_tokens=text, audio_input_tokens=audio, output_tokens=100)
    assert read(provider, tokens(details)) == usage
    assert least(provider, tokens(details)) is Least.NOTHING


@pytest.mark.parametrize("provider", ADAPTERS, ids=NAMES)
def test_m40_no_input_and_a_duration_need_no_split(provider: Provider) -> None:
    for usage in (tokens({}, inp=0), {"type": "duration", "seconds": 4}):
        assert least(provider, cast(Json, usage)) is Least.NOTHING


@pytest.mark.parametrize("provider", ADAPTERS, ids=NAMES)
def test_m40_a_duration_is_read_as_one_whatever_else_it_carries(provider: Provider) -> None:
    usage: Json = {"type": "duration", "seconds": 4, "input_tokens": 10_000}
    assert read(provider, usage) == Usage(audio_seconds=Decimal(4))
    assert least(provider, usage) is Least.NOTHING


@pytest.mark.parametrize("provider", ADAPTERS, ids=NAMES)
def test_m40_a_null_under_one_name_does_not_hide_the_split_under_the_other(
    provider: Provider,
) -> None:
    split: Json = {"text_tokens": 0, "audio_tokens": 10_000}
    usage = tokens(split) | {"input_tokens_details": None}
    assert read(provider, usage) == Usage(audio_input_tokens=10_000, output_tokens=100)
    assert least(provider, usage) is Least.NOTHING


@pytest.mark.parametrize("provider", ADAPTERS, ids=NAMES)
@pytest.mark.parametrize("key", ["input_token_details", "input_tokens_details"])
def test_m40_transcription_usage_with_its_split_is_read(provider: Provider, key: str) -> None:
    split: Json = {"text_tokens": 0, "audio_tokens": 10_000}
    expected = Usage(audio_input_tokens=10_000, output_tokens=100)
    assert read(provider, tokens(split, key=key)) == expected
    prompt: Json = {"text_tokens": 400, "audio_tokens": 9_600}
    expected = Usage(input_tokens=400, audio_input_tokens=9_600, output_tokens=100)
    assert read(provider, tokens(prompt, key=key)) == expected


def test_m40_only_a_transcription_needs_the_split() -> None:
    chat: Json = {"prompt_tokens": 12, "completion_tokens": 3}
    assert parse_usage(chat, CHAT) == Usage(input_tokens=12, output_tokens=3)
    assert parse_usage({"type": "duration", "seconds": 4}, TRANSCRIPTIONS) == Usage(
        audio_seconds=Decimal(4)
    )


def _entry(**meters: str) -> PriceEntry:
    row = {
        "id": "openai/test-transcribe",
        "mode": "transcription",
        "currency": "USD",
        "effective_from": "2026-01-01",
        "source_url": "https://example.test/pricing",
        "verified": False,
        "meters": {"output_per_mtok": "0", **meters},
        "limits": {"max_output_tokens": 2000},
    }
    catalog: Catalog = parse(
        [{"catalog_version": 1, "models": [row]}], "0" * 64, ledger_currency="USD"
    )
    return catalog.lookup("openai", "test-transcribe", NOW)


def _booked(entry: PriceEntry, text: int, audio: int, cached: int) -> int:
    details: Json = {"text_tokens": text, "audio_tokens": audio, "cached_tokens": cached}
    usage = parse_usage(tokens(details, inp=text + audio, out=0), TRANSCRIPTIONS)
    assert usage is not None
    return actual_cost(entry, usage).nano


CACHED_CASES = [
    # (text, cached text, audio, cached audio price; the bill if the 1,000 cached ones were audio)
    (("2.5", "1.25", "6", None), 2_500_000 + 6_000_000),
    (("10", "1", "2", "1"), 10_000_000 + 1_000_000),
]


def _meters(text: str, cached: str, audio: str, cached_audio: str | None) -> dict[str, str]:
    found = {"input_per_mtok": text, "cached_input_per_mtok": cached, "audio_input_per_mtok": audio}
    return found if cached_audio is None else found | {"cached_audio_input_per_mtok": cached_audio}


@pytest.mark.parametrize(("prices", "bill_nano"), CACHED_CASES)
def test_m41_cached_tokens_that_may_be_audio_take_no_text_discount(
    prices: tuple[str, str, str, str | None], bill_nano: int
) -> None:
    """1,000 text and 1,000 audio tokens, 1,000 of them cached: which ones is not reported."""
    assert _booked(_entry(**_meters(*prices)), 1000, 1000, 1000) >= bill_nano


def test_m41_cached_tokens_that_must_be_text_keep_their_discount() -> None:
    entry = _entry(**_meters("2.5", "1.25", "6", None))
    # 1,000 text, 200 audio, 900 cached: at least 700 of the cached ones are text
    assert _booked(entry, 1000, 200, 900) == 300 * 2_500 + 700 * 1_250 + 200 * 6_000
    # without audio every cached token is text
    chat: Json = {
        "prompt_tokens": 1000,
        "completion_tokens": 0,
        "prompt_tokens_details": {"cached_tokens": 900},
    }
    usage = parse_usage(chat, CHAT)
    assert usage is not None and actual_cost(entry, usage).nano == 100 * 2_500 + 900 * 1_250


@given(
    text=st.integers(0, 5000),
    audio=st.integers(1, 5000),  # without any, the split is not believed (M-40)
    data=st.data(),
)
def test_m41_the_booking_is_at_least_the_bill_however_the_cached_tokens_were_split(
    text: int, audio: int, data: st.DataObject
) -> None:
    cached = data.draw(st.integers(0, text + audio))
    prices = [data.draw(st.integers(1, 40)) for _ in range(2)]
    cut = [data.draw(st.integers(0, p)) for p in prices]
    entry = _entry(**_meters(str(prices[0]), str(cut[0]), str(prices[1]), str(cut[1])))
    cached_text = data.draw(st.integers(max(cached - audio, 0), min(cached, text)))
    cached_audio = cached - cached_text
    bill = (text - cached_text) * prices[0] + cached_text * cut[0]
    bill += (audio - cached_audio) * prices[1] + cached_audio * cut[1]
    assert _booked(entry, text, audio, cached) >= bill * 1000  # nano per token


def test_every_bundled_transcription_with_a_text_meter_prices_audio_apart() -> None:
    """What the two rules are for; it also says they cannot matter to a minute-billed entry."""
    text = (resources.files("spendgate.catalog") / "prices.yaml").read_text(encoding="utf-8")
    rows = [m for m in yaml.safe_load(text)["models"] if m["mode"] == "transcription"]
    token_billed = [m for m in rows if "input_per_mtok" in m["meters"]]
    assert token_billed
    for row in token_billed:
        assert Decimal(row["meters"]["audio_input_per_mtok"]) > Decimal(
            row["meters"]["input_per_mtok"]
        )
        assert "cached_input_per_mtok" not in row["meters"]
