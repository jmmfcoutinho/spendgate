"""Gemini image models through the gateway: held at the cap sent, charged by usage (M-56, ADR-0066).

The test entry carries the bundled `gemini-3.1-flash-lite-image` prices (0.25 input, 1.50 text and
thinking out, 30 picture out per 1M tokens: 250, 1,500 and 30,000 nano-USD a token) and sizes. The
upstream answers are the live fixtures recorded on 2026-12-19, with fake picture bytes.
"""

from pathlib import Path

from tests.fakes import Script
from tests.integration.harness import MODELS, Stack, async_test, open_stack

GENERATIONS, EDITS = "/v1/images/generations", "/v1/images/edits"
FIXTURES = Path(__file__).parents[1] / "contract" / "providers" / "google" / "fixtures"
LITE_1K = (FIXTURES / "gemini_image_lite_1k_live_20261219.json").read_bytes()
PNG = b"\x89PNG\r\n\x1a\n" + bytes(64)
ROUTES = (
    MODELS
    + """\
  banana:
    catalog_id: google/gemini-image-test
    deployments: [{provider: google, base_url: "https://google.upstream.test"}]
  banana-1k:
    catalog_id: google/gemini-image-test
    deployments: [{provider: google, base_url: "https://google.upstream.test"}]
    image_defaults: {size: 1K}
"""
)
PRICES = """\
  - id: google/gemini-image-test
    mode: image
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    meters: {input_per_mtok: "0.25", output_per_mtok: "1.5", image_output_per_mtok: "30"}
    limits:
      image_output: {sizes: {1K: 1120, 2K: 1680}, extra_tokens: 1024}
      max_image_tokens: 1400
"""
TEXT, PICTURE_OUT = 250, 30_000  # nano-USD a token
PROMPT = "A red circle on a white background."
SOME_PROMPT = 200 * TEXT  # more than this short prompt can be held at


async def _row_of_last(s: Stack) -> tuple[int, int]:
    """(hold, charge) of the last settled call, nano."""
    (row,) = await s.ledger.get_calls(s.observer.settled[-1].request_id)
    return row.hold_nano, row.charged_nano


@async_test
async def test_m56_a_gemini_generation_is_held_at_the_cap_sent_and_charged_its_usage(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(body=LITE_1K))
        resp = await s.post(GENERATIONS, {"model": "banana", "prompt": PROMPT, "size": "1K"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"][0]["b64_json"]
        hold, charged = await _row_of_last(s)
        cap = 1120 + 1024
        assert cap * PICTURE_OUT < hold < cap * PICTURE_OUT + SOME_PROMPT
        # 9 prompt tokens, 1,448 output (1,120 called IMAGE, the rest unattributed): all at the
        # picture price.
        assert charged == 9 * TEXT + 1448 * PICTURE_OUT
        (sent,) = s.fake.requests
        assert sent.path.endswith("/models/gemini-image-test:generateContent")
        config = sent.json()["generationConfig"]
        assert config == {
            "responseModalities": ["IMAGE"],
            "maxOutputTokens": cap,
            "imageConfig": {"imageSize": "1K"},
        }


@async_test
async def test_m56_an_edit_holds_each_reference_picture_and_sends_it_inline(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(body=LITE_1K))
        files = [("image[]", (f"{i}.png", PNG, "image/png")) for i in range(2)]
        form = {"model": "banana", "prompt": PROMPT, "aspect_ratio": "4:3"}
        headers = {"Authorization": f"Bearer {s.secret}"}
        resp = await s.client.post(EDITS, files=files, data=form, headers=headers)
        assert resp.status_code == 200, resp.text
        hold, _ = await _row_of_last(s)
        held = 2 * 1400 * TEXT + (1680 + 1024) * PICTURE_OUT  # the size left to the model: 2K
        assert held < hold < held + SOME_PROMPT
        (sent,) = s.fake.requests
        parts = sent.json()["contents"][0]["parts"]  # type: ignore[index]
        kinds = [p.get("inlineData", {}).get("mimeType") for p in parts]
        assert kinds == [None, "image/png", "image/png"]


@async_test
async def test_m56_a_route_default_size_is_sent_and_held(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(body=LITE_1K))
        resp = await s.post(GENERATIONS, {"model": "banana-1k", "prompt": PROMPT})
        assert resp.status_code == 200, resp.text
        hold, _ = await _row_of_last(s)
        assert hold < (1120 + 1024) * PICTURE_OUT + SOME_PROMPT
        (sent,) = s.fake.requests
        assert sent.json()["generationConfig"]["imageConfig"] == {"imageSize": "1K"}  # type: ignore[index]


@async_test
async def test_m56_what_the_hold_cannot_bound_is_refused_before_contact(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        for body, status, code in (
            ({"size": "4K"}, 404, "model_not_priced"),  # a size the entry does not price
            ({"n": 2}, 400, "invalid_request"),
            ({"quality": "high"}, 400, "invalid_request"),
            ({"output_format": "png"}, 400, "invalid_request"),
            ({"stream": True}, 400, "invalid_request"),
        ):
            resp = await s.post(GENERATIONS, {"model": "banana", "prompt": PROMPT, **body})
            assert resp.status_code == status, (body, resp.text)
            assert resp.json()["error"]["code"] == code, body
        s.fake.assert_no_contact()


@async_test
async def test_m56_an_answer_without_readable_usage_is_charged_the_full_hold(
    tmp_path: Path,
) -> None:
    unreadable = LITE_1K.replace(b'"candidatesTokenCount": 1448,', b"")
    assert unreadable != LITE_1K
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(body=unreadable))
        resp = await s.post(GENERATIONS, {"model": "banana", "prompt": PROMPT, "size": "1K"})
        assert resp.status_code == 200, resp.text
        hold, charged = await _row_of_last(s)
        assert charged == hold
