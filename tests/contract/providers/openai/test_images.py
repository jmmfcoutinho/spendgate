"""The OpenAI Images API adapter (M-55, ADR-0065): allowlist, upstream body, usage and secrets.

The request fields and usage shape follow developers.openai.com/api/reference/resources/images,
read 2026-12-18; the answers here are written from that reference, not recorded.
"""

import json
from collections.abc import Mapping

import pytest

from spendgate.core.cost import Usage
from spendgate.core.errors import Refusal
from spendgate.pipeline.multipart import parse_multipart
from spendgate.providers.azure_openai import AzureOpenAIProvider
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import (
    AuthMode,
    CleanRequest,
    Deployment,
    Json,
    UpstreamResponse,
)
from tests.contract.providers.openai.conftest import SECRET

GENERATIONS, EDITS = "/v1/images/generations", "/v1/images/edits"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(16)
JPEG = b"\xff\xd8\xff\xe0" + bytes(16)
DEPLOYMENT = Deployment("openai", "https://api.openai.com", "gpt-image-2", credential=SECRET)


def generation(**fields: Json) -> CleanRequest:
    body: dict[str, Json] = {"model": "img", "prompt": "a red fox", "size": "1024x1024"}
    return CleanRequest(GENERATIONS, "img", body | fields)


def edit(files: Mapping[str, bytes], **fields: Json) -> CleanRequest:
    body: dict[str, Json] = {"model": "img", "prompt": "add a hat", "size": "1024x1024"}
    return CleanRequest(EDITS, "img", body | fields, files=files)


def refusal_of(req: CleanRequest) -> Refusal:
    refusal = OpenAIProvider().validate(req)
    assert refusal is not None
    return refusal


def answer(usage: object) -> UpstreamResponse:
    body = {"created": 1, "data": [{"b64_json": "aW1n"}], "usage": usage}
    return UpstreamResponse(200, {}, json.dumps(body).encode())


# --- allowlist ---------------------------------------------------------------------------------


def test_a_generation_with_documented_fields_is_accepted() -> None:
    extra: dict[str, Json] = {
        "n": 2, "quality": "high", "background": "opaque", "output_format": "webp",
        "output_compression": 80, "moderation": "low", "safety_identifier": "u-1",
    }  # fmt: skip
    assert OpenAIProvider().validate(generation(**extra)) is None


@pytest.mark.parametrize(
    "field",
    ["stream", "partial_images", "response_format", "style", "complexity", "svg", "frame_count",
     "frame_duration_ms", "markup", "images", "input_fidelity", "unknown"],
)  # fmt: skip
def test_m55_fields_that_bill_beyond_the_hold_are_refused_by_name(field: str) -> None:
    assert refusal_of(generation(**{field: True})).param == field


@pytest.mark.parametrize(
    ("field", "value"),
    [("output_format", "gif"), ("output_format", "svg"), ("quality", "ultra"), ("n", 11),
     ("n", 0), ("size", "big"), ("size", "1024"), ("output_compression", 101),
     ("background", "glass"), ("prompt", ""), ("prompt", "x" * 32_001)],
)  # fmt: skip
def test_m55_bad_values_are_refused_naming_the_field(field: str, value: Json) -> None:
    assert refusal_of(generation(**{field: value})).param == field


def test_m55_an_edit_takes_1_to_16_png_jpeg_or_webp_images_and_a_mask() -> None:
    ok = {"image[0]": PNG, "image[1]": JPEG, "mask": PNG}
    assert OpenAIProvider().validate(edit(ok, input_fidelity="high")) is None
    assert OpenAIProvider().validate(edit({"image": PNG})) is None
    many = {f"image[{i}]": PNG for i in range(17)}
    for files, param in (
        ({}, "image"),
        ({"mask": PNG}, "image"),
        (many, "image"),
        ({"image[0]": b"GIF89a....."}, "image[0]"),
        ({"image[0]": PNG, "photo": PNG}, "photo"),
        ({"image": PNG, "image[0]": PNG}, "image"),
    ):
        assert refusal_of(edit(files)).param == param


def test_a_generation_carries_no_files() -> None:
    req = CleanRequest(GENERATIONS, "img", generation().body, files={"image": PNG})
    assert refusal_of(req).param == "image"


def test_m55_azure_openai_refuses_the_images_endpoints() -> None:
    refusal = AzureOpenAIProvider().validate(generation())
    assert refusal is not None and refusal.param == "endpoint"


# --- upstream body -----------------------------------------------------------------------------


def test_a_generation_is_sent_as_json_with_the_deployments_model() -> None:
    up = OpenAIProvider().translate(generation(n=2), DEPLOYMENT)
    assert up.url == "https://api.openai.com/v1/images/generations"
    assert up.headers["Authorization"] == f"Bearer {SECRET}"
    sent = json.loads(up.body)
    assert sent == {"model": "gpt-image-2", "prompt": "a red fox", "size": "1024x1024", "n": 2}
    assert "service_tier" not in sent  # tiers are a chat and Responses matter


def test_an_edit_is_sent_as_multipart_with_files_named_and_typed_from_their_bytes() -> None:
    req = edit({"image[0]": PNG, "image[1]": JPEG, "mask": PNG}, n="2")
    up = OpenAIProvider().translate(req, DEPLOYMENT)
    assert up.url == "https://api.openai.com/v1/images/edits"
    content_type = up.headers["Content-Type"]
    assert content_type.startswith("multipart/form-data; boundary=")
    body = up.body.decode("latin-1")
    assert 'name="image[]"; filename="image0.png"\r\nContent-Type: image/png' in body
    assert 'name="image[]"; filename="image1.jpg"\r\nContent-Type: image/jpeg' in body
    assert 'name="mask"; filename="mask2.png"\r\nContent-Type: image/png' in body
    parsed = parse_multipart(content_type, up.body)
    assert not isinstance(parsed, Refusal)
    fields, files = parsed
    assert fields == {"model": "gpt-image-2", "prompt": "add a hat", "size": "1024x1024", "n": "2"}
    assert list(files.values()) == [PNG, JPEG, PNG]
    assert len(up.body) <= req.max_sent_bytes


def test_no_secret_in_the_repr_of_an_images_request() -> None:
    up = OpenAIProvider().translate(generation(), DEPLOYMENT)
    assert SECRET not in repr(up) and SECRET not in repr(DEPLOYMENT)
    other = Deployment("openai", "https://x.test", "m", AuthMode.API_KEY, credential=SECRET)
    assert SECRET not in repr(other)


# --- usage -------------------------------------------------------------------------------------


def usage_of(usage: object) -> Usage | None:
    return OpenAIProvider().usage(generation(), answer(usage))


def test_m55_usage_is_read_text_and_image_apart() -> None:
    usage = {
        "input_tokens": 1_550, "input_tokens_details": {"text_tokens": 14, "image_tokens": 1_536},
        "output_tokens": 1_629, "output_tokens_details": {"image_tokens": 1_629, "text_tokens": 0},
        "total_tokens": 3_179,
    }  # fmt: skip
    assert usage_of(usage) == Usage(
        input_tokens=14, image_input_tokens=1_536, image_output_tokens=1_629
    )


def test_m55_totals_without_their_split_are_booked_as_image_tokens_the_dearer_meter() -> None:
    assert usage_of({"input_tokens": 50, "output_tokens": 70}) == Usage(
        image_input_tokens=50, image_output_tokens=70
    )
    short = {"input_tokens": 50, "input_tokens_details": {"text_tokens": 10, "image_tokens": 30}}
    assert usage_of(short | {"output_tokens": 0}) == Usage(input_tokens=10, image_input_tokens=40)


def test_m55_text_output_is_reported_so_it_charges_the_hold() -> None:
    usage = {"input_tokens": 5, "output_tokens": 9, "output_tokens_details": {"text_tokens": 4}}
    assert usage_of(usage) == Usage(image_input_tokens=5, output_tokens=4, image_output_tokens=5)


@pytest.mark.parametrize(
    "usage",
    [None, {}, {"input_tokens": 5}, {"input_tokens": -1, "output_tokens": 1},
     {"input_tokens": 5, "output_tokens": "9"},
     {"input_tokens": 5, "output_tokens": 9, "input_tokens_details": []},
     {"input_tokens": 5, "output_tokens": 9, "output_tokens_details": {"image_tokens": None}}],
)  # fmt: skip
def test_m55_missing_or_unreadable_usage_is_none_so_the_hold_is_charged(usage: object) -> None:
    assert usage_of(usage) is None


def test_m55_an_answer_that_is_not_json_has_no_usage() -> None:
    assert OpenAIProvider().usage(generation(), UpstreamResponse(200, {}, b"not json")) is None
