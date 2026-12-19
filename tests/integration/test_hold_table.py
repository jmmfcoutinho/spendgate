"""M-25 end to end: the hold against `hold_bill`'s yardstick for what each provider was sent.

Every adapter and endpoint it serves, through the gateway with a fake provider: for each place an
output ceiling can come from, streamed or not, the forwarded body is read back, the yardstick is
worked out for it, and the hold must be at least that. A large usage is answered too, and must
settle inside the hold. One kind of request is generated (100 common words, a 4 s clip, one tier
threshold) and the fake answers count what was sent, so this shows which ceilings, meters and tiers
reach the hold, not that a real provider counts the same way.

Regression guards, which pass on 0.6.0 and prove nothing about the fix: the caller-ceiling, the
no-meter-holds and the completeness tests.
"""

import base64
import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import pytest

from spendgate.core.catalog import PROVIDERS, PriceEntry
from spendgate.core.held_meters import HELD_METERS
from spendgate.core.modes import serves
from spendgate.ledger.key_types import KeySpec
from spendgate.pipeline.model import ENDPOINTS
from tests.fakes import FakeUsage, Script
from tests.integration.harness import CHAT, NOW_MS, Stack, async_test, open_stack
from tests.unit.audio_builders import wav
from tests.unit.hold_bill import (
    PICTURE_INPUT_TOKENS,
    PROVIDER_AUDIO_TOKENS_PER_SECOND,
    Sent,
    calculator_tokens,
    most_billed,
)

RESPONSES, MESSAGES = "/v1/responses", "/v1/messages"
EMBEDDINGS, SPEECH = "/v1/embeddings", "/v1/audio/speech"
TRANSCRIPTIONS = "/v1/audio/transcriptions"
IMAGES, IMAGE_EDITS = "/v1/images/generations", "/v1/images/edits"
# GPT Image 2.6's calculator parameters (`core.image_output`); the yardstick works them its own way.
PATCHES = {"low": 16, "medium": 24, "high": 48, "xhigh": 64, "max": 96}
MULTIPLIERS = {"low": "4.2", "medium": "3.3"}
PICTURE = b"\x89PNG\r\n\x1a\n" + bytes(64)  # what an edit's upload must start with
WORDS = 100
TEXT = " ".join(["word"] * WORDS)
SECONDS = Decimal(4)
LIMIT, CALLER, KEY_LOW, KEY_HIGH, DEFAULT = 500, 40, 30, 9_000, 20
VOICE_ID = "21m00Tcm4TlvDq8ikWAM"  # ElevenLabs' documented example voice
CALLER_FIELD = {CHAT: "max_tokens", RESPONSES: "max_output_tokens", MESSAGES: "max_tokens"}
ELSEWHERE = ("max_tokens", "max_completion_tokens", "max_output_tokens")

type Json = Mapping[str, object]


def _nested(outer: str, name: str) -> Callable[[Json], object]:
    def read(body: Json) -> object:
        inner = body[outer]
        assert isinstance(inner, Mapping)
        return inner[name]

    return read


@dataclass(frozen=True)
class Case:
    """One adapter on one endpoint. `read`: where the upstream body carries the ceiling."""

    provider: str
    path: str
    mode: str
    read: Callable[[Json], object] | None = None
    meters: frozenset[str] = frozenset()
    body: Mapping[str, object] = field(default_factory=dict)

    @property
    def alias(self) -> str:
        what = "chars" if "per_1k_characters" in self.meters else self.mode
        return f"t-{self.provider}-{self.path.rsplit('/', 1)[-1]}-{what}".replace("_", "-")

    @property
    def catalog_id(self) -> str:
        return f"{self.provider}/{self.alias}"


MSGS: dict[str, object] = {"messages": [{"role": "user", "content": TEXT}]}
INPUT: dict[str, object] = {"input": TEXT}
SAY: dict[str, object] = {"input": TEXT, "voice": "alloy"}
EDIT: dict[str, object] = {"prompt": TEXT, "size": "1536x1024", "quality": "medium", "n": 2}
CHARS = frozenset({"per_1k_characters"})
UTTERED = HELD_METERS["speech"] - CHARS
# GPT Image prices no text output: `output_per_mtok` loads only beside Gemini's `sizes` (ADR-0066),
# whose hold the unit table covers (tests/unit/test_hold_table.py).
GPT_IMAGE = HELD_METERS["image"] - {"output_per_mtok"}
CASES = [
    Case("openai", CHAT, "chat", lambda b: b["max_completion_tokens"], body=MSGS),
    Case("openai", RESPONSES, "responses", lambda b: b["max_output_tokens"], body=INPUT),
    Case("azure_openai", CHAT, "chat", lambda b: b["max_completion_tokens"], body=MSGS),
    Case("azure_openai", RESPONSES, "responses", lambda b: b["max_output_tokens"], body=INPUT),
    Case("anthropic", MESSAGES, "messages", lambda b: b["max_tokens"], body=MSGS),
    Case("bedrock", CHAT, "messages", _nested("inferenceConfig", "maxTokens"), body=MSGS),
    Case("google", CHAT, "chat", _nested("generationConfig", "maxOutputTokens"), body=MSGS),
    Case("openai", EMBEDDINGS, "embedding", body=INPUT),
    Case("azure_openai", EMBEDDINGS, "embedding", body=INPUT),
    Case("openai", TRANSCRIPTIONS, "transcription", body={"prompt": TEXT}),
    Case("azure_openai", TRANSCRIPTIONS, "transcription", body={"prompt": TEXT}),
    Case("azure_speech", TRANSCRIPTIONS, "transcription"),
    Case("openai", SPEECH, "speech", meters=UTTERED, body=SAY | {"instructions": "calm"}),
    Case("azure_openai", SPEECH, "speech", meters=UTTERED, body=SAY),
    Case("openai", SPEECH, "speech", meters=CHARS, body=SAY),
    Case("azure_openai", SPEECH, "speech", meters=CHARS, body=SAY),
    Case("elevenlabs", SPEECH, "speech", meters=UTTERED, body=SAY | {"voice": VOICE_ID}),
    Case("elevenlabs", SPEECH, "speech", meters=CHARS, body=SAY | {"voice": VOICE_ID}),
    # Size and quality left to the model: held at the largest picture at the dearest quality.
    Case("openai", IMAGES, "image", meters=GPT_IMAGE, body={"prompt": TEXT}),
    Case("openai", IMAGE_EDITS, "image", meters=GPT_IMAGE, body=EDIT),
]
REGION = "eu-west-1"  # the Region-scoped entries price it, at ten times the entry without Regions


def _priced(case: Case) -> dict[str, str]:
    names = sorted(case.meters or HELD_METERS[case.mode])
    return {name: str(1 + 3 * i) for i, name in enumerate(names)}


def _entry(case: Case, *, regional: bool, tier: bool) -> str:
    raw: dict[str, object] = {
        "id": case.catalog_id,
        "mode": case.mode,
        "currency": "USD",
        "effective_from": "2026-11-01",
        "source_url": "https://example.test/pricing",
        "verified": True,
        "meters": _priced(case),
        "price_multiplier": "15" if regional else "1.5",
        "limits": {"max_output_tokens": LIMIT},
    }
    if case.mode == "image":
        raw["limits"] = {"image_output": {"patches": PATCHES, "multipliers": MULTIPLIERS}}
    if regional:
        raw["regions"] = [REGION]
    if tier:
        raw["long_context"] = {
            "threshold_input_tokens": 90,
            "input_multiplier": "2",
            "output_multiplier": "3",
        }
    return f"  - {json.dumps(raw)}\n"


def _models(regional: bool, default: int | None) -> str:
    out = f"defaults: {{max_output_tokens: {default}}}\n" if default else ""
    out += "models:\n"
    for c in CASES:
        d: dict[str, object] = {
            "provider": c.provider,
            "base_url": f"https://{c.alias}.upstream.test",
        }
        if c.provider == "bedrock":
            d |= {"auth": "sigv4", "region": REGION}
        else:
            d["credential"] = "env:OPENAI_KEY"
        if regional:
            d["region"] = REGION
        out += f"  {c.alias}: {json.dumps({'catalog_id': c.catalog_id, 'deployments': [d]})}\n"
    return out


async def _post(s: Stack, case: Case, key: str, extra: Mapping[str, object]) -> int:
    if case.path not in (TRANSCRIPTIONS, IMAGE_EDITS):
        body = dict(case.body) | {"model": case.alias} | dict(extra)
        response = await s.post(case.path, body, key=key)
    else:
        form = {"model": case.alias} | {
            k: str(v) for k, v in (dict(case.body) | dict(extra)).items()
        }
        files = (
            [("image[]", ("a.png", PICTURE, "image/png"))] * 2
            if case.path == IMAGE_EDITS
            else [("file", ("a.wav", wav(float(SECONDS)), "audio/wav"))]
        )
        response = await s.client.post(
            case.path, files=files, data=form, headers={"Authorization": f"Bearer {key}"}
        )
    return response.status_code


def _pictures(case: Case) -> tuple[int, int]:
    """The pictures an image case sends, and the output tokens of those it asks for."""
    if case.mode != "image":
        return 0, 0
    size, quality = str(case.body.get("size", "2880x2880")), case.body.get("quality")
    width, height = (int(edge) for edge in size.split("x"))
    qualities = PATCHES if quality is None else [str(quality)]
    each = max(
        calculator_tokens(PATCHES[q], float(MULTIPLIERS.get(q, "1")), width, height)
        for q in qualities
    )
    count = case.body.get("n", 1)
    assert isinstance(count, int)
    return (2 if case.path == IMAGE_EDITS else 0), count * each


def _forwarded_ceiling(s: Stack, case: Case) -> int | None:
    sent = s.fake.requests[-1]
    if case.read is None:  # no field of this request bounds the output, under any spelling
        assert not any(name.encode() in sent.body for name in ELSEWHERE)
        return None
    value = case.read(sent.json())
    assert isinstance(value, int)
    return value


def _answers(case: Case, ceiling: int | None) -> list[Script]:
    """Answers whose usage is as large as what was sent allows."""
    out = LIMIT if ceiling is None else ceiling
    pictures, made = _pictures(case)
    usage = FakeUsage(
        input_tokens=WORDS,
        output_tokens=made or out,
        audio_seconds=SECONDS,
        characters=len(TEXT),
        image_input_tokens=pictures * PICTURE_INPUT_TOKENS,
    )
    if case.path != TRANSCRIPTIONS or case.provider == "azure_speech":
        return [Script(usage=usage)]
    audio = int(SECONDS) * PROVIDER_AUDIO_TOKENS_PER_SECOND
    tokens: dict[str, object] = {
        "type": "tokens",
        "input_tokens": WORDS + audio,
        "output_tokens": out,
    }
    split = tokens | {"input_token_details": {"audio_tokens": audio, "text_tokens": WORDS}}
    bodies = [json.dumps({"text": "hello", "usage": u}).encode() for u in (tokens, split)]
    return [Script(usage=usage), *(Script(body=body) for body in bodies)]


async def _covered(  # noqa: PLR0913, PLR0917 - one case row
    s: Stack, case: Case, entry: PriceEntry, key: str, extra: Mapping[str, object], cap: int
) -> None:
    """`cap`: the lowest of the key's (or default) ceiling and the entry's limit."""
    asked = [v for k, v in extra.items() if k != "stream"]
    ceiling = min([cap, *(v for v in asked if isinstance(v, int))]) if case.read else None
    for answer in _answers(case, ceiling):
        s.fake.enqueue(answer)
        assert await _post(s, case, key, extra) == 200
        settled = s.observer.settled[-1]
        assert 0 < settled.charged.nano <= settled.hold.nano, (case.alias, extra)
        assert _forwarded_ceiling(s, case) == ceiling, (case.alias, extra)
    pictures, made = _pictures(case)
    sent = Sent(
        ceiling,
        text_tokens=WORDS if case.body else 0,
        characters=len(TEXT),
        audio_seconds=SECONDS if case.mode == "transcription" else Decimal(0),
        pictures=pictures,
        picture_tokens=made,
    )
    held = Decimal(s.observer.settled[-1].hold.nano) / 10**9
    assert held >= most_billed(entry, sent), (case.alias, extra)


@pytest.mark.parametrize(
    ("regional", "tier", "default"),
    [(False, False, None), (False, True, DEFAULT), (True, True, None)],
)
@async_test
async def test_m25_the_hold_covers_what_each_provider_is_sent(
    tmp_path: Path, regional: bool, tier: bool, default: int | None
) -> None:
    entries = "".join(_entry(c, regional=False, tier=tier) for c in CASES)
    if regional:
        entries += "".join(_entry(c, regional=True, tier=tier) for c in CASES)
    async with open_stack(
        tmp_path, models=_models(regional, default), catalog_override=entries, budget="1000000"
    ) as s:
        keys = {s.secret: default or LIMIT}
        for cap in (KEY_LOW, KEY_HIGH):
            spec = KeySpec(s.scope.id, f"k{cap}", max_output_tokens=cap)
            made = await s.keys.create_key(spec, actor="test", now=NOW_MS)
            keys[made.secret] = min(cap, LIMIT)
        for case in CASES:
            entry = s.settings.routes[case.alias].price(s.settings.catalog, NOW_MS)
            assert (entry.regions is not None) == regional
            for key, cap in keys.items():
                for extra in _requests(case):
                    if CALLER in extra.values() and cap < CALLER:
                        calls = s.fake.calls
                        assert await _post(s, case, key, extra) in (400, 413)
                        assert s.fake.calls == calls  # above the cap: nothing is sent
                        continue
                    await _covered(s, case, entry, key, extra, cap)


def _requests(case: Case) -> Iterator[dict[str, object]]:
    name = CALLER_FIELD.get(case.path)
    if name is None:
        yield {}
        return
    for stream in ({}, {"stream": True}):
        for asked in ({}, {name: CALLER}, {name: 5}):
            yield {**stream, **asked}


@async_test
async def test_m25_a_clip_held_as_text_does_not_count_towards_tpm(tmp_path: Path) -> None:
    """Pricing an unsplit clip as text raises the hold of a per-minute entry, not its TPM count."""
    case = Case("openai", TRANSCRIPTIONS, "transcription")
    raw = {
        "id": case.catalog_id,
        "mode": case.mode,
        "currency": "USD",
        "effective_from": "2026-11-01",
        "source_url": "https://example.test/pricing",
        "verified": True,
        "meters": {"audio_input_per_minute": "0.006", "input_per_mtok": "10"},
    }
    route = {
        "catalog_id": case.catalog_id,
        "deployments": [
            {
                "provider": "openai",
                "base_url": "https://a.upstream.test",
                "credential": "env:OPENAI_KEY",
            }
        ],
    }
    models = f"models:\n  {case.alias}: {json.dumps(route)}\n"
    entry = f"  - {json.dumps(raw)}\n"
    async with open_stack(tmp_path, models=models, catalog_override=entry) as s:
        spec = KeySpec(s.scope.id, "tpm", tpm=20_000)
        key = (await s.keys.create_key(spec, actor="test", now=NOW_MS)).secret
        response = await s.client.post(
            case.path,
            files={"file": ("a.wav", wav(600.0, rate=1000), "audio/wav")},
            data={"model": case.alias},
            headers={"Authorization": f"Bearer {key}"},
        )
        assert response.status_code == 200, response.text
        (held,) = s.observer.held
        assert held.hold.nano > 600 * PROVIDER_AUDIO_TOKENS_PER_SECOND * 10_000  # as text tokens


def test_m25_the_cases_cover_every_adapter_endpoint_and_mode() -> None:
    assert {c.provider for c in CASES} == set(PROVIDERS)
    # count_tokens is free at Anthropic: it holds nothing (M-53).
    assert {c.path for c in CASES} == {path for path, e in ENDPOINTS.items() if e.billed}
    assert {c.mode for c in CASES} == set(HELD_METERS)
    assert all(serves(c.mode, ENDPOINTS[c.path].kind) for c in CASES)
    assert len({c.alias for c in CASES}) == len(CASES)


NOT_BOUNDED = [c for c in CASES if c.read is None]


@pytest.mark.parametrize("case", NOT_BOUNDED, ids=lambda c: c.alias)
@pytest.mark.parametrize("name", ELSEWHERE)
@async_test
async def test_m25_a_caller_ceiling_on_an_endpoint_without_one_is_refused_before_upstream(
    tmp_path: Path, case: Case, name: str
) -> None:
    entries = "".join(_entry(c, regional=False, tier=False) for c in CASES)
    async with open_stack(
        tmp_path, models=_models(False, None), catalog_override=entries, budget="1000"
    ) as s:
        assert await _post(s, case, s.secret, {name: 1}) == 400
        s.assert_no_contact()


WAV = base64.b64encode(wav(2.0)).decode()
AUDIO_PART = {"type": "input_audio", "input_audio": {"data": WAV, "format": "wav"}}
BILLED_ELSEWHERE: list[dict[str, object]] = [
    {"modalities": ["text", "audio"]},  # audio output
    {"audio": {"voice": "alloy", "format": "wav"}},
    {"tools": [{"type": "image_generation"}]},  # a generated image, billed per image
    {"tools": [{"type": "web_search"}]},  # billed per call
    {"service_tier": "priority"},  # another price list
    {"n": 2},  # two answers, each up to the ceiling
    {"best_of": 2},
]
TEXT_CASES = [c for c in CASES if c.read is not None]


@pytest.mark.parametrize("case", TEXT_CASES, ids=lambda c: c.alias)
@async_test
async def test_m25_a_request_that_causes_a_bill_no_meter_holds_is_refused_before_upstream(
    tmp_path: Path, case: Case
) -> None:
    """Why the audio input meters of the text modes "cannot occur", and the other extras."""
    entries = "".join(_entry(c, regional=False, tier=False) for c in CASES)
    field_name = "input" if case.path == RESPONSES else "messages"
    parts: dict[str, object] = {field_name: [{"role": "user", "content": [AUDIO_PART]}]}
    async with open_stack(
        tmp_path, models=_models(False, None), catalog_override=entries, budget="1000"
    ) as s:
        for extra in [parts, *BILLED_ELSEWHERE]:
            assert await _post(s, case, s.secret, extra) == 400, extra
        s.assert_no_contact()
