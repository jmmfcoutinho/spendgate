"""The OpenAI Images API for GPT Image models: allowlists, the edit upload and usage (ADR-0065).

`/v1/images/generations` takes JSON and `/v1/images/edits` a multipart form with the pictures to
edit. Both are buffered: streaming and partial images are refused (a partial picture costs output
tokens the hold does not count). `n`, `size` and `quality` are checked where the hold is sized
(`core.image_output`); here only what the hold does not read. Fields that change the price without
the hold seeing it (`input_fidelity`, `markup`) are refused. Shared by `openai_shapes` (the
allowlist and body) and `OpenAIWire` (usage); it imports only `core` and the port.
"""

from collections.abc import Mapping
from typing import NoReturn

from spendgate.core.cost import Usage
from spendgate.core.errors import Refusal
from spendgate.core.image_output import picture_count
from spendgate.core.media import picture_type
from spendgate.core.money import INT64_MAX
from spendgate.providers.forms import Upload
from spendgate.providers.port import Json, Untranslatable

type Body = Mapping[str, Json]

GENERATIONS = "/v1/images/generations"
EDITS = "/v1/images/edits"
ENDPOINTS = frozenset({GENERATIONS, EDITS})

_COMMON = frozenset(
    {"model", "prompt", "n", "size", "quality", "background", "output_format", "output_compression",
     "user"}
)  # fmt: skip
GENERATION_KEYS = _COMMON | {"moderation"}
EDIT_KEYS = _COMMON
_STREAMING = "would stream partial pictures, which is not supported"
_REFUSED_WHY: Mapping[str, str] = {
    "stream": _STREAMING,
    "partial_images": _STREAMING,
    "input_fidelity": "changes the price and is not supported",
    "markup": "adds an input picture and is not supported",
    "response_format": "is for DALL-E models and is not supported",
}
_MAX_PROMPT = 32_000  # characters (Images API reference, read 2026-12-18)
_MAX_PICTURES = 16  # an edit's input pictures, mask aside (same reference)
_ENUMS: Mapping[str, frozenset[str]] = {
    "background": frozenset({"transparent", "opaque", "auto"}),
    # gif makes several frames and svg is billed apart (`svg_usage`): neither is held.
    "output_format": frozenset({"png", "jpeg", "webp"}),
    "moderation": frozenset({"low", "auto"}),
}


def _refuse(param: str, why: str) -> NoReturn:
    raise Untranslatable(f"{param} {why}", param)


def _only(body: Body, allowed: frozenset[str]) -> None:
    for key in body:
        if key not in allowed:
            _refuse(key, _REFUSED_WHY.get(key, "is not supported"))


def _compression(value: Json) -> None:
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 3:  # noqa: PLR2004
        value = int(value)  # a form field; more digits are out of range, and `int` caps digits
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:  # noqa: PLR2004
        _refuse("output_compression", "must be an integer from 0 to 100")


def _fields(body: Body, allowed: frozenset[str]) -> None:
    _only(body, allowed)
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not 0 < len(prompt) <= _MAX_PROMPT:
        _refuse("prompt", f"must be 1 to {_MAX_PROMPT} characters")
    if isinstance(picture_count(body.get("n")), Refusal):
        _refuse("n", "must be an integer from 1 to 10")
    for name in ("size", "quality", "user"):
        if name in body and not isinstance(body[name], str):
            _refuse(name, "must be a string")
    for name, values in _ENUMS.items():
        if name in body and not (isinstance(body[name], str) and body[name] in values):
            _refuse(name, f"must be one of {', '.join(sorted(values))}")
    if "output_compression" in body:
        _compression(body["output_compression"])


def _index(text: str) -> bool:
    """`image[N]`'s N: ASCII digits only (`int` also reads other scripts' digits)."""
    return text.isascii() and text.isdigit()


def pictures(files: Mapping[str, bytes]) -> list[tuple[str, bytes]]:
    """An edit's input pictures in their order, `image` first, then `image[0]`, `image[1]`, ..."""
    ordered = sorted(
        (key for key in files if key == "image" or key.startswith("image[")),
        key=lambda key: -1 if key == "image" else int(key[6:-1]),
    )
    return [(key, files[key]) for key in ordered]


def _uploads(files: Mapping[str, bytes]) -> None:
    for key in files:
        named = key in ("image", "mask") or (
            key.startswith("image[") and key.endswith("]") and _index(key[6:-1])
        )
        if not named:
            _refuse(key, "is not a file this endpoint takes (image, image[] or mask)")
    found = pictures(files)
    if not 0 < len(found) <= _MAX_PICTURES:
        _refuse("image", f"needs 1 to {_MAX_PICTURES} pictures")
    for key, data in found:
        if picture_type(data) is None:
            _refuse(key, "must be a png, jpeg or webp picture")
    if "mask" in files and picture_type(files["mask"]) != "png":
        _refuse("mask", "must be a png picture")


def check(endpoint: str, body: Body, files: Mapping[str, bytes]) -> None:
    """The allowlist of one Images endpoint; raises `Untranslatable`."""
    if endpoint == GENERATIONS:
        if files:
            _refuse("file", "is not taken by this endpoint")
        _fields(body, GENERATION_KEYS)
    else:
        _fields(body, EDIT_KEYS)
        _uploads(files)


def edit_parts(files: Mapping[str, bytes]) -> list[Upload]:
    """Each upload as OpenAI's own client sends it: the pictures as `image[]`, then the mask.
    The file name and media type come from the bytes (`check` refused anything else)."""
    parts: list[Upload] = []
    for _, data in pictures(files):
        kind = picture_type(data)
        parts.append(("image[]", f"image.{kind}", f"image/{kind}", data))
    if "mask" in files:
        parts.append(("mask", "mask.png", "image/png", files["mask"]))
    return parts


def _counter(obj: Mapping[str, Json], key: str) -> int:
    value = obj.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= INT64_MAX:
        raise ValueError(key)
    return value


def usage(value: Json) -> Usage | None:
    """An Images answer's usage, read on the safe side; None (the full hold) when unreadable.

    Input that its details do not call text is a picture's (the dearer price), and every output
    token is a picture's: the GPT Image entries price no text output (ADR-0065, M-55).
    """
    if not isinstance(value, Mapping):
        return None
    try:
        total, made = _counter(value, "input_tokens"), _counter(value, "output_tokens")
        details = value.get("input_tokens_details")
        details = {} if details is None else details
        if not isinstance(details, Mapping):
            raise ValueError("input_tokens_details")
        text = min(_counter(details, "text_tokens"), total) if "text_tokens" in details else 0
        read = max(
            total - text, _counter(details, "image_tokens") if "image_tokens" in details else 0
        )
    except ValueError:
        return None
    return Usage(input_tokens=text, image_input_tokens=read, image_output_tokens=made)
