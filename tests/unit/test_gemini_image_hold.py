"""The hold on a Gemini image call: one picture at its size plus room beside it, sent (M-56).

Google publishes the tokens of one output picture by size (aistudio.google.com/docs/pricing, read
2026-12-19), and generateContent stops a call's output, thoughts included, at `maxOutputTokens`
(measured 2026-12-19, docs/reviews/live-gemini-images-2026-12-19.md). So the ceiling held is the
picture's tokens plus `extra_tokens`, sent as that cap, and priced at the dearer output meter.
"""

import pytest

from spendgate.core.catalog import PriceEntry
from spendgate.core.cost import worst_case
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.estimate import RequestKind, estimate, image_tokens
from spendgate.core.image_output import ImageOutput, default_problem, held_output

FLASH = ImageOutput(sizes={"512": 747, "1K": 1120, "2K": 1680, "4K": 2520}, extra_tokens=1024)
LITE = ImageOutput(sizes={"1K": 1120}, extra_tokens=1024)
BASE: dict[str, object] = {
    "id": "google/gemini-image-test", "mode": "image", "currency": "USD",
    "effective_from": "2026-12-19", "source_url": "https://example.test/p", "verified": True,
    "meters": {"input_per_mtok": "0.5", "output_per_mtok": "3", "image_output_per_mtok": "60"},
    "limits": {"image_output": {"sizes": {"512": 747, "1K": 1120, "2K": 1680, "4K": 2520},
                                "extra_tokens": 1024}, "max_image_tokens": 323},
}  # fmt: skip


def test_m56_a_named_size_is_held_at_its_picture_plus_the_room_beside_it() -> None:
    assert held_output(FLASH, {"size": "512"}, "m", 25) == 747 + 1024
    assert held_output(FLASH, {"size": "4K", "n": 1, "quality": "auto"}, "m", 25) == 2520 + 1024


@pytest.mark.parametrize("size", [None, "auto"])
def test_m56_a_size_left_to_the_model_is_held_at_the_largest_priced(size: str | None) -> None:
    body = {} if size is None else {"size": size}
    assert held_output(FLASH, body, "m", 25) == 2520 + 1024
    assert held_output(LITE, body, "m", 25) == 1120 + 1024


@pytest.mark.parametrize(
    ("body", "param", "code"),
    [
        ({"n": 2}, "n", ErrorCode.INVALID_REQUEST),
        ({"n": 11}, "n", ErrorCode.INVALID_REQUEST),
        ({"quality": "low"}, "quality", ErrorCode.INVALID_REQUEST),
        ({"size": "1024x1024"}, "size", ErrorCode.INVALID_REQUEST),
        ({"size": "8K"}, "size", ErrorCode.INVALID_REQUEST),
        ({"size": "1k"}, "size", ErrorCode.INVALID_REQUEST),
        ({"size": "2K"}, "size", ErrorCode.MODEL_NOT_PRICED),  # lite: 1K only
    ],
)
def test_m56_what_the_hold_cannot_bound_is_refused_before_it(
    body: dict[str, object], param: str, code: ErrorCode
) -> None:
    refused = held_output(LITE, body, "google/lite", 25)
    assert isinstance(refused, Refusal)
    assert (refused.param, refused.code) == (param, code)


def test_m56_patches_or_sizes_one_of_them() -> None:
    with pytest.raises(ValueError, match="not both"):
        ImageOutput()
    with pytest.raises(ValueError, match="not both"):
        ImageOutput(patches={"low": 16}, sizes={"1K": 1120})
    with pytest.raises(ValueError, match="extra_tokens goes with sizes"):
        ImageOutput(patches={"low": 16}, extra_tokens=5)
    with pytest.raises(ValueError):
        ImageOutput(sizes={"8K": 11340})  # type: ignore[dict-item]  # Nano Banana 3's: no output cap, not served


def test_m56_output_per_mtok_goes_with_sizes_and_only_there() -> None:
    meters = dict(BASE["meters"])  # type: ignore[call-overload]
    del meters["output_per_mtok"]
    with pytest.raises(ValueError, match="output_per_mtok goes with"):
        PriceEntry.model_validate(BASE | {"meters": meters})
    gpt = {"image_output": {"patches": {"low": 16}}}
    with pytest.raises(ValueError, match="output_per_mtok goes with"):
        PriceEntry.model_validate(BASE | {"limits": gpt})
    assert PriceEntry.model_validate(BASE).limits is not None


def test_m56_a_route_default_must_be_a_size_the_entry_prices() -> None:
    assert default_problem(LITE, "size", "1K") is None
    assert default_problem(LITE, "size", "2K") is not None
    assert default_problem(LITE, "quality", "low") is not None
    assert default_problem(LITE, "size", "auto") is not None


def test_m56_the_hold_covers_the_cap_at_the_dearer_output_price_and_the_pictures_read() -> None:
    entry = PriceEntry.model_validate(BASE)
    body: dict[str, object] = {
        "prompt": "a lighthouse at dusk " * 50,
        "size": "2K",
        "image": b"\x89PNG\r\n\x1a\n" + bytes(64),
        "image[0]": b"\xff\xd8\xff" + bytes(64),
    }
    held = estimate(RequestKind.IMAGE, body, entry=entry)
    assert not isinstance(held, Refusal)
    assert held.max_output_tokens == 1680 + 1024
    assert held.input_tokens >= 2 * image_tokens(entry) + 50 * 4
    # Google stops text, thinking and the picture together at the cap: billed at most that many
    # output tokens, all at the picture price, plus the input.
    most = held.max_output_tokens * 60_000 + held.input_tokens * 500
    assert worst_case(entry, held).nano >= most


def test_m56_each_form_loads_only_for_the_provider_whose_adapter_enforces_its_hold() -> None:
    # `sizes` is safe only because the Google adapter sends the ceiling as maxOutputTokens; the
    # OpenAI adapter sends no cap for pictures (a Gemini model behind an OpenAI-shaped proxy).
    with pytest.raises(ValueError, match="sizes is for google"):
        PriceEntry.model_validate(BASE | {"id": "openai/gemini-3.1-flash-image"})
    gpt = BASE | {
        "meters": {"input_per_mtok": "5", "image_output_per_mtok": "30"},
        "limits": {"image_output": {"patches": {"low": 16}}},
    }
    with pytest.raises(ValueError, match="patches for openai"):
        PriceEntry.model_validate(gpt)
    assert PriceEntry.model_validate(gpt | {"id": "openai/gpt-image-test"}).limits is not None


@pytest.mark.parametrize(
    "meters",
    [
        # Prompt pictures are charged at input_per_mtok: a dearer picture input is not applied.
        {"input_per_mtok": "0.5", "image_input_per_mtok": "1", "output_per_mtok": "3",
         "image_output_per_mtok": "60"},
        # Unattributed output is charged at the picture price: it must be the dearer one.
        {"input_per_mtok": "0.5", "output_per_mtok": "90", "image_output_per_mtok": "60"},
    ],
)  # fmt: skip
def test_m56_a_gemini_entry_prices_nothing_the_charge_would_apply_below(
    meters: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match="image with sizes"):
        PriceEntry.model_validate(BASE | {"meters": meters})


def test_m56_the_two_forms_take_only_their_own_keys_even_at_their_defaults() -> None:
    with pytest.raises(ValueError, match="extra_tokens goes with sizes"):
        ImageOutput(patches={"low": 16}, extra_tokens=0)
    with pytest.raises(ValueError, match="multipliers goes with patches"):
        ImageOutput(sizes={"1K": 1120}, multipliers={})
