"""M-55 (ADR-0065): image generation in the catalog, the estimate, the cost and the upload parser.

The hold of an image call is its prompt, its reference images at their ceiling and its output at
the catalog's tokens per image (OpenAI: n times the size and quality listed) or at the model's own
output limit (Gemini). A size, quality or model the catalog cannot price is refused before any hold.
"""

from collections.abc import Mapping
from decimal import Decimal
from importlib import resources
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from spendgate.core.catalog import PriceEntry
from spendgate.core.cost import Estimate, Usage, actual_cost, worst_case
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.estimate import DEFAULT_IMAGE_TOKENS, RequestKind, estimate
from spendgate.core.image_estimate import IMAGE_FILES
from spendgate.core.image_sizes import ImageCeilingError, image_ceiling, image_count, per_image
from spendgate.core.media import image_file_type
from spendgate.pipeline.multipart import parse_multipart

PNG = b"\x89PNG\r\n\x1a\n" + bytes(8)
JPEG = b"\xff\xd8\xff\xe0" + bytes(8)
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 "
TABLE = {"1024x1024/low": 200, "1024x1024/high": 7_000, "1536x1024/high": 5_500}


def entry(**changes: object) -> PriceEntry:
    raw: dict[str, Any] = {
        "id": "openai/gpt-image-test",
        "mode": "image",
        "currency": "USD",
        "effective_from": "2026-11-01",
        "source_url": "https://example.test/pricing",
        "verified": True,
        "meters": {
            "input_per_mtok": "5",
            "image_input_per_mtok": "8",
            "image_output_per_mtok": "30",
        },
        "limits": {"image_output_tokens": TABLE},
    }
    return PriceEntry.model_validate(raw | changes)


def gemini(**changes: object) -> PriceEntry:
    meters = {"input_per_mtok": "1.5", "output_per_mtok": "7.5", "image_output_per_mtok": "30"}
    limits = {"max_output_tokens": 65_536, "image_output_tokens": {"1K": 1120, "2K": 1680}}
    return entry(id="google/gemini-image-test", meters=meters, limits=limits, **changes)


def held(e: PriceEntry, body: Mapping[str, object]) -> Estimate:
    result = estimate(RequestKind.IMAGE, body, entry=e)
    assert isinstance(result, Estimate), result
    return result


def refused(e: PriceEntry, body: Mapping[str, object]) -> Refusal:
    result = estimate(RequestKind.IMAGE, body, entry=e)
    assert isinstance(result, Refusal), result
    return result


# --- catalog -----------------------------------------------------------------------------------


def test_m55_an_image_entry_needs_its_prompt_and_image_output_prices() -> None:
    for missing in ("input_per_mtok", "image_output_per_mtok"):
        meters = {"input_per_mtok": "5", "image_output_per_mtok": "30"}
        del meters[missing]
        with pytest.raises(ValidationError, match="image needs"):
            entry(meters=meters)


def test_m55_an_image_entry_prices_no_meter_its_hold_does_not_count() -> None:
    for meter in (
        "cached_input_per_mtok",
        "reasoning_per_mtok",
        "audio_output_per_mtok",
        "per_image",
    ):
        meters = {"input_per_mtok": "5", "image_output_per_mtok": "30", meter: "1"}
        with pytest.raises(ValidationError):
            entry(meters=meters)


def test_m55_text_output_on_an_image_entry_needs_the_models_output_limit() -> None:
    meters = {"input_per_mtok": "5", "output_per_mtok": "10", "image_output_per_mtok": "30"}
    with pytest.raises(ValidationError, match=r"needs limits\.max_output_tokens"):
        entry(meters=meters)
    assert entry(meters=meters, limits={"max_output_tokens": 100}).meters.output_per_mtok


def test_m55_image_meters_and_sizes_belong_to_the_image_mode_only() -> None:
    text = {"mode": "chat", "limits": {"max_output_tokens": 10}}
    with pytest.raises(ValidationError, match="image_output_per_mtok"):
        entry(
            **text,
            meters={"input_per_mtok": "1", "output_per_mtok": "1", "image_output_per_mtok": "1"},
        )
    sizes = {"max_output_tokens": 10, "image_output_tokens": {"1K": 1}}
    with pytest.raises(ValidationError, match="image mode only"):
        entry(mode="chat", meters={"input_per_mtok": "1", "output_per_mtok": "1"}, limits=sizes)


@pytest.mark.parametrize("key", ["auto", "1K/High", "1024X1024", "/high", "1K/"])
def test_m55_a_size_key_is_spelled_as_a_request_spells_it(key: str) -> None:
    with pytest.raises(ValidationError):
        entry(limits={"image_output_tokens": {key: 1}})


# --- the output ceiling ------------------------------------------------------------------------


def test_m55_openai_holds_n_images_at_the_listed_size_and_quality() -> None:
    body: dict[str, object] = {"prompt": "a cat", "size": "1024x1024", "quality": "high", "n": 3}
    assert held(entry(), body).max_output_tokens == 3 * 7_000
    assert held(entry(), body | {"quality": "low", "n": "2"}).max_output_tokens == 400


def test_m55_a_missing_or_auto_quality_holds_the_dearest_listed_for_the_size() -> None:
    for quality in ({}, {"quality": "auto"}):
        body = {"prompt": "a cat", "size": "1024x1024", **quality}
        assert held(entry(), body).max_output_tokens == 7_000


def test_m55_a_missing_or_auto_size_is_refused_without_an_output_limit() -> None:
    for size in ({}, {"size": "auto"}):
        refusal = refused(entry(), {"prompt": "a cat", "quality": "high"} | size)
        assert refusal.code is ErrorCode.INVALID_REQUEST and refusal.param == "size"


def test_m55_an_unpriced_size_or_quality_is_model_not_priced() -> None:
    size = refused(entry(), {"prompt": "x", "size": "2048x2048"})
    quality = refused(entry(), {"prompt": "x", "size": "1024x1024", "quality": "max"})
    assert (size.code, size.param) == (ErrorCode.MODEL_NOT_PRICED, "size")
    assert (quality.code, quality.param) == (ErrorCode.MODEL_NOT_PRICED, "quality")


def test_m55_an_entry_without_sizes_or_limit_refuses_every_call() -> None:
    refusal = refused(entry(limits=None), {"prompt": "x", "size": "1024x1024"})
    assert refusal.code is ErrorCode.MODEL_NOT_PRICED


@pytest.mark.parametrize("n", [0, 11, -1, True, 1.5, "eleven", "011", "1 "])
def test_m55_n_is_an_integer_from_1_to_10(n: object) -> None:
    with pytest.raises(ImageCeilingError):
        image_count(n)


def test_m55_gemini_holds_the_models_output_limit_whatever_the_size() -> None:
    for size in ({}, {"size": "1K"}, {"size": "2K"}):
        assert held(gemini(), {"prompt": "a cat"} | size).max_output_tokens == 65_536
    refusal = refused(gemini(), {"prompt": "a cat", "size": "4K"})
    assert (refusal.code, refusal.param) == (ErrorCode.MODEL_NOT_PRICED, "size")


def test_m55_gemini_output_is_held_at_the_image_price_its_dearest_output_meter() -> None:
    hold = worst_case(gemini(), held(gemini(), {"prompt": "a cat", "size": "2K"}))
    assert hold.nano >= 65_536 * 30 * 1_000


def test_m55_per_image_reads_plain_sizes_and_sizes_with_qualities() -> None:
    assert per_image({"2K": 5}, "2K", "auto") == 5
    assert per_image(TABLE, "1536x1024", "high") == 5_500
    with pytest.raises(ImageCeilingError, match="quality high"):
        per_image({"2K": 5}, "2K", "high")
    assert image_ceiling({"size": "2K"}, {"2K": 5}, None) == 5


# --- the hold ----------------------------------------------------------------------------------


def test_m55_reference_images_are_held_at_their_ceiling_at_the_image_input_price() -> None:
    body: dict[str, object] = {"prompt": "a cat", "size": "1024x1024", IMAGE_FILES: (PNG, PNG)}
    plain = held(entry(), {"prompt": "a cat", "size": "1024x1024"})
    est = held(entry(), body)
    assert est.image_input_tokens == 2 * DEFAULT_IMAGE_TOKENS
    assert est.input_tokens == plain.input_tokens  # the text is held once, at the text price
    cost = Decimal(worst_case(entry(), est).nano) / 10**9
    expected = Decimal(plain.input_tokens * 5 + 2 * DEFAULT_IMAGE_TOKENS * 8 + 7_000 * 30)
    assert cost == expected / 1_000_000


def test_m55_without_an_image_input_price_references_are_held_as_input() -> None:
    est = held(gemini(), {"prompt": "a cat", IMAGE_FILES: (PNG,)})
    assert est.image_input_tokens == 0 and est.input_tokens > DEFAULT_IMAGE_TOKENS


def test_m55_a_prompt_is_required() -> None:
    assert refused(entry(), {"size": "1024x1024"}).param == "prompt"


# --- the cost ----------------------------------------------------------------------------------


def test_m55_usage_is_priced_text_and_image_apart() -> None:
    usage = Usage(input_tokens=100, image_input_tokens=1_000, image_output_tokens=4_000)
    assert actual_cost(entry(), usage).nano == (100 * 5 + 1_000 * 8 + 4_000 * 30) * 1_000
    assert usage.tokens == 5_100
    mixed = Usage(
        input_tokens=10, output_tokens=200, reasoning_tokens=150, image_output_tokens=1680
    )
    assert actual_cost(gemini(), mixed).nano == (15 + 200 * 75 // 10 + 1680 * 30) * 1_000


# --- the bundled catalog -----------------------------------------------------------------------


def bundled(model_id: str) -> dict[str, Any]:
    doc = yaml.safe_load((resources.files("spendgate.catalog") / "prices.yaml").read_text())
    (found,) = [e for e in doc["models"] if e["id"] == model_id]
    return dict(found)


@pytest.mark.parametrize(
    ("model", "per_size"),
    [
        ("google/gemini-nano-banana-3", {"1K": "0.0336", "2K": "0.0504", "4K": "0.113"}),
        (
            "google/gemini-3.1-flash-image",
            {"512": "0.045", "1K": "0.067", "2K": "0.101", "4K": "0.151"},
        ),
        ("google/gemini-3-pro-image", {"1K": "0.134", "2K": "0.134", "4K": "0.24"}),
    ],
)
def test_m55_gemini_tokens_per_image_match_the_pages_price_per_image(
    model: str, per_size: dict[str, str]
) -> None:
    """The pages give both; the tokens times the image price round to the price per image."""
    e = bundled(model)
    price = Decimal(e["meters"]["image_output_per_mtok"])
    tokens = e["limits"]["image_output_tokens"]
    assert set(tokens) == set(per_size)
    for size, usd in per_size.items():
        cost = Decimal(tokens[size]) * price / 1_000_000
        assert abs(cost - Decimal(usd)) < Decimal("0.001"), (model, size)


def test_m55_gpt_image_2_tokens_cover_the_guides_price_per_image() -> None:
    """Historical output costs (USD per image, 3 decimals): each listed count, at 30 per 1M, is at
    least the price and at most the half-cent of rounding, plus one token, above it."""
    table = {"low": ("0.006", "0.005"), "medium": ("0.053", "0.041"), "high": ("0.211", "0.165")}
    tokens = bundled("openai/gpt-image-2")["limits"]["image_output_tokens"]
    for quality, (square, other) in table.items():
        for size, usd in (("1024x1024", square), ("1024x1536", other), ("1536x1024", other)):
            cost = Decimal(tokens[f"{size}/{quality}"]) * 30 / 1_000_000
            assert Decimal(usd) <= cost <= Decimal(usd) + Decimal("0.00053"), (size, quality)


@pytest.mark.parametrize(
    "model",
    [
        "gpt-image-2.5-sunburst",
        "gpt-image-2.5-flare",
        "gpt-image-2.6-sunburst",
        "gpt-image-2.6-flare",
    ],
)
def test_m55_gpt_image_models_without_published_sizes_list_none(model: str) -> None:
    e = bundled(f"openai/{model}")
    assert e["meters"] == {
        "input_per_mtok": "5",
        "image_input_per_mtok": "8",
        "image_output_per_mtok": "30",
    }
    assert "limits" not in e  # refused until an override lists tokens per size (ADR-0065)


# --- uploads -----------------------------------------------------------------------------------


def test_image_file_type_reads_the_signature_only() -> None:
    assert [image_file_type(b) for b in (PNG, JPEG, WEBP)] == [
        "image/png",
        "image/jpeg",
        "image/webp",
    ]
    assert image_file_type(b"GIF89a") is None and image_file_type(b"RIFF1234WAVE") is None


def test_m55_repeated_image_files_are_kept_in_order() -> None:
    boundary = "b0undary"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="prompt"\r\n\r\nedit\r\n'.encode(),
        *(
            f'--{boundary}\r\nContent-Disposition: form-data; name="image[]"; filename="{i}.png"'
            f"\r\nContent-Type: image/png\r\n\r\n".encode()
            + data
            + b"\r\n"
            for i, data in enumerate((PNG, JPEG))
        ),
        f"--{boundary}--\r\n".encode(),
    ]
    parsed = parse_multipart(f"multipart/form-data; boundary={boundary}", b"".join(parts))
    assert not isinstance(parsed, Refusal)
    fields, files = parsed
    assert fields == {"prompt": "edit"}
    assert list(files.items()) == [("image[0]", PNG), ("image[1]", JPEG)]
