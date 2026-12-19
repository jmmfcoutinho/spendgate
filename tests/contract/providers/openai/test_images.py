"""The Images API on the OpenAI adapter: allowlists, the edit upload and usage (M-55, ADR-0065)."""

import json
from collections.abc import Mapping
from email import message_from_bytes
from email.message import Message

import pytest

from spendgate.core.cost import Usage
from spendgate.core.errors import ErrorCode
from spendgate.providers import openai_images as images
from spendgate.providers.azure_openai import AzureOpenAIProvider
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import (
    AuthMode,
    CleanRequest,
    Deployment,
    Json,
    UpstreamResponse,
)
from tests.contract.providers.azure_openai.conftest import deployment as azure_deployment
from tests.contract.providers.openai.conftest import SECRET, answer

PNG = b"\x89PNG\r\n\x1a\n" + bytes(32)
JPEG = b"\xff\xd8\xff\xe0" + bytes(32)
PROMPT: dict[str, Json] = {"model": "m", "prompt": "a red square"}


def refused(
    endpoint: str, body: Mapping[str, Json], files: Mapping[str, bytes] | None = None
) -> str | None:
    """The param of the refusal, else None."""
    req = CleanRequest(endpoint, "m", body, files=files or {})
    refusal = OpenAIProvider().validate(req)
    if refusal is None:
        return None
    assert refusal.code is ErrorCode.INVALID_REQUEST
    return refusal.param


@pytest.mark.parametrize(
    ("extra", "param"),
    [
        ({"stream": True}, "stream"),
        ({"partial_images": 2}, "partial_images"),
        ({"input_fidelity": "high"}, "input_fidelity"),
        ({"response_format": "url"}, "response_format"),
        ({"output_format": "gif"}, "output_format"),
        ({"surprise": 1}, "surprise"),
        ({"n": 11}, "n"),
        ({"output_compression": 101}, "output_compression"),
        ({"prompt": ""}, "prompt"),
        ({"prompt": "x" * 32_001}, "prompt"),
        ({"background": ["opaque"]}, "background"),  # a list is refused, not a crash
        ({"output_format": {"png": 1}}, "output_format"),
        ({"output_compression": "9" * 5_000}, "output_compression"),  # past `int`'s digit cap
    ],
)
def test_m55_a_field_outside_the_allowlist_or_its_range_is_refused_before_the_hold(
    extra: dict[str, Json], param: str
) -> None:
    assert refused(images.GENERATIONS, PROMPT | extra) == param


def test_m55_the_documented_generation_fields_are_accepted() -> None:
    body = PROMPT | {
        "n": 2, "size": "1536x1024", "quality": "high", "background": "opaque",
        "output_format": "webp", "output_compression": 80, "moderation": "low", "user": "u-1",
    }  # fmt: skip
    assert refused(images.GENERATIONS, body) is None


@pytest.mark.parametrize(
    ("files", "param"),
    [
        ({}, "image"),
        ({"image": b"not a picture"}, "image"),
        ({"image": PNG, "mask": JPEG}, "mask"),
        ({"image": PNG, "file": PNG}, "file"),
        ({f"image[{i}]": PNG for i in range(17)}, "image"),
        ({"image": PNG, "image[x]": PNG}, "image[x]"),
        ({"image": PNG, "image[\u00b2]": PNG}, "image[\u00b2]"),  # a superscript two is no index
    ],
)
def test_m55_an_edit_takes_1_to_16_pictures_and_a_png_mask(
    files: dict[str, bytes], param: str
) -> None:
    assert refused(images.EDITS, PROMPT | {"n": "1"}, files) == param


@pytest.mark.parametrize(
    "files",
    [
        {f"image[{i}]": PNG for i in range(16)},
        {"image": PNG, "image[0]": JPEG, "image[1]": PNG, "mask": PNG},
    ],
    ids=["16 pictures", "image and image[] together"],
)
def test_m55_an_edit_accepts_up_to_16_pictures_in_either_form(files: dict[str, bytes]) -> None:
    assert refused(images.EDITS, PROMPT | {"n": "1"}, files) is None
    assert len(images.pictures(files)) == len(files) - ("mask" in files)


def test_m55_generations_take_no_file() -> None:
    assert refused(images.GENERATIONS, PROMPT, {"image": PNG}) == "file"


def _form(req: CleanRequest) -> Message:
    sent = OpenAIProvider().translate(req, _deployment())
    head = f"Content-Type: {dict(sent.headers)['Content-Type']}\r\n\r\n".encode()
    return message_from_bytes(head + sent.body)


def _deployment() -> Deployment:
    return Deployment(
        "openai",
        "https://upstream.test",
        "gpt-image-2.6-flare",
        AuthMode.API_KEY,
        credential=SECRET,
    )


def test_m55_an_edit_is_sent_as_openais_client_sends_it() -> None:
    files = {"image[1]": JPEG, "image[0]": PNG, "mask": PNG}
    req = CleanRequest(images.EDITS, "m", PROMPT | {"quality": "low"}, files=files)
    parts = [p for p in _form(req).get_payload() if isinstance(p, Message)]
    sent = [
        (p.get_param("name", header="content-disposition"), p.get_filename(), p.get_payload())
        for p in parts
    ]
    fields = {name: value for name, file, value in sent if file is None}
    assert fields == {"model": "gpt-image-2.6-flare", "prompt": "a red square", "quality": "low"}
    # The pictures in their order as `image[]`, then the mask, each named for its own bytes.
    uploads = [(name, file) for name, file, _ in sent if file is not None]
    assert uploads == [("image[]", "image.png"), ("image[]", "image.jpeg"), ("mask", "mask.png")]


def test_m55_a_generation_is_sent_as_json_for_the_deployment_model() -> None:
    req = CleanRequest(images.GENERATIONS, "m", PROMPT | {"size": "1024x1024"})
    sent = OpenAIProvider().translate(req, _deployment())
    assert sent.url == "https://upstream.test/v1/images/generations"
    assert json.loads(sent.body) == PROMPT | {"size": "1024x1024", "model": "gpt-image-2.6-flare"}


def test_m55_a_recorded_answer_gives_the_tokens_openai_billed() -> None:
    req = CleanRequest(images.GENERATIONS, "m", PROMPT)
    found = OpenAIProvider().usage(req, answer("images_generation_live.json"))
    assert found == Usage(input_tokens=14, image_input_tokens=0, image_output_tokens=824)


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({"input_tokens": 50, "output_tokens": 9, "input_tokens_details": {"text_tokens": 20}},
         Usage(input_tokens=20, image_input_tokens=30, image_output_tokens=9)),
        ({"input_tokens": 50, "output_tokens": 9}, Usage(image_input_tokens=50,
                                                         image_output_tokens=9)),
        ({"input_tokens": 50, "output_tokens": 9,
          "input_tokens_details": {"text_tokens": 80, "image_tokens": 70}},
         Usage(input_tokens=50, image_input_tokens=70, image_output_tokens=9)),
        ({"input_tokens": 5}, None),
        ({"input_tokens": -1, "output_tokens": 9}, None),
        ({"input_tokens": 5, "output_tokens": True}, None),
        ({"input_tokens": 5, "output_tokens": 9, "input_tokens_details": []}, None),
        ("usage", None),
    ],
)  # fmt: skip
def test_m55_usage_is_read_on_the_safe_side(usage: Json, expected: Usage | None) -> None:
    # Input not called text is a picture's (the dearer meter); unreadable usage is no usage.
    body = json.dumps({"data": [], "usage": usage}).encode()
    req = CleanRequest(images.GENERATIONS, "m", PROMPT)
    assert OpenAIProvider().usage(req, UpstreamResponse(200, {}, body)) == expected


@pytest.mark.parametrize("endpoint", sorted(images.ENDPOINTS))
def test_m55_azure_openai_refuses_the_images_endpoints(endpoint: str) -> None:
    files = {"image": PNG} if endpoint == images.EDITS else {}
    req = CleanRequest(endpoint, "m", PROMPT, files=files)
    refusal = AzureOpenAIProvider().validate(req)
    assert refusal is not None
    assert refusal.param == "endpoint"
    assert azure_deployment().provider == "azure_openai"
