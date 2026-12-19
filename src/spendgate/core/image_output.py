"""Output tokens of a GPT Image picture, by the rule OpenAI's own calculator applies (ADR-0065).

OpenAI bills GPT Image output per token and publishes no table of tokens per size and quality: the
image generation guide computes them in a calculator (developers.openai.com/api/docs/guides/
image-generation, "Calculating costs", its script `GptImageTokenCalculator`, read 2026-12-18). A
quality's patch count `o` runs along the longer edge and `round(o * short / long)` along the
shorter (the API rounds an exact half to even; the hold rounds it up, at or above either reading);
their product times `(2,000,000 + width * height) / 4,000,000`, rounded up, is the count, which GPT
Image 2.6 multiplies per quality and rounds up again. The patch counts and the multipliers are
catalog data per model (`limits.image_output`); the rule and the sizes the Images API accepts are
here. The guide calls the count an estimate ("The models can use different token counts for the
same quality setting"), so the hold adds the safety margin to it.

Gemini image models (ADR-0066) are held another way: Google publishes the tokens of one picture per
image size (`sizes`), and the generateContent API stops a picture's output, thinking included, at
`maxOutputTokens`, which the adapter sends equal to the ceiling held here: one picture at its size
plus `extra_tokens` for thinking and text. Pure: no I/O.
"""

import re
from collections.abc import Mapping
from decimal import ROUND_CEILING, Decimal
from typing import Annotated, Literal, Self, get_args

from pydantic import Field, model_validator

from spendgate.core.catalog_types import Multiplier, PosInt, Strict
from spendgate.core.errors import ErrorCode, Refusal

Quality = Literal["low", "medium", "high", "xhigh", "max"]
QUALITIES: tuple[str, ...] = get_args(Quality)
# Gemini's `imageConfig.imageSize` values that an entry may price (the API's own 400 message lists
# 1K, 2K, 4K and 512, read 2026-12-19; 8K is Nano Banana 3's, which takes no output cap).
SizeLabel = Literal["512", "1K", "2K", "4K"]
SIZE_LABELS: tuple[str, ...] = get_args(SizeLabel)
AUTO = "auto"  # the request leaves the choice to the model
MAX_PICTURES = 10  # `n`, both endpoints (Images API reference, read 2026-12-18)
# The sizes the calculator and the Images API reference accept (read 2026-12-18): each edge a
# multiple of 16 and at most 3840 pixels, 655,360 to 8,294,400 pixels, at most 3:1.
_STEP = 16
_MAX_EDGE = 3840
_MIN_PIXELS = 655_360
_MAX_PIXELS = 8_294_400
_MAX_RATIO = 3
# The square of the most pixels (2880 squared is exactly the limit, and 2880 is a multiple of 16):
# no allowed size has more output tokens at any quality, which a test checks against every size.
# A request that leaves the size to the model is held at it.
LARGEST = (2880, 2880)
_SIZE = re.compile(r"([1-9][0-9]{0,4})x([1-9][0-9]{0,4})")
_COUNT = re.compile(r"[1-9][0-9]?")


class ImageOutput(Strict):
    """`limits.image_output`: the calculator's parameters (GPT Image), or the tokens per picture by
    image size and the allowance for thinking and text (Gemini, ADR-0066). One or the other."""

    patches: Annotated[dict[Quality, PosInt], Field(min_length=1)] | None = None
    multipliers: dict[Quality, Multiplier] = Field(default_factory=dict)  # absent: 1
    sizes: Annotated[dict[SizeLabel, PosInt], Field(min_length=1)] | None = None
    extra_tokens: Annotated[int, Field(strict=True, ge=0, le=1_000_000)] = 0

    @model_validator(mode="after")
    def _known(self) -> Self:
        if (self.patches is None) == (self.sizes is None):
            raise ValueError("give patches (GPT Image) or sizes (Gemini), not both")
        if unknown := sorted(set(self.multipliers) - set(self.patches or {})):
            raise ValueError(f"multipliers names qualities without patches: {', '.join(unknown)}")
        if "multipliers" in self.model_fields_set and self.patches is None:
            raise ValueError("multipliers goes with patches")  # as schema.json says
        if "extra_tokens" in self.model_fields_set and self.sizes is None:
            raise ValueError("extra_tokens goes with sizes")
        return self


def tokens(spec: ImageOutput, width: int, height: int, quality: Quality) -> int:
    """The calculator's output tokens for one picture; `quality` must be one of `spec.patches`."""
    patches = (spec.patches or {})[quality]  # a quality the entry prices: `held_output` checks it
    longer, shorter = max(width, height), min(width, height)
    # The API rounds an exact half to even (672x1024 at low billed 454, 2026-12-18); rounding it up
    # holds at least that and what a half-up reading of the calculator gives (ADR-0065).
    across = (2 * patches * shorter + longer) // (2 * longer)  # round half up
    count = -(-patches * across * (2_000_000 + width * height) // 4_000_000)
    multiplier = spec.multipliers.get(quality)
    if multiplier is None:
        return count
    return int((count * multiplier).to_integral_value(ROUND_CEILING))


def _invalid(param: str, why: str) -> Refusal:
    return Refusal(ErrorCode.INVALID_REQUEST, f"{param} {why}", param=param)


def _size(value: object) -> tuple[int, int] | Refusal:
    """The requested width and height, `LARGEST` for a size left to the model."""
    if value is None or value == AUTO:
        return LARGEST
    match = _SIZE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return _invalid("size", "must be auto or WIDTHxHEIGHT")
    width, height = int(match.group(1)), int(match.group(2))
    pixels, longer, shorter = width * height, max(width, height), min(width, height)
    if width % _STEP or height % _STEP or longer > _MAX_EDGE:
        return _invalid("size", f"edges must be multiples of {_STEP}, at most {_MAX_EDGE}")
    if not _MIN_PIXELS <= pixels <= _MAX_PIXELS or longer > _MAX_RATIO * shorter:
        return _invalid("size", "is outside the sizes GPT Image accepts")
    return width, height


def _qualities(value: object, spec: ImageOutput, model: str) -> tuple[Quality, ...] | Refusal:
    """The qualities the picture may be made at: every priced one for a choice left to the model."""
    patches = spec.patches or {}
    if value is None or value == AUTO:
        return tuple(patches)
    if not isinstance(value, str) or value not in QUALITIES:
        return _invalid("quality", f"must be auto or one of {', '.join(QUALITIES)}")
    if value not in patches:
        return Refusal(
            ErrorCode.MODEL_NOT_PRICED,
            f"{model} has no image output price for quality {value}",
            param="quality",
        )
    return (value,)


def default_problem(spec: ImageOutput | None, field: str, value: str) -> str | None:
    """Why `value` cannot be sent and held for a `size` or `quality` left to the model, or None.

    A route's `image_defaults` (ADR-0065) must name what the entry holds: a size GPT Image accepts
    and a quality the entry prices, never `auto` again.
    """
    if spec is None:
        return "needs a catalog entry of mode image (with limits.image_output)"
    if value == AUTO:
        return "must name a size or quality, not auto"
    if spec.sizes is not None:
        found: object = _sized(spec.sizes, {field: value}, "the route's entry")
    else:
        found = _size(value) if field == "size" else _qualities(value, spec, "the route's entry")
    return found.message if isinstance(found, Refusal) else None


def picture_count(value: object) -> int | Refusal:
    """`n`: 1 when absent; a JSON integer or the digits of a form field, 1 to `MAX_PICTURES`."""
    if value is None:
        return 1
    if isinstance(value, str) and _COUNT.fullmatch(value):
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_PICTURES:
        return _invalid("n", f"must be an integer from 1 to {MAX_PICTURES}")
    return value


def held_output(
    spec: ImageOutput | None, body: Mapping[str, object], model: str, safety: int
) -> int | Refusal:
    """Output tokens the hold takes: `n` pictures at the dearest size and quality the request
    allows, each with `safety` percent on the calculator's count (M-55)."""
    if spec is None:
        why = f"{model} sets no limits.image_output, so its pictures cannot be held"
        return Refusal(ErrorCode.MODEL_NOT_PRICED, why)
    if spec.sizes is not None:
        tokens_each = _sized(spec.sizes, body, model)
        return tokens_each if isinstance(tokens_each, Refusal) else tokens_each + spec.extra_tokens
    count = picture_count(body.get("n"))
    if isinstance(count, Refusal):
        return count
    size = _size(body.get("size"))
    if isinstance(size, Refusal):
        return size
    qualities = _qualities(body.get("quality"), spec, model)
    if isinstance(qualities, Refusal):
        return qualities
    each = max(tokens(spec, *size, q) for q in qualities)
    return count * -(-each * (100 + safety) // 100)


def _sized(sizes: Mapping[SizeLabel, int], body: Mapping[str, object], model: str) -> int | Refusal:
    """The tokens of the one picture a Gemini image model makes (M-56): at the requested size, or
    the largest the entry prices when the size is left to the model. `n` above 1 and a `quality`
    are refused: generateContent makes one picture per call and takes no quality."""
    if (refused := _one_picture(body)) is not None:
        return refused
    size = body.get("size")
    if size is None or size == AUTO:
        return max(sizes.values())
    if not isinstance(size, str) or size not in SIZE_LABELS:
        return _invalid("size", f"must be auto or one of {', '.join(SIZE_LABELS)} for this model")
    found = next((tokens for label, tokens in sizes.items() if label == size), None)
    if found is None:
        why = f"{model} has no image output price for size {size}"
        return Refusal(ErrorCode.MODEL_NOT_PRICED, why, param="size")
    return found


def _one_picture(body: Mapping[str, object]) -> Refusal | None:
    count = picture_count(body.get("n"))
    if isinstance(count, Refusal):
        return count
    if count != 1:
        return _invalid("n", "must be 1 for this model")
    if body.get("quality") not in (None, AUTO):
        return _invalid("quality", "is not taken by this model (only auto)")
    return None


def image_entry_problem(
    mode: str, provider: str, prices: Mapping[str, Decimal], spec: ImageOutput | None
) -> str | None:
    """Why a catalog entry's image rules fail (M-55, M-56), or None."""
    if mode != "image":
        return "limits.image_output is for mode image only" if spec is not None else None
    if "input_per_mtok" not in prices or "image_output_per_mtok" not in prices:
        return "image needs input_per_mtok and image_output_per_mtok"
    if spec is None:
        return "image needs limits.image_output"  # no other bound (M-55)
    gemini = spec.sizes is not None
    # Gemini bills thinking and text beside the picture, inside its output cap (ADR-0066); GPT
    # Image bills no text output, and its hold counts pictures only.
    if gemini != ("output_per_mtok" in prices):
        return "output_per_mtok goes with limits.image_output.sizes, and only there"
    # Each form's hold is enforced by one adapter: OpenAI's calculator for `patches`, the
    # `maxOutputTokens` the Google adapter sends for `sizes`. Another provider sends no cap.
    if provider != ("google" if gemini else "openai"):
        return "limits.image_output.sizes is for google, patches for openai"
    return _gemini_meters_problem(prices) if gemini else None


def _gemini_meters_problem(prices: Mapping[str, Decimal]) -> str | None:
    """Gemini's usage charges prompt pictures as input and unattributed output as pictures: the
    meters must not price either above what the charge applies (M-56)."""
    if "image_input_per_mtok" in prices:
        return "image with sizes prices its input pictures at input_per_mtok"
    if prices["output_per_mtok"] > prices["image_output_per_mtok"]:
        return "image with sizes needs image_output_per_mtok >= output_per_mtok"
    return None
