"""Gemini image models behind the OpenAI Images API shape (ADR-0066, M-56).

A client calls `/v1/images/generations` (JSON) or `/v1/images/edits` (multipart, with reference
pictures) as it would for GPT Image; the request becomes one `generateContent` call that asks for
picture output only, with `maxOutputTokens` equal to the ceiling the hold was sized on, and the
answer's pictures come back as `data[].b64_json` with an OpenAI-shaped `usage`. Google stops a
call's output, thinking included, at `maxOutputTokens` (measured 2026-12-19,
docs/reviews/live-gemini-images-2026-12-19.md), so the hold bounds the bill. `n`, `size` and
`quality` are checked where the hold is sized (`core.image_output`); here only what it does not
read. It imports only `core` and the port.
"""

import base64
from collections.abc import Mapping
from typing import NoReturn

from spendgate.core.cost import Usage
from spendgate.core.image_output import AUTO
from spendgate.core.media import ImageData, picture_type
from spendgate.providers.google_shapes import (
    as_list,
    as_text,
    dig,
    has_billed_output,
    has_thinking,
    read_usage,
)
from spendgate.providers.port import Json, Untranslatable, bounded, count_of

type Body = Mapping[str, Json]

GENERATIONS = "/v1/images/generations"
EDITS = "/v1/images/edits"
ENDPOINTS = frozenset({GENERATIONS, EDITS})

_KEYS = frozenset({"model", "prompt", "n", "size", "quality", "aspect_ratio", "user"})
_MAX_PROMPT = 32_000  # characters, as for GPT Image: Google documents no limit of its own
_MAX_PICTURES = 14  # "Mix up to 14 reference images" (image generation page, read 2026-12-19)
# The values the API's own 400 message lists for `imageConfig.aspectRatio` (2026-12-19).
ASPECT_RATIOS = frozenset(
    {"1:1", "1:4", "1:8", "2:3", "3:2", "3:4", "4:1", "4:3", "4:5", "5:4", "8:1", "9:16", "16:9",
     "21:9"}
)  # fmt: skip
_WHY: Mapping[str, str] = {
    "stream": "is not supported for Gemini image models",
    "partial_images": "is not supported for Gemini image models",
    "background": "is not supported for Gemini image models",
    "output_format": "is not supported for Gemini image models (they answer in JPEG or PNG)",
    "output_compression": "is not supported for Gemini image models",
    "moderation": "is not supported for Gemini image models",
    "response_format": "is not supported (pictures come back as b64_json)",
    "input_fidelity": "is not supported for Gemini image models",
}


def _refuse(param: str, why: str) -> NoReturn:
    raise Untranslatable(f"{param} {why}", param)


def pictures(files: Mapping[str, bytes]) -> list[tuple[str, bytes]]:
    """An edit's reference pictures in their order, `image` first, then `image[0]`, `image[1]`."""
    ordered = sorted(
        (key for key in files if key == "image" or key.startswith("image[")),
        key=lambda key: -1 if key == "image" else int(key[6:-1]),
    )
    return [(key, files[key]) for key in ordered]


def _uploads(files: Mapping[str, bytes]) -> None:
    for key in files:
        index = key[6:-1]
        named = key == "image" or (
            key.startswith("image[") and key.endswith("]") and index.isascii() and index.isdigit()
        )
        if not named:  # a mask included: Gemini takes none
            _refuse(key, "is not a file this endpoint takes for Gemini (image or image[])")
    found = pictures(files)
    if not 0 < len(found) <= _MAX_PICTURES:
        _refuse("image", f"needs 1 to {_MAX_PICTURES} pictures")
    for key, data in found:
        if picture_type(data) is None:
            _refuse(key, "must be a png, jpeg or webp picture")


def check(endpoint: str, body: Body, files: Mapping[str, bytes]) -> None:
    """The allowlist of one Images endpoint for a Gemini model; raises `Untranslatable`."""
    for key in body:
        if key not in _KEYS:
            _refuse(key, _WHY.get(key, "is not supported"))
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not 0 < len(prompt) <= _MAX_PROMPT:
        _refuse("prompt", f"must be 1 to {_MAX_PROMPT} characters")
    for name in ("size", "quality", "user", "aspect_ratio"):
        if name in body and not isinstance(body[name], str):
            _refuse(name, "must be a string")
    if "aspect_ratio" in body and body["aspect_ratio"] not in ASPECT_RATIOS:
        _refuse("aspect_ratio", f"must be one of {', '.join(sorted(ASPECT_RATIOS))}")
    if endpoint == GENERATIONS:
        if files:
            _refuse("file", "is not taken by this endpoint")
    else:
        _uploads(files)


def to_gemini(body: Body, files: Mapping[str, bytes], ceiling: int) -> dict[str, Json]:
    """The `generateContent` body: the prompt, then each reference picture inline; picture output
    only, capped at the held ceiling. A size left to the model is not sent (held at the largest)."""
    parts: list[Json] = [{"text": body["prompt"]}]
    for _, data in pictures(files):
        payload = ImageData(base64.b64encode(data).decode("ascii"))  # counted as one picture
        parts.append({"inlineData": {"mimeType": f"image/{picture_type(data)}", "data": payload}})
    image: dict[str, Json] = {}
    if (ratio := body.get("aspect_ratio")) is not None:
        image["aspectRatio"] = ratio
    if (size := body.get("size")) not in (None, AUTO):
        image["imageSize"] = size
    config: dict[str, Json] = {"responseModalities": ["IMAGE"], "maxOutputTokens": ceiling}
    if image:
        config["imageConfig"] = image
    return {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}


def _made(chunk: Mapping[str, Json]) -> list[tuple[str, str]]:
    """(format, base64) of each picture the answer gives, thoughts left out."""
    found: list[tuple[str, str]] = []
    for candidate in as_list(chunk.get("candidates")):
        for part in as_list(dig(candidate, "content", "parts")):
            mime, data = (
                as_text(dig(part, "inlineData", "mimeType")),
                dig(part, "inlineData", "data"),
            )
            if dig(part, "thought") is True or not mime.startswith("image/"):
                continue
            if isinstance(data, str):
                found.append((mime.removeprefix("image/"), data))
    return found


def _modality(details: Json, modality: str) -> int:
    """Tokens a details list gives `modality`; 0 for anything unreadable (reporting only)."""
    return sum(
        count_of(dig(item, "tokenCount")) or 0
        for item in as_list(details)
        if dig(item, "modality") == modality
    )


def answer(chunk: Mapping[str, Json], created: int, usage: Usage | None) -> Json:
    """The OpenAI Images answer: every picture as `b64_json`; an empty `data` when Google made
    none (stopped at the cap, or for safety), which is still charged its usage."""
    made = _made(chunk)
    body: dict[str, Json] = {"created": created, "data": [{"b64_json": d} for _, d in made]}
    if len({f for f, _ in made}) == 1:
        body["output_format"] = made[0][0]
    if usage is not None:
        read = min(
            _modality(dig(chunk, "usageMetadata", "promptTokensDetails"), "IMAGE"),
            usage.input_tokens,
        )
        made_tokens = usage.output_tokens + usage.image_output_tokens
        body["usage"] = {
            "input_tokens": usage.input_tokens,
            "output_tokens": made_tokens,
            "total_tokens": usage.input_tokens + made_tokens,
            "input_tokens_details": {
                "text_tokens": usage.input_tokens - read,
                "image_tokens": read,
            },
        }
    return body


def _text_made(meta: Mapping[str, Json], candidates: int) -> int | None:
    """Candidate tokens the details call TEXT; None when the details are malformed or add up to
    more than the candidates (one of the two counts is wrong, so neither is trusted)."""
    details = meta.get("candidatesTokensDetails", [])
    if not isinstance(details, list):
        return None
    text = total = 0
    for item in details:
        count = count_of(dig(item, "tokenCount"))
        if count is None or not isinstance(dig(item, "modality"), str):
            return None
        text += count if dig(item, "modality") == "TEXT" else 0
        total += count
    return None if total > candidates else text


def _thought_picture(chunk: Mapping[str, Json]) -> bool:
    """Whether a thought part carries a picture (an interim one the model made while thinking)."""
    return any(
        dig(part, "thought") is True and dig(part, "inlineData") is not None
        for candidate in as_list(chunk.get("candidates"))
        for part in as_list(dig(candidate, "content", "parts"))
    )


def usage(chunk: Mapping[str, Json]) -> Usage | None:
    """A Gemini image answer's usage, read on the safe side; None (the full hold) when unreadable.

    The prompt, pictures included, is input. Of the candidates, only what the details call TEXT is
    text output; the rest, unattributed output included, is picture output (the dearer meter).
    Thoughts are text output and reasoning, as on chat, unless a thought carries a picture: then
    they are charged at the picture price, which Google's pages do not rule out (M-56).
    """
    meta = chunk.get("usageMetadata")
    base = read_usage(meta, output_seen=has_billed_output(chunk), thinking_seen=has_thinking(chunk))
    if base is None or not isinstance(meta, Mapping):
        return None
    candidates = base.output_tokens - base.reasoning_tokens
    text = _text_made(meta, candidates)
    if text is None:
        return None
    thoughts = 0 if _thought_picture(chunk) else base.reasoning_tokens
    return bounded(
        Usage(
            input_tokens=base.input_tokens,
            output_tokens=text + thoughts,
            cached_input_tokens=base.cached_input_tokens,
            reasoning_tokens=thoughts,
            image_output_tokens=candidates - text + base.reasoning_tokens - thoughts,
        )
    )
