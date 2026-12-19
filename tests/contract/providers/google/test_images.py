"""Gemini image models behind the OpenAI Images shape: request, answer and usage (M-56, ADR-0066).

The live fixtures were recorded on 2026-12-19 (docs/reviews/live-gemini-images-2026-12-19.md), with
the picture bytes, thought signatures and ids replaced by fakes. Prices are the bundled entries'.
"""

import json
from dataclasses import replace

import pytest

from spendgate.core.cost import Usage, actual_cost
from spendgate.core.media import ImageData
from spendgate.providers.port import CleanRequest, Json, Untranslatable, UpstreamResponse
from tests.contract.providers.google.helpers import (
    catalog,
    dig,
    fixture,
    gemini_deployment,
    provider,
    sent,
    vertex_deployment,
)

GENERATIONS, EDITS = "/v1/images/generations", "/v1/images/edits"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(16)
JPEG = b"\xff\xd8\xff" + bytes(16)
RECORDED_MS = 1_797_638_400_000  # 2026-12-19T00:00Z
FAKE_PICTURE = "/9j/4AAQSkZJRgABAQAAAQABAAD/2Q=="


def image_request(
    body: dict[str, Json],
    files: dict[str, bytes] | None = None,
    *,
    endpoint: str = GENERATIONS,
    ceiling: int = 2144,
) -> CleanRequest:
    return CleanRequest(
        endpoint, "picture", body, files=files or {}, output_ceiling=ceiling, created=7
    )


def upstream(req: CleanRequest, model: str = "gemini-3.1-flash-lite-image") -> dict[str, Json]:
    p = provider()
    up = p.translate(replace(req, wire=p.render(req).wire), gemini_deployment(model))
    assert up.url.endswith(f"/v1beta/models/{model}:generateContent")
    return sent(up.body)


def test_m56_a_generation_asks_for_a_picture_capped_at_the_held_ceiling() -> None:
    body = upstream(image_request({"prompt": "a red circle", "size": "1K", "aspect_ratio": "16:9"}))
    assert body == {
        "contents": [{"role": "user", "parts": [{"text": "a red circle"}]}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "maxOutputTokens": 2144,
            "imageConfig": {"aspectRatio": "16:9", "imageSize": "1K"},
        },
    }


def test_m56_a_size_left_to_the_model_is_not_sent_and_the_cap_still_is() -> None:
    config = dig(upstream(image_request({"prompt": "x", "size": "auto"})), "generationConfig")
    assert config == {"responseModalities": ["IMAGE"], "maxOutputTokens": 2144}


def test_m56_a_missing_ceiling_is_never_sent_unbounded() -> None:
    req = replace(image_request({"prompt": "x"}), output_ceiling=None)
    with pytest.raises(Untranslatable):
        provider().render(req)


def test_m56_an_edit_sends_each_picture_inline_in_its_order_counted_as_a_picture() -> None:
    files = {"image[1]": JPEG, "image": PNG, "image[0]": PNG}
    req = image_request({"prompt": "edit"}, files, endpoint=EDITS)
    rendered = provider().render(req)
    parts = dig(rendered.body, "contents", 0, "parts")  # type: ignore[arg-type]
    assert isinstance(parts, list) and len(parts) == 4
    kinds = [dig(p, "inlineData", "mimeType") for p in parts[1:]]
    assert kinds == ["image/png", "image/png", "image/jpeg"]
    assert all(isinstance(dig(p, "inlineData", "data"), ImageData) for p in parts[1:])


@pytest.mark.parametrize(
    ("body", "files", "param"),
    [
        ({"prompt": "x", "stream": True}, {}, "stream"),
        ({"prompt": "x", "output_format": "png"}, {}, "output_format"),
        ({"prompt": "x", "background": "transparent"}, {}, "background"),
        ({"prompt": "x", "response_format": "url"}, {}, "response_format"),
        ({"prompt": "x", "thinking_level": "high"}, {}, "thinking_level"),
        ({"prompt": "x", "aspect_ratio": "7:3"}, {}, "aspect_ratio"),
        ({"prompt": ""}, {}, "prompt"),
        ({"prompt": "x"}, {"file": PNG}, "file"),
    ],
)
def test_m56_fields_the_hold_does_not_read_are_refused(
    body: dict[str, Json], files: dict[str, bytes], param: str
) -> None:
    with pytest.raises(Untranslatable) as refused:
        provider().render(image_request(body, files))
    assert refused.value.refusal.param == param


@pytest.mark.parametrize(
    ("files", "param"),
    [
        ({"image": PNG, "mask": PNG}, "mask"),
        ({"image": b"GIF89a" + bytes(8)}, "image"),
        ({}, "image"),
        ({f"image[{i}]": PNG for i in range(15)}, "image"),
        ({"image[x]": PNG}, "image[x]"),
    ],
)
def test_m56_an_edit_takes_one_to_fourteen_pictures_and_no_mask(
    files: dict[str, bytes], param: str
) -> None:
    with pytest.raises(Untranslatable) as refused:
        provider().render(image_request({"prompt": "x"}, files, endpoint=EDITS))
    assert refused.value.refusal.param == param


def test_m56_images_are_refused_on_vertex_ai() -> None:
    req = image_request({"prompt": "x"})
    p = provider()
    with pytest.raises(Untranslatable):
        p.translate(replace(req, wire=p.render(req).wire), vertex_deployment())


def test_m56_both_image_endpoints_pass_validation_and_others_do_not() -> None:
    assert provider().validate(image_request({"prompt": "x"})) is None
    assert provider().validate(image_request({"prompt": "x"}, endpoint=EDITS)) is None
    other = replace(image_request({"prompt": "x"}), endpoint="/v1/embeddings")
    assert provider().validate(other) is not None


@pytest.mark.parametrize(
    ("name", "model", "usage", "nano"),
    [
        # 9 x 250 + 1,448 x 30,000 (the 328 the details do not call IMAGE at the picture price)
        (
            "gemini_image_lite_1k_live_20261219.json",
            "gemini-3.1-flash-lite-image",
            Usage(input_tokens=9, image_output_tokens=1448),
            43_442_250,
        ),
        # 9 x 1,500 + 735 thoughts x 7,500 + 1,256 x 30,000
        (
            "gemini_image_nb21_1k_live_20261219.json",
            "gemini-nano-banana-2.1",
            Usage(
                input_tokens=9, output_tokens=735, reasoning_tokens=735, image_output_tokens=1256
            ),
            43_206_000,
        ),
        # 9 x 500 + 1,030 x 60,000
        (
            "gemini_image_flash_512_live_20261219.json",
            "gemini-3.1-flash-image",
            Usage(input_tokens=9, image_output_tokens=1030),
            61_804_500,
        ),
        # Stopped at a 600-token cap, no picture: 9 x 1,500 + 398 x 7,500 + 112 x 30,000
        (
            "gemini_image_nb21_capped_live_20261219.json",
            "gemini-nano-banana-2.1",
            Usage(input_tokens=9, output_tokens=398, reasoning_tokens=398, image_output_tokens=112),
            6_358_500,
        ),
    ],
)
def test_m56_a_live_answer_is_charged_its_usage_with_unattributed_output_as_picture(
    name: str, model: str, usage: Usage, nano: int
) -> None:
    got = provider().usage(image_request({"prompt": "x"}), UpstreamResponse(200, {}, fixture(name)))
    assert got == usage
    entry = catalog().lookup("google", model, RECORDED_MS)
    assert actual_cost(entry, usage).nano == nano


def test_m56_the_answer_is_an_openai_images_answer() -> None:
    raw = fixture("gemini_image_nb21_1k_live_20261219.json")
    req = image_request({"prompt": "x"})
    body = json.loads(provider().response(req, UpstreamResponse(200, {}, raw)).body)
    assert body == {
        "created": 7,
        "data": [{"b64_json": FAKE_PICTURE}],
        "output_format": "jpeg",
        "usage": {
            "input_tokens": 9,
            "output_tokens": 1991,
            "total_tokens": 2000,
            "input_tokens_details": {"text_tokens": 9, "image_tokens": 0},
        },
    }


def test_m56_an_answer_without_a_picture_gives_empty_data_and_is_still_charged() -> None:
    raw = fixture("gemini_image_nb21_capped_live_20261219.json")
    body = json.loads(
        provider().response(image_request({"prompt": "x"}), UpstreamResponse(200, {}, raw)).body
    )
    assert body["data"] == []
    assert body["usage"]["output_tokens"] == 510


def _answer(meta: dict[str, Json], *, picture: bool = True) -> UpstreamResponse:
    parts: list[Json] = (
        [{"inlineData": {"mimeType": "image/png", "data": "AAAA"}}] if picture else []
    )
    chunk = {
        "candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}],
        "usageMetadata": meta,
    }
    return UpstreamResponse(200, {}, json.dumps(chunk).encode())


@pytest.mark.parametrize(
    "meta",
    [
        {"promptTokenCount": 9},  # a picture was made, its count is missing
        {"candidatesTokenCount": 1120},  # no prompt count
        {"promptTokenCount": 9, "candidatesTokenCount": 1120, "candidatesTokensDetails": {}},
        {
            "promptTokenCount": 9,
            "candidatesTokenCount": 1120,
            "candidatesTokensDetails": [{"modality": "TEXT", "tokenCount": -1}],
        },
        {"promptTokenCount": 9, "candidatesTokenCount": 1120, "totalTokenCount": 2000},
    ],
)
def test_m56_unreadable_usage_is_charged_the_full_hold(meta: dict[str, Json]) -> None:
    assert provider().usage(image_request({"prompt": "x"}), _answer(meta)) is None


def test_m56_only_output_the_details_call_text_is_charged_at_the_text_price() -> None:
    meta: dict[str, Json] = {
        "promptTokenCount": 9,
        "candidatesTokenCount": 1200,
        "candidatesTokensDetails": [{"modality": "TEXT", "tokenCount": 30}],
    }
    got = provider().usage(image_request({"prompt": "x"}), _answer(meta))
    assert got == Usage(input_tokens=9, output_tokens=30, image_output_tokens=1170)


@pytest.mark.parametrize(
    "details",
    [
        [{"modality": "IMAGE", "tokenCount": 1120}, {"modality": "TEXT", "tokenCount": 5000}],
        [{"modality": "IMAGE", "tokenCount": 1300}],  # more pictures than candidates
    ],
)
def test_m56_details_that_add_up_to_more_than_the_candidates_cost_the_full_hold(
    details: list[Json],
) -> None:
    meta: dict[str, Json] = {
        "promptTokenCount": 9,
        "candidatesTokenCount": 1200,
        "candidatesTokensDetails": details,
    }
    assert provider().usage(image_request({"prompt": "x"}), _answer(meta)) is None


def test_m56_thoughts_that_carry_a_picture_are_charged_at_the_picture_price() -> None:
    thought = {"inlineData": {"mimeType": "image/png", "data": "AAAA"}, "thought": True}
    final = {"inlineData": {"mimeType": "image/png", "data": "BBBB"}}
    chunk = {
        "candidates": [{"content": {"parts": [thought, final]}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": 9,
            "candidatesTokenCount": 1120,
            "thoughtsTokenCount": 700,
            "candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 1120}],
        },
    }
    raw = UpstreamResponse(200, {}, json.dumps(chunk).encode())
    got = provider().usage(image_request({"prompt": "x"}), raw)
    assert got == Usage(input_tokens=9, image_output_tokens=1820)
    body = json.loads(provider().response(image_request({"prompt": "x"}), raw).body)
    assert body["data"] == [{"b64_json": "BBBB"}]  # the thought picture is not the answer
