"""The output ceiling of an image-generation request (M-55, ADR-0065).

A generated image is billed as image output tokens, and how many depends on its size and quality.
The catalog lists them per image (`limits.image_output_tokens`, keyed `<size>` or
`<size>/<quality>`); this module picks the entry for a request, or says why it cannot. Pure: no
I/O; of spendgate it imports only the errors.

Two ways to bound a call, by what the entry knows:
- With `limits.max_output_tokens` (a Gemini image model) the model's own output limit bounds
  every output token, text, thinking and images alike: that limit is the ceiling, because the
  request cannot say how many images the model makes. A size it names must still be listed.
- Without it (the OpenAI Images API) the request names how many images (`n`) at one size and
  quality, and nothing else is made: `n` times the listed tokens is the ceiling. The size must be
  explicit; a missing or `auto` quality takes the dearest quality listed for that size.
"""

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated

from pydantic import AfterValidator, Field

from spendgate.core.errors import ErrorCode, Refusal

AUTO = "auto"
# `1024x1536/high`, `2K`: a size as the request spells it, then the quality where it has one.
_KEY = re.compile(r"[0-9]+(x[0-9]+|K)?(/[a-z]{1,16})?")
_INT64_MAX = 2**63 - 1
ImageKey = Annotated[str, Field(strict=True, pattern=f"^{_KEY.pattern}$")]
# `limits.image_output_tokens` of the catalog: output tokens of one image, by size and quality.
ImageTokens = Annotated[
    dict[ImageKey, Annotated[int, Field(strict=True, ge=1, le=_INT64_MAX)]],
    Field(min_length=1),
    AfterValidator(MappingProxyType),
]
MAX_IMAGES = 10  # `n` on the OpenAI Images API is 1 to 10


class ImageCeilingError(ValueError):
    """The request names a size or quality the entry does not price, or a bad `n`."""

    def __init__(self, param: str, message: str, *, unpriced: bool = False) -> None:
        super().__init__(message)
        self.param = param
        self.unpriced = unpriced  # True: a price is missing, not a request fault


def image_count(value: object) -> int:
    """`n`: absent is 1; an int, or the digits a multipart form sends, from 1 to 10."""
    if value is None:
        return 1
    if (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and len(value) <= len(str(MAX_IMAGES))
    ):
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_IMAGES:
        raise ImageCeilingError("n", f"n must be an integer from 1 to {MAX_IMAGES}")
    return value


def _text(body: Mapping[str, object], name: str) -> str:
    value = body.get(name)
    if value is None:
        return AUTO
    if not isinstance(value, str) or not value:
        raise ImageCeilingError(name, f"{name} must be a non-empty string")
    return value


def per_image(table: Mapping[str, int], size: str, quality: str) -> int:
    """Output tokens of one image at `size` and `quality` (`auto`: the dearest listed)."""
    if size in table and quality == AUTO:
        return table[size]
    prefix = f"{size}/"
    listed = {k.removeprefix(prefix): v for k, v in table.items() if k.startswith(prefix)}
    if quality == AUTO and listed:
        return max(listed.values())
    if quality in listed:
        return listed[quality]
    what = f"size {size}" if quality == AUTO else f"size {size} at quality {quality}"
    param = "size" if quality == AUTO or not listed else "quality"
    raise ImageCeilingError(param, f"{what} has no price in the catalog", unpriced=True)


def image_ceiling(
    body: Mapping[str, object], table: Mapping[str, int] | None, model_limit: int | None
) -> int:
    """The image output tokens the hold assumes for `body`; raises `ImageCeilingError`."""
    count = image_count(body.get("n"))
    size, quality = _text(body, "size"), _text(body, "quality")
    if model_limit is not None:
        if size != AUTO:
            per_image(table or {}, size, quality)  # an unlisted size is refused all the same
        return model_limit
    if table is None:
        raise ImageCeilingError(
            "model", "the catalog lists no image output tokens for this model", unpriced=True
        )
    if size == AUTO:
        raise ImageCeilingError("size", "size must be set (auto cannot be bounded)")
    return count * per_image(table, size, quality)


def image_hold(
    body: Mapping[str, object], table: Mapping[str, int] | None, limit: int | None, model: str
) -> int | Refusal:
    """`image_ceiling`, or the refusal: `model_not_priced` for what the catalog does not list."""
    try:
        return image_ceiling(body, table, limit)
    except ImageCeilingError as exc:
        code = ErrorCode.MODEL_NOT_PRICED if exc.unpriced else ErrorCode.INVALID_REQUEST
        return Refusal(code, f"{model}: {exc}", param=exc.param)
