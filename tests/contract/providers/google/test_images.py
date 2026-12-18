"""The OpenAI images shape over a Gemini image model's generateContent (M-55, ADR-0065).

Request fields, `imageConfig` and `usageMetadata` follow aistudio.google.com/api-reference/
generate-content and /docs/image-generation, read 2026-12-18; the answers here are written from
that reference, not recorded.
"""

import base64
import json

import pytest

from spendgate.core.cost import Usage
from spendgate.core.media import ImageData
from spendgate.providers.port import CleanRequest, Json, Untranslatable, UpstreamResponse
from tests.contract.providers.google.helpers import (
    API_KEY,
    dig,
    gemini_deployment,
    provider,
    sent,
)

GENERATIONS, EDITS = "/v1/images/generations", "/v1/images/edits"
LIMIT = 65_536
PNG = b"\x89PNG\r\n\x1a\n" + bytes(16)
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + bytes(8)
PICTURE = base64.b64encode(PNG).decode()


def images(
    endpoint: str = GENERATIONS, files: dict[str, bytes] | None = None, **fields: Json
) -> CleanRequest:
    body: dict[str, Json] = {"model": "nano", "prompt": "a red fox", **fields}
    return CleanRequest(endpoint, "nano", body, files=files or {}, output_ceiling=LIMIT, created=7)


def upstream(req: CleanRequest) -> dict[str, Json]:
    up = provider().translate(req, gemini_deployment("gemini-nano-banana-3"))
    assert up.url.endswith("/v1beta/models/gemini-nano-banana-3:generateContent")
    assert up.headers["x-goog-api-key"] == API_KEY and API_KEY not in repr(up)
    return sent(up.body)


def chunk(parts: list[Json], meta: Json) -> dict[str, Json]:
    candidate: Json = {"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}
    return {"candidates": [candidate], "usageMetadata": meta}


IMAGE_PART: Json = {"inlineData": {"mimeType": "image/png", "data": PICTURE}}
META: dict[str, Json] = {
    "promptTokenCount": 12,
    "candidatesTokenCount": 1_700,
    "thoughtsTokenCount": 300,
    "totalTokenCount": 2_012,
    "candidatesTokensDetails": [
        {"modality": "IMAGE", "tokenCount": 1_680},
        {"modality": "TEXT", "tokenCount": 20},
    ],
}


def answer(body: Json) -> UpstreamResponse:
    return UpstreamResponse(200, {}, json.dumps(body).encode())


# --- request -----------------------------------------------------------------------------------


def test_m55_a_generation_becomes_one_user_turn_with_image_output_and_the_held_limit() -> None:
    out = upstream(images(size="2K", aspect_ratio="16:9", user="u-1"))
    assert out["contents"] == [{"role": "user", "parts": [{"text": "a red fox"}]}]
    assert out["generationConfig"] == {
        "responseModalities": ["TEXT", "IMAGE"],
        "maxOutputTokens": LIMIT,  # the ceiling the hold was sized with, alone (M-15)
        "imageConfig": {"imageSize": "2K", "aspectRatio": "16:9"},
    }


def test_m55_an_edit_sends_its_reference_images_inline_typed_from_their_bytes() -> None:
    req = images(EDITS, {"image[0]": PNG, "image[1]": WEBP})
    parts = dig(upstream(req), "contents", 0, "parts")
    assert parts == [
        {"text": "a red fox"},
        {"inlineData": {"mimeType": "image/png", "data": PICTURE}},
        {"inlineData": {"mimeType": "image/webp", "data": base64.b64encode(WEBP).decode()}},
    ]


def test_m55_the_rendered_reference_images_are_counted_as_images() -> None:
    rendered = provider().render(images(EDITS, {"image[0]": PNG}))
    data = dig(rendered.body, "contents", 0, "parts", 1, "inlineData", "data")  # type: ignore[arg-type]
    assert isinstance(data, ImageData)


@pytest.mark.parametrize(
    ("fields", "param"),
    [({"quality": "high"}, "quality"), ({"background": "opaque"}, "background"),
     ({"output_format": "png"}, "output_format"), ({"n": 2}, "n"), ({"n": 0}, "n"),
     ({"size": "1024x1024"}, "size"), ({"size": "2k"}, "size"),
     ({"aspect_ratio": "7:5"}, "aspect_ratio"),
     ({"prompt": ""}, "prompt"), ({"stream": True}, "stream")],
)  # fmt: skip
def test_m55_what_gemini_does_not_take_is_refused_by_name(
    fields: dict[str, Json], param: str
) -> None:
    with pytest.raises(Untranslatable) as refused:
        provider().render(images(GENERATIONS, None, **fields))
    assert refused.value.refusal.param == param


@pytest.mark.parametrize(
    ("endpoint", "files", "param"),
    [(EDITS, {}, "image"), (GENERATIONS, {"image": PNG}, "image"),
     (EDITS, {"image": PNG, "mask": PNG}, "mask"), (EDITS, {"image[0]": b"GIF89a"}, "image[0]"),
     (EDITS, {f"image[{i}]": PNG for i in range(15)}, "image")],
)  # fmt: skip
def test_m55_edit_files_gemini_cannot_take_are_refused(
    endpoint: str, files: dict[str, bytes], param: str
) -> None:
    with pytest.raises(Untranslatable) as refused:
        provider().render(images(endpoint, files))
    assert refused.value.refusal.param == param


def test_an_images_request_without_a_held_ceiling_is_never_sent() -> None:
    req = CleanRequest(GENERATIONS, "nano", {"prompt": "x"})
    with pytest.raises(Untranslatable):
        provider().translate(req, gemini_deployment())


# --- answer and usage --------------------------------------------------------------------------


def test_m55_the_answer_is_an_openai_images_answer_with_the_usage_split() -> None:
    thought: Json = {
        "inlineData": {"mimeType": "image/png", "data": "dGhvdWdodA=="},
        "thought": True,
    }
    body = chunk([{"text": "Here you go"}, thought, IMAGE_PART], META)
    resp = provider().response(images(), answer(body))
    assert json.loads(resp.body) == {
        "created": 7,
        "data": [{"b64_json": PICTURE}],  # thought images are not the answer
        "usage": {
            "input_tokens": 12,
            "output_tokens": 2_000,
            "total_tokens": 2_012,
            "output_tokens_details": {"text_tokens": 320, "image_tokens": 1_680},
        },
    }


def test_m55_usage_books_image_tokens_apart_from_text_and_thinking() -> None:
    usage = provider().usage(images(), answer(chunk([IMAGE_PART], META)))
    assert usage == Usage(
        input_tokens=12, output_tokens=320, reasoning_tokens=300, image_output_tokens=1_680
    )


@pytest.mark.parametrize(
    "details",
    [None, "IMAGE", [{"modality": "IMAGE"}], [{"modality": "IMAGE", "tokenCount": -1}]],
)
def test_m55_without_a_readable_split_every_candidate_token_is_an_image_token(
    details: Json,
) -> None:
    meta = META | {"candidatesTokensDetails": details}
    usage = provider().usage(images(), answer(chunk([IMAGE_PART], meta)))
    assert usage == Usage(
        input_tokens=12, output_tokens=300, reasoning_tokens=300, image_output_tokens=1_700
    )


def test_m55_image_tokens_above_the_candidates_are_all_booked() -> None:
    meta = META | {"candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 1_800}]}
    usage = provider().usage(images(), answer(chunk([IMAGE_PART], meta)))
    assert usage is not None and usage.image_output_tokens == 1_800
    assert usage.output_tokens == 300  # the thoughts; no candidate token is left as text


def test_m55_an_image_answer_without_a_candidates_count_is_unreadable() -> None:
    meta = {"promptTokenCount": 12}
    assert provider().usage(images(), answer(chunk([IMAGE_PART], meta))) is None
    assert provider().usage(images(), answer({"candidates": []})) is None
