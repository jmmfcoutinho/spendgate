"""The OpenAI Images API: `/v1/images/generations` (JSON) and `/v1/images/edits` (multipart).

GPT Image models bill per token: the prompt as text input, reference images as image input and the
pictures as image output (M-55, ADR-0065). The allowlist keeps only fields whose cost the hold
covers: streaming with partial images (100 more output tokens each), GIF and SVG output (frames
and an SVG model's own usage) and the fields the reference marks legacy are refused, never dropped.
Sources: developers.openai.com/api/reference/resources/images and
developers.openai.com/api/docs/guides/image-generation, read 2026-12-18.
"""

import re
import secrets
from collections.abc import Mapping

from spendgate.core.cost import Usage
from spendgate.core.image_sizes import AUTO, ImageCeilingError, image_count
from spendgate.core.media import image_file_type
from spendgate.providers.port import (
    CleanRequest,
    Json,
    Untranslatable,
    UpstreamResponse,
    bounded,
    count_of,
    load_json,
)

GENERATIONS = "/v1/images/generations"
EDITS = "/v1/images/edits"
ENDPOINTS = frozenset({GENERATIONS, EDITS})

_COMMON = frozenset(
    {
        "model", "prompt", "n", "size", "quality", "background", "output_format",
        "output_compression", "moderation", "user", "safety_identifier",
    }
)  # fmt: skip
_KEYS: Mapping[str, frozenset[str]] = {GENERATIONS: _COMMON, EDITS: _COMMON | {"input_fidelity"}}
_NOT_HELD = "changes what is billed and is not supported"
_REFUSED_WHY: Mapping[str, str] = {
    "stream": "is not supported for images (each partial image bills more output tokens)",
    "partial_images": "is not supported for images (each partial image bills more output tokens)",
    "response_format": "is a legacy field; GPT Image models always return base64",
    "style": "is a legacy field and is not supported",
    "complexity": _NOT_HELD,
    "svg": _NOT_HELD,
    "frame_count": _NOT_HELD,
    "frame_duration_ms": _NOT_HELD,
    "markup": "is not supported",
    "images": "must be sent as multipart image files",
}
_ENUMS: Mapping[str, frozenset[str]] = {
    "quality": frozenset({"low", "medium", "high", "xhigh", "max", AUTO}),
    "background": frozenset({"transparent", "opaque", AUTO}),
    "output_format": frozenset({"png", "jpeg", "webp"}),  # gif and svg bill beyond the image
    "moderation": frozenset({"low", AUTO}),
    "input_fidelity": frozenset({"high", "low"}),
}
_SIZE = re.compile(r"[1-9][0-9]{1,4}x[1-9][0-9]{1,4}")
_MAX_PROMPT = 32_000  # characters (reference: "The maximum length is 32000 characters")
_MAX_IMAGES = 16  # reference images on an edit ("up to 16 images")
_IMAGE_FILE = re.compile(r"image(\[(0|1[0-5]?|[2-9])\])?")
_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


def _refuse(param: str, why: str) -> Untranslatable:
    return Untranslatable(f"{param} {why}", param)  # the field's name, never its value


def _check_fields(endpoint: str, body: Mapping[str, Json]) -> None:
    for key, value in body.items():
        if key not in _KEYS[endpoint]:
            raise _refuse(key, _REFUSED_WHY.get(key, "is not supported"))
        allowed = _ENUMS.get(key)
        if allowed is not None and value not in allowed:
            raise _refuse(key, f"must be one of {', '.join(sorted(allowed))}")
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not 0 < len(prompt) <= _MAX_PROMPT:
        raise _refuse("prompt", f"must be 1 to {_MAX_PROMPT} characters")
    size = body.get("size", AUTO)
    if size != AUTO and not (isinstance(size, str) and _SIZE.fullmatch(size)):
        raise _refuse("size", "must be auto or WIDTHxHEIGHT")
    try:
        image_count(body.get("n"))
    except ImageCeilingError as exc:
        raise _refuse("n", str(exc).removeprefix("n ")) from exc
    compression = body.get("output_compression")
    if compression is not None and str(compression) not in {str(i) for i in range(101)}:
        raise _refuse("output_compression", "must be an integer from 0 to 100")


def _check_files(endpoint: str, files: Mapping[str, bytes]) -> None:
    if endpoint == GENERATIONS:
        if files:
            raise _refuse("image", "is for /v1/images/edits")
        return
    images = [name for name in files if name != "mask"]
    if not images or len(images) > _MAX_IMAGES:
        raise _refuse("image", f"needs 1 to {_MAX_IMAGES} image files")
    for name, data in files.items():
        if name != "mask" and not _IMAGE_FILE.fullmatch(name):
            raise _refuse(name, "is not an image edit file")
        if image_file_type(data) is None:
            raise _refuse(name, "must be a PNG, JPEG or WebP file")
    if "image" in files and len(images) > 1:
        raise _refuse("image", "send several images as image[] parts")


def check(endpoint: str, body: Mapping[str, Json], files: Mapping[str, bytes]) -> None:
    """The allowlist of an images endpoint; raises `Untranslatable`."""
    _check_fields(endpoint, body)
    _check_files(endpoint, files)


def rebuild(req: CleanRequest) -> dict[str, Json]:
    """The validated fields, without the model (added per deployment)."""
    allowed = _KEYS[req.endpoint] - {"model"}
    return {k: v for k, v in req.body.items() if k in allowed}


def _part(boundary: str, name: str, extra: str, data: bytes) -> bytes:
    head = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"{extra}\r\n\r\n'
    return head.encode() + data + b"\r\n"


def edit_form(fields: Mapping[str, Json], files: Mapping[str, bytes]) -> tuple[str, bytes]:
    """Content type and body of an edit: the fields, then each image (`image[]`) and the mask.

    The file name and type come from the bytes' signature, never from what the client sent.
    """
    boundary = secrets.token_hex(16)
    chunks = [_part(boundary, name, "", str(value).encode()) for name, value in fields.items()]
    for index, (name, data) in enumerate(files.items()):
        mime = image_file_type(data) or "application/octet-stream"
        field = "mask" if name == "mask" else "image[]"
        extra = f'; filename="{field[:5]}{index}.{_EXTENSIONS.get(mime, "bin")}"'
        chunks.append(_part(boundary, field, f"{extra}\r\nContent-Type: {mime}", data))
    chunks.append(f"--{boundary}--\r\n".encode())
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def _split(total: int, details: Json, *, dearer: str) -> tuple[int, int] | None:
    """(text, image) of a total by its details. Without a readable split, the whole total is
    taken as `dearer` ("text" or "image"); a split below the total gives the rest to `dearer`."""
    if details is None:
        return (total, 0) if dearer == "text" else (0, total)
    if not isinstance(details, Mapping):
        return None
    text, image = count_of(details.get("text_tokens", 0)), count_of(details.get("image_tokens", 0))
    if text is None or image is None:
        return None
    rest = max(total - text - image, 0)
    return (text + rest, image) if dearer == "text" else (text, image + rest)


def image_usage(response: UpstreamResponse) -> Usage | None:
    """`usage` of an images answer, text and image apart; None when it is missing or unreadable.

    Input without its split is taken as image input and output as image output, the dearer meter
    of each (image input USD 8 against text 5; text output is not priced at all).
    """
    body = load_json(response.body)
    usage = body.get("usage") if isinstance(body, Mapping) else None
    if not isinstance(usage, Mapping):
        return None
    total_in, total_out = count_of(usage.get("input_tokens")), count_of(usage.get("output_tokens"))
    if total_in is None or total_out is None:
        return None
    inputs = _split(total_in, usage.get("input_tokens_details"), dearer="image")
    outputs = _split(total_out, usage.get("output_tokens_details"), dearer="image")
    if inputs is None or outputs is None:
        return None
    return bounded(
        Usage(
            input_tokens=inputs[0],
            image_input_tokens=inputs[1],
            output_tokens=outputs[0],
            image_output_tokens=outputs[1],
        )
    )
