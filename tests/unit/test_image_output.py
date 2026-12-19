"""The output tokens of a GPT Image picture, and the hold on them (M-55, ADR-0065)."""

from decimal import ROUND_HALF_UP, Decimal

import pytest

from spendgate.core.catalog import PriceEntry
from spendgate.core.catalog_types import Strict
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.estimate import RequestKind, estimate
from spendgate.core.image_output import (
    LARGEST,
    QUALITIES,
    ImageOutput,
    Quality,
    held_output,
    picture_count,
    tokens,
)

# The calculator's parameters (image generation guide, script GptImageTokenCalculator, read
# 2026-12-18), as the bundled entries carry them.
V2_6 = ImageOutput(
    patches={"low": 16, "medium": 24, "high": 48, "xhigh": 64, "max": 96},
    multipliers={"low": "4.2", "medium": "3.3"},  # type: ignore[dict-item]
)
V2_5 = ImageOutput(patches=dict(V2_6.patches or {}))
V2 = ImageOutput(patches={"low": 16, "medium": 48, "high": 96})
# gpt-image-2's per-image prices in USD (image generation guide, "Calculating costs", read
# 2026-12-18), at 30 USD per 1M output tokens.
PUBLISHED: dict[tuple[str, int, int], str] = {
    ("low", 1024, 1024): "0.006", ("low", 1024, 1536): "0.005", ("low", 1536, 1024): "0.005",
    ("medium", 1024, 1024): "0.053", ("medium", 1024, 1536): "0.041",
    ("medium", 1536, 1024): "0.041",
    ("high", 1024, 1024): "0.211", ("high", 1024, 1536): "0.165", ("high", 1536, 1024): "0.165",
}  # fmt: skip


def _sizes() -> list[tuple[int, int]]:
    """Every size the Images API takes (ADR-0065)."""
    edges = range(16, 3841, 16)
    return [
        (w, h)
        for w in edges
        for h in edges
        if 655_360 <= w * h <= 8_294_400 and max(w, h) <= 3 * min(w, h)
    ]


@pytest.mark.parametrize(("quality", "width", "height"), list(PUBLISHED))
def test_m55_the_rule_gives_gpt_image_2s_published_prices(
    quality: Quality, width: int, height: int
) -> None:
    usd = Decimal(tokens(V2, width, height, quality)) * 30 / 1_000_000
    assert str(usd.quantize(Decimal("0.001"), ROUND_HALF_UP)) == PUBLISHED[quality, width, height]


def test_m55_the_rule_gives_the_tokens_a_real_gpt_image_2_6_call_reported() -> None:
    # gpt-image-2.6-flare, quality low, 1024x1024, 2026-12-18: usage.output_tokens 824.
    assert tokens(V2_6, 1024, 1024, "low") == 824


def test_m55_an_exact_half_is_rounded_up_so_the_hold_covers_either_reading() -> None:
    # 16 patches x 672 / 1024 is 10.5. gpt-image-2.6-flare at low, 672x1024, billed 454 output
    # tokens on 2026-12-18 (half to even); rounding the half up gives 500, at or above both.
    assert tokens(V2_6, 672, 1024, "low") == 500
    assert tokens(V2_5, 1040, 2560, "low") == 131


@pytest.mark.parametrize("spec", [V2_6, V2_5, V2], ids=["2.6", "2.5", "2"])
def test_m55_no_size_holds_more_tokens_than_the_largest(spec: ImageOutput) -> None:
    for quality in spec.patches or {}:
        held = tokens(spec, *LARGEST, quality)
        assert all(tokens(spec, w, h, quality) <= held for w, h in _sizes()), quality


def _held(body: dict[str, object], spec: ImageOutput | None = V2_6) -> int | Refusal:
    return held_output(spec, body, "openai/gpt-image-test", 25)


def test_m55_a_named_size_and_quality_is_held_at_its_count_plus_the_margin() -> None:
    assert _held({"size": "1024x1024", "quality": "low"}) == 1030  # 824 * 1.25
    assert _held({"size": "1024x1024", "quality": "low", "n": 3}) == 3 * 1030


def test_m55_a_size_or_quality_left_to_the_model_is_held_at_the_dearest() -> None:
    dearest = max(tokens(V2_6, *LARGEST, q) for q in V2_6.patches or {})
    assert _held({}) == _held({"size": "auto", "quality": "auto"}) == -(-dearest * 125 // 100)
    for quality in V2_6.patches or {}:
        assert _held({"quality": quality}) == -(-tokens(V2_6, *LARGEST, quality) * 125 // 100)


@pytest.mark.parametrize(
    "size", ["1024", "1024x", "x1024", "1000x1000", "640x640", "3856x16", "3840x1024", 1024, None]
)
def test_m55_a_size_the_api_refuses_is_refused_before_the_hold(size: object) -> None:
    held = _held({"size": size})
    if size is None:
        assert isinstance(held, int)  # absent: left to the model
        return
    assert isinstance(held, Refusal)
    assert (held.code, held.param) == (ErrorCode.INVALID_REQUEST, "size")


def test_m55_a_quality_the_entry_does_not_price_is_refused() -> None:
    held = _held({"quality": "xhigh"}, V2)
    assert isinstance(held, Refusal)
    assert (held.code, held.param) == (ErrorCode.MODEL_NOT_PRICED, "quality")
    unknown = _held({"quality": "ultra"})
    assert isinstance(unknown, Refusal)
    assert unknown.code is ErrorCode.INVALID_REQUEST


def test_m55_an_entry_without_image_output_is_not_priced() -> None:
    held = _held({}, None)
    assert isinstance(held, Refusal)
    assert held.code is ErrorCode.MODEL_NOT_PRICED


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 1), (1, 1), (10, 10), ("4", 4), (0, None), (11, None), ("04", None), (True, None),
     (2.0, None), ("2.0", None), ("", None)],
)  # fmt: skip
def test_m55_n_is_a_count_from_1_to_10(value: object, expected: int | None) -> None:
    found = picture_count(value)
    if expected is None:
        assert isinstance(found, Refusal)
        assert found.param == "n"
    else:
        assert found == expected


def test_m55_a_multiplier_must_name_a_quality_with_patches() -> None:
    with pytest.raises(ValueError, match="without patches"):
        ImageOutput(patches={"low": 16}, multipliers={"high": "2"})  # type: ignore[dict-item]
    assert issubclass(ImageOutput, Strict)
    assert set(QUALITIES) == {"low", "medium", "high", "xhigh", "max"}


def test_m55_an_image_entry_does_not_load_without_its_calculator_parameters() -> None:
    entry: dict[str, object] = {
        "id": "openai/gpt-image-test", "mode": "image", "currency": "USD",
        "effective_from": "2026-12-18", "source_url": "https://example.test/p", "verified": True,
        "meters": {"input_per_mtok": "5", "image_output_per_mtok": "30"},
    }  # fmt: skip
    with pytest.raises(ValueError, match=r"limits\.image_output"):
        PriceEntry.model_validate(entry)
    loaded = PriceEntry.model_validate(
        entry | {"limits": {"image_output": {"patches": {"low": 16}}}}
    )
    assert loaded.limits is not None and loaded.limits.image_output is not None
    # No other mode prices pictures by the token.
    chat = {"input_per_mtok": "5", "output_per_mtok": "5", "image_output_per_mtok": "30"}
    with pytest.raises(ValueError, match="image_output_per_mtok"):
        PriceEntry.model_validate(
            entry | {"mode": "chat", "meters": chat, "limits": {"max_output_tokens": 5}}
        )


def test_m55_an_edit_holds_its_prompt_and_pictures_once_per_picture_made() -> None:
    # OpenAI bills an edit's input once per picture made (one picture, n 2: twice its picture
    # tokens and twice the prompt's text, 2026-12-18). A long prompt makes the text count.
    entry = PriceEntry.model_validate(
        {
            "id": "openai/gpt-image-test", "mode": "image", "currency": "USD",
            "effective_from": "2026-12-18", "source_url": "https://example.test/p",
            "verified": True, "meters": {"input_per_mtok": "5", "image_input_per_mtok": "8",
                                         "image_output_per_mtok": "30"},
            "limits": {"image_output": {"patches": {"low": 16}}, "max_image_tokens": 1920},
        }
    )  # fmt: skip
    body: dict[str, object] = {
        "prompt": "a blue house by a river " * 400, "size": "1024x1024", "quality": "low",
        "image": b"\x89PNG\r\n\x1a\n" + bytes(64), "mask": b"\x89PNG\r\n\x1a\n" + bytes(64),
    }  # fmt: skip
    once, twice = (estimate(RequestKind.IMAGE, body | {"n": n}, entry=entry) for n in (1, 2))
    assert not isinstance(once, Refusal) and not isinstance(twice, Refusal)
    pictures = 2 * 1920  # the picture and the mask
    assert once.input_tokens > pictures + 2_000  # the prompt is most of it
    # All of it twice but the request's fixed allowance (a few tokens, held once): the prompt held
    # once would leave `twice` thousands of tokens short.
    assert twice.input_tokens >= 2 * once.input_tokens - 32
