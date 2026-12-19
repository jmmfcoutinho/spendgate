"""The OpenAI Images API shape over a Gemini image model's `generateContent` (ADR-0065).

A request to `/v1/images/generations` or `/v1/images/edits` becomes one user turn (the prompt, then
any reference images inline) with `responseModalities` TEXT and IMAGE, `imageConfig.imageSize`
from `size` and `aspectRatio` from `aspect_ratio`. The answer comes back as an images answer
(`data[].b64_json`) with OpenAI-shaped `usage`. Fields the Images API has but Gemini does not take
(quality, background, formats) are refused, never dropped. Sources:
aistudio.google.com/docs/image-generation and /api-reference/generate-content, read 2026-12-18.
"""

import base64
from collections.abc import Mapping

from spendgate.core.cost import Usage
from spendgate.core.image_sizes import ImageCeilingError, image_count
from spendgate.core.media import ImageData, image_file_type, is_base64
from spendgate.providers.google_shapes import (
    as_list,
    as_text,
    dig,
    has_billed_output,
    has_thinking,
    read_usage,
)
from spendgate.providers.port import Json, Untranslatable, bounded, count_of

GENERATIONS = "/v1/images/generations"
EDITS = "/v1/images/edits"
ENDPOINTS = frozenset({GENERATIONS, EDITS})

_KEYS = frozenset({"model", "prompt", "n", "size", "aspect_ratio", "user"})
_SIZES = frozenset({"512", "1K", "2K", "4K"})  # imageSize ("Lowercase values ... are rejected")
_RATIOS = frozenset(
    {"1:1", "1:4", "4:1", "1:8", "8:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9"}
    | {"21:9"}
)
_MAX_REFERENCES = 14  # "Mix up to 14 reference images"
_MAX_PROMPT = 32_000  # characters, as on the OpenAI Images API this shape copies


def _refuse(param: str, why: str) -> Untranslatable:
    return Untranslatable(f"{param} {why} for Gemini image models.", param)


def _check(body: Mapping[str, Json], files: Mapping[str, bytes]) -> None:
    for key in body:
        if key not in _KEYS:
            raise _refuse(key, "is not supported")
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not 0 < len(prompt) <= _MAX_PROMPT:
        raise _refuse("prompt", f"must be 1 to {_MAX_PROMPT} characters")
    try:
        count = image_count(body.get("n"))
    except ImageCeilingError as exc:
        raise _refuse("n", "must be 1") from exc
    if count != 1:
        raise _refuse("n", "must be 1 (the model decides how many images it makes)")
    if "size" in body and body["size"] not in _SIZES:
        raise _refuse("size", f"must be one of {', '.join(sorted(_SIZES))}")
    if "aspect_ratio" in body and body["aspect_ratio"] not in _RATIOS:
        raise _refuse("aspect_ratio", "must be a supported aspect ratio such as 1:1 or 16:9")
    if "mask" in files:
        raise _refuse("mask", "is not supported")
    if len(files) > _MAX_REFERENCES:
        raise _refuse("image", f"takes at most {_MAX_REFERENCES} reference images")


def to_gemini(
    endpoint: str, body: Mapping[str, Json], files: Mapping[str, bytes], ceiling: int
) -> dict[str, Json]:
    """The Gemini body for an images request; raises `Untranslatable`.

    `ceiling` is the output limit the hold was sized with, sent as the only `maxOutputTokens`.
    """
    _check(body, files)
    if endpoint == EDITS and not files:
        raise _refuse("image", "is required on /v1/images/edits")
    if endpoint == GENERATIONS and files:
        raise _refuse("image", "is for /v1/images/edits")
    parts: list[Json] = [{"text": body["prompt"]}]
    for name, data in files.items():
        mime = image_file_type(data)
        if mime is None:
            raise _refuse(name, "must be a PNG, JPEG or WebP file")
        payload = ImageData(base64.b64encode(data).decode("ascii"))
        parts.append({"inlineData": {"mimeType": mime, "data": payload}})
    image: dict[str, Json] = {}
    if "size" in body:
        image["imageSize"] = body["size"]
    if "aspect_ratio" in body:
        image["aspectRatio"] = body["aspect_ratio"]
    config: dict[str, Json] = {"responseModalities": ["TEXT", "IMAGE"], "maxOutputTokens": ceiling}
    if image:
        config["imageConfig"] = image
    return {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}


def _images(chunk: Mapping[str, Json]) -> list[Json]:
    found: list[Json] = []
    for candidate in as_list(chunk.get("candidates")):
        for part in as_list(dig(candidate, "content", "parts")):
            data, mime = (
                dig(part, "inlineData", "data"),
                as_text(dig(part, "inlineData", "mimeType")),
            )
            if dig(part, "thought") is not True and mime.startswith("image/") and is_base64(data):
                found.append({"b64_json": data})
    return found


def _modality(details: Json, name: str) -> int | None:
    """Tokens of one modality in a `ModalityTokenCount` list; None when unreadable."""
    if not isinstance(details, list):
        return None
    total = 0
    for item in details:
        count = count_of(dig(item, "tokenCount"))
        if count is None or not isinstance(item, Mapping):
            return None
        total += count if item.get("modality") == name else 0
    return total


def image_usage(chunk: Mapping[str, Json]) -> Usage | None:
    """`usageMetadata` with the image output apart (M-55); None when unreadable.

    Without a readable `candidatesTokensDetails`, every candidate token is taken as an image token,
    the dearer meter (USD 30 to 120 per million against 3 to 12 for text and thinking); image
    tokens above the candidates count are all booked, and no candidate token as text.
    """
    meta = chunk.get("usageMetadata")
    output_seen, thinking_seen = has_billed_output(chunk), has_thinking(chunk)
    usage = read_usage(meta, output_seen=output_seen, thinking_seen=thinking_seen)
    if usage is None:
        return None
    thoughts = usage.reasoning_tokens
    candidates = usage.output_tokens - thoughts
    image = _modality(dig(meta, "candidatesTokensDetails"), "IMAGE")
    image = candidates if image is None else image
    return bounded(
        Usage(
            input_tokens=usage.input_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            output_tokens=max(candidates - image, 0) + thoughts,
            reasoning_tokens=thoughts,
            image_output_tokens=image,
        )
    )


def images_answer(chunk: Mapping[str, Json], created: int) -> Json:
    """An OpenAI images answer: the pictures as base64 and the usage, text and image apart."""
    body: dict[str, Json] = {"created": created, "data": _images(chunk)}
    usage = image_usage(chunk)
    if usage is not None:
        output = usage.output_tokens + usage.image_output_tokens
        body["usage"] = {
            "input_tokens": usage.input_tokens,
            "output_tokens": output,
            "total_tokens": usage.input_tokens + output,
            "output_tokens_details": {
                "text_tokens": usage.output_tokens,
                "image_tokens": usage.image_output_tokens,
            },
        }
    return body
