"""GPT Image through the gateway: held by OpenAI's token rule, charged by usage (M-55, ADR-0065).

The test entries carry the bundled GPT Image 2.6 and gpt-image-2 parameters and prices: text input
5, picture input 8 and picture output 30 USD per 1M tokens, that is 5,000, 8,000 and 30,000 nano-USD
a token.
"""

import io
import logging
from pathlib import Path

import httpx

from spendgate.core.estimate import DEFAULT_IMAGE_TOKENS
from spendgate.gateway.logs import configure_json_logging
from spendgate.gateway.metrics import Metrics
from spendgate.gateway.wiring import GatewayObserver
from tests.fakes import FakeUsage, Script
from tests.integration.harness import MODELS, Stack, async_test, open_stack

GENERATIONS, EDITS = "/v1/images/generations", "/v1/images/edits"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(64)
ROUTES = (
    MODELS
    + """\
  picture:
    catalog_id: openai/gpt-image-test
    deployments: [{provider: openai, base_url: "https://a.upstream.test"}]
  picture-2:
    catalog_id: openai/gpt-image-2-test
    deployments: [{provider: openai, base_url: "https://a.upstream.test"}]
  picture-bounded:
    catalog_id: openai/gpt-image-bounded-test
    deployments: [{provider: openai, base_url: "https://a.upstream.test"}]
  picture-chosen:
    catalog_id: openai/gpt-image-test
    deployments: [{provider: openai, base_url: "https://a.upstream.test"}]
    image_defaults: {size: 1024x1024, quality: low}
"""
)


def _entry(price_id: str, limits: str, more: str = "") -> str:
    return f"""\
  - id: {price_id}
    mode: image
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    meters: {{input_per_mtok: "5", image_input_per_mtok: "8", image_output_per_mtok: "30"}}
    limits: {{image_output: {limits}{more}}}
"""


PRICES = _entry(
    "openai/gpt-image-test",
    "{patches: {low: 16, medium: 24, high: 48, xhigh: 64, max: 96}, "
    'multipliers: {low: "4.2", medium: "3.3"}}',
) + _entry("openai/gpt-image-2-test", "{patches: {low: 16, medium: 48, high: 96}}")
_V26 = '{patches: {low: 16, medium: 24, high: 48, xhigh: 64, max: 96}, multipliers: {low: "4.2"}}'
# The bound the bundled GPT Image entries carry: 1,536 measured, plus 25% (ADR-0065).
PICTURE_BOUND = 1920
PRICES += _entry("openai/gpt-image-bounded-test", _V26, f", max_image_tokens: {PICTURE_BOUND}")
TEXT, PICTURE_IN, PICTURE_OUT = 5_000, 8_000, 30_000  # nano-USD a token
PROMPT = "a red square on a white page"
LOW_1024 = 1030  # 824 tokens (OpenAI's calculator, low, 1024x1024, GPT Image 2.6) plus 25%
SOME_PROMPT = 200 * PICTURE_IN  # more than this short prompt can be held at


async def _edit(s: Stack, form: dict[str, str], pictures: int, mask: bool) -> httpx.Response:
    files = [("image[]", (f"{i}.png", PNG, "image/png")) for i in range(pictures)]
    files += [("mask", ("mask.png", PNG, "image/png"))] if mask else []
    headers = {"Authorization": f"Bearer {s.secret}"}
    return await s.client.post(EDITS, files=files, data=form, headers=headers)


async def _row_of_last(s: Stack) -> tuple[int, int]:
    """(hold, charge) of the last settled call, nano."""
    (row,) = await s.ledger.get_calls(s.observer.settled[-1].request_id)
    return row.hold_nano, row.charged_nano


@async_test
async def test_m55_a_generation_is_held_by_the_calculator_and_charged_its_usage(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(usage=FakeUsage(input_tokens=14, output_tokens=2 * 824)))
        body = {"model": "picture", "prompt": PROMPT, "size": "1024x1024", "quality": "low", "n": 2}
        resp = await s.post(GENERATIONS, body)
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["data"]) == 2
        hold, charged = await _row_of_last(s)
        made = 2 * LOW_1024 * PICTURE_OUT
        assert made < hold < made + SOME_PROMPT
        assert charged == 14 * TEXT + 2 * 824 * PICTURE_OUT


@async_test
async def test_m55_an_edit_holds_each_picture_and_mask_and_is_charged_its_usage(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        used = FakeUsage(input_tokens=14, image_input_tokens=900, output_tokens=824)
        s.fake.enqueue(Script(usage=used))
        form = {"model": "picture", "prompt": PROMPT, "size": "1024x1024", "quality": "low"}
        resp = await _edit(s, form, pictures=2, mask=True)
        assert resp.status_code == 200, resp.text
        hold, charged = await _row_of_last(s)
        read = 3 * DEFAULT_IMAGE_TOKENS * PICTURE_IN  # two pictures and the mask
        assert read + LOW_1024 * PICTURE_OUT < hold < read + LOW_1024 * PICTURE_OUT + SOME_PROMPT
        assert charged == 14 * TEXT + 900 * PICTURE_IN + 824 * PICTURE_OUT
        (sent,) = s.fake.requests
        assert sent.path.endswith("/v1/images/edits")


@async_test
async def test_m55_an_entrys_picture_bound_holds_each_picture_and_mask_in_place_of_the_default(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(usage=FakeUsage(input_tokens=14, image_input_tokens=2048)))
        form = {"model": "picture-bounded", "prompt": PROMPT, "size": "1024x1024", "quality": "low"}
        resp = await _edit(s, form, pictures=2, mask=True)
        assert resp.status_code == 200, resp.text
        hold, _ = await _row_of_last(s)
        read = 3 * PICTURE_BOUND * PICTURE_IN  # two pictures and the mask
        assert read + LOW_1024 * PICTURE_OUT < hold < read + LOW_1024 * PICTURE_OUT + SOME_PROMPT


@async_test
async def test_m55_an_edit_holds_its_prompt_pictures_and_mask_once_per_picture_made(
    tmp_path: Path,
) -> None:
    # OpenAI bills an edit's input once per picture made: one 1024x1024 picture with n 2 billed
    # 2,048 picture tokens and twice the prompt's text tokens (2026-12-18).
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        used = FakeUsage(input_tokens=40, image_input_tokens=2 * 3 * 1536, output_tokens=2 * 824)
        s.fake.enqueue(Script(usage=used))
        form = {"model": "picture-bounded", "prompt": PROMPT, "size": "1024x1024", "quality": "low"}
        resp = await _edit(s, form | {"n": "2"}, pictures=2, mask=True)
        assert resp.status_code == 200, resp.text
        hold, charged = await _row_of_last(s)
        read = 2 * 3 * PICTURE_BOUND * PICTURE_IN  # two pictures and the mask, for each of two
        made = 2 * LOW_1024 * PICTURE_OUT
        assert read + made + 2 * len(PROMPT) * TEXT // 4 < hold < read + made + 2 * SOME_PROMPT
        assert charged <= hold


@async_test
async def test_m55_a_size_and_quality_left_to_the_model_are_held_at_the_dearest(
    tmp_path: Path,
) -> None:
    # GPT Image 2.6 at max quality and 2880x2880: 23,719 tokens, 29,649 with the margin.
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        resp = await s.post(GENERATIONS, {"model": "picture", "prompt": PROMPT})
        assert resp.status_code == 200, resp.text
        hold, _ = await _row_of_last(s)
        assert 29_649 * PICTURE_OUT < hold < 29_649 * PICTURE_OUT + SOME_PROMPT


@async_test
async def test_m55_a_routes_image_defaults_are_sent_and_held_for_a_choice_left_to_the_model(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        for _ in range(3):
            s.fake.enqueue(Script(usage=FakeUsage(input_tokens=14, output_tokens=824)))
        body: dict[str, object] = {"model": "picture-chosen", "prompt": PROMPT}
        assert (await s.post(GENERATIONS, body)).status_code == 200  # neither field
        hold, _ = await _row_of_last(s)
        assert LOW_1024 * PICTURE_OUT < hold < LOW_1024 * PICTURE_OUT + SOME_PROMPT
        sent = s.fake.requests[-1].json()
        assert (sent["size"], sent["quality"]) == ("1024x1024", "low")
        auto = body | {"size": "auto", "quality": "auto"}
        assert (await s.post(GENERATIONS, auto)).status_code == 200
        assert (s.fake.requests[-1].json()["size"], (await _row_of_last(s))[0]) == (
            "1024x1024",
            hold,
        )
        named = body | {"size": "1536x1024", "quality": "high"}  # what the client names is kept
        assert (await s.post(GENERATIONS, named)).status_code == 200
        sent = s.fake.requests[-1].json()
        assert (sent["size"], sent["quality"]) == ("1536x1024", "high")


@async_test
async def test_m55_a_routes_image_defaults_reach_an_edits_form(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(usage=FakeUsage(input_tokens=14, output_tokens=824)))
        form = {"model": "picture-chosen", "prompt": PROMPT, "quality": "auto"}
        assert (await _edit(s, form, pictures=1, mask=False)).status_code == 200
        sent = s.fake.requests[-1].body
        assert b'name="size"\r\n\r\n1024x1024' in sent
        assert b'name="quality"\r\n\r\nlow' in sent


@async_test
async def test_m55_a_call_the_budget_cannot_hold_never_reaches_openai(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES, budget="0.5") as s:
        resp = await s.post(GENERATIONS, {"model": "picture", "prompt": PROMPT, "n": 1})
        assert resp.status_code == 402
        assert resp.json()["error"]["code"] == "budget_exhausted"
        s.assert_no_contact()


@async_test
async def test_m55_what_the_hold_cannot_price_is_refused_before_contact(tmp_path: Path) -> None:
    refused: list[tuple[dict[str, object], int, str]] = [
        ({"size": "1000x1000"}, 400, "invalid_request"),
        ({"size": "4096x4096"}, 400, "invalid_request"),
        ({"stream": True}, 400, "invalid_request"),
        ({"partial_images": 1}, 400, "invalid_request"),
        ({"n": 11}, 400, "invalid_request"),
        ({"model": "picture-2", "quality": "xhigh"}, 404, "model_not_priced"),
        ({"model": "alpha"}, 400, "invalid_request"),  # a chat model
    ]
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        for extra, status, code in refused:
            body: dict[str, object] = {"model": "picture", "prompt": PROMPT}
            resp = await s.post(GENERATIONS, body | extra)
            assert (resp.status_code, resp.json()["error"]["code"]) == (status, code), extra
        resp = await _edit(s, {"model": "picture", "prompt": PROMPT}, pictures=17, mask=False)
        assert resp.status_code == 400, resp.text
        s.assert_no_contact()
        assert await s.totals() == (0, 0)


@async_test
async def test_m55_an_answer_without_usage_is_charged_the_full_hold(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(final_usage=False))
        body: dict[str, object] = {
            "model": "picture",
            "prompt": PROMPT,
            "size": "1024x1024",
            "quality": "low",
        }
        resp = await s.post(GENERATIONS, body)
        assert resp.status_code == 200, resp.text
        hold, charged = await _row_of_last(s)
        assert charged == hold


@async_test
async def test_m55_the_call_log_and_metrics_count_picture_tokens_as_the_ledger_does(
    tmp_path: Path,
) -> None:
    metrics, sink = Metrics(), io.StringIO()
    observer = GatewayObserver(metrics, configure_json_logging(logging.StreamHandler(sink)))
    kwargs: dict[str, object] = {"observer": observer}
    async with open_stack(
        tmp_path, models=ROUTES, catalog_override=PRICES, pipeline_kwargs=kwargs
    ) as s:
        used = FakeUsage(input_tokens=14, image_input_tokens=900, output_tokens=824)
        s.fake.enqueue(Script(usage=used))
        form = {"model": "picture", "prompt": PROMPT, "size": "1024x1024", "quality": "low"}
        assert (await _edit(s, form, pictures=1, mask=False)).status_code == 200
        assert metrics.tokens.value(kind="input") == 914
        assert metrics.tokens.value(kind="output") == 824
        line = sink.getvalue()
        assert '"input_tokens":914' in line and '"output_tokens":824' in line
