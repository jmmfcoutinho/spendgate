"""M-55 end to end (issue #202, ADR-0065): image calls through the gateway with a fake provider.

Each call is held before it is sent and settled once, at the catalog price of the usage the
provider reported; a size, quality or model the catalog cannot price, and a budget without room for
the hold, are refused before the provider is contacted.
"""

import json
from collections.abc import Mapping
from pathlib import Path

import httpx

from spendgate.core.cost import Usage, actual_cost
from spendgate.ledger.usage import UsageQuery
from tests.fakes import FakeUsage, Script
from tests.integration.harness import NOW_MS, Stack, async_test, open_stack

GENERATIONS, EDITS = "/v1/images/generations", "/v1/images/edits"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(64)
OPENAI = {"provider": "openai", "base_url": "https://a.upstream.test"}
GOOGLE = {"provider": "google", "base_url": "https://google.upstream.test"}
MODELS = f"""\
models:
  img: {{catalog_id: openai/gpt-image-test, deployments: [{json.dumps(OPENAI)}]}}
  bare: {{catalog_id: openai/gpt-image-bare, deployments: [{json.dumps(OPENAI)}]}}
  nano: {{catalog_id: google/gemini-image-test, deployments: [{json.dumps(GOOGLE)}]}}
"""
# Test entries in force on NOW_MS, priced as the bundled ones.
PRICES = """\
  - id: openai/gpt-image-test
    mode: image
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    meters: {input_per_mtok: "5", image_input_per_mtok: "8", image_output_per_mtok: "30"}
    limits: {image_output_tokens: {"1024x1024/low": 272, "1024x1024/high": 7000,
             "1152x1536/high": 2000}}
  - id: openai/gpt-image-bare
    mode: image
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    meters: {input_per_mtok: "5", image_input_per_mtok: "8", image_output_per_mtok: "30"}
  - id: google/gemini-image-test
    mode: image
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    meters: {input_per_mtok: "1.5", output_per_mtok: "7.5", image_output_per_mtok: "30"}
    limits: {max_output_tokens: 65536, image_output_tokens: {"1K": 1120, "2K": 1680, "4K": 3780}}
"""


def priced(s: Stack, catalog_id: str, usage: Usage) -> int:
    provider, _, model = catalog_id.partition("/")
    entry = s.settings.catalog.lookup(provider, model, NOW_MS)
    return s.settings.catalog.in_ledger(actual_cost(entry, usage)).nano


async def generate(s: Stack, body: Mapping[str, object]) -> httpx.Response:
    return await s.post(GENERATIONS, {"prompt": "a red fox in the snow", **body})


async def settled_once(s: Stack, response: httpx.Response, cost: int) -> None:
    assert response.status_code == 200, response.text
    assert len(s.observer.held) == len(s.observer.settled) == 1
    (settled,) = s.observer.settled
    assert settled.charged.nano == cost <= settled.hold.nano
    assert await s.totals() == (cost, 0)


@async_test
async def test_m55_a_generation_is_held_then_settled_once_at_its_reported_usage(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(usage=FakeUsage(input_tokens=14, output_tokens=1629)))
        response = await generate(s, {"model": "img", "size": "1152x1536", "quality": "high"})
        cost = priced(s, "openai/gpt-image-test", Usage(input_tokens=14, image_output_tokens=1629))
        await settled_once(s, response, cost)
        assert cost == (14 * 5 + 1629 * 30) * 1_000  # nano-USD: to the cent and below
        assert response.json()["data"] == [{"b64_json": "aW1hZ2U="}]
        # The hold covered the listed 2,000 output tokens before anything was sent.
        assert s.observer.held[0].hold.nano >= 2000 * 30 * 1_000
        sent = s.fake.requests[0]
        assert sent.path == "/v1/images/generations"
        assert sent.json()["model"] == "gpt-image-test"
        report = await s.ledger.usage(UsageQuery(group_by=("model",)), now=NOW_MS + 1)
        (row,) = report.rows
        assert (row.calls, row.tokens_in, row.tokens_out, row.cost_nano) == (1, 14, 1629, cost)


@async_test
async def test_m55_an_edit_with_two_reference_images_is_held_for_both_and_settled(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        usage = FakeUsage(input_tokens=12, image_input_tokens=3072, output_tokens=7000)
        s.fake.enqueue(Script(usage=usage))
        response = await s.client.post(
            EDITS,
            data={"model": "img", "prompt": "put a hat on it", "size": "1024x1024"},
            files=[
                ("image[]", ("a.png", PNG, "image/png")),
                ("image[]", ("b.png", PNG, "image/png")),
            ],
            headers={"Authorization": f"Bearer {s.secret}"},
        )
        expected = Usage(input_tokens=12, image_input_tokens=3072, image_output_tokens=7000)
        await settled_once(s, response, priced(s, "openai/gpt-image-test", expected))
        # Two references at the estimator's ceiling, at the image input price, and the dearest
        # quality of the size (no quality was named).
        assert s.observer.held[0].hold.nano >= (2 * 61_000 * 8 + 7000 * 30) * 1_000
        sent = s.fake.requests[0]
        assert sent.body.count(b'name="image[]"') == 2 and sent.body.count(PNG) == 2


@async_test
async def test_m55_a_gemini_image_call_at_2k_is_held_at_the_model_limit_and_settled_at_usage(
    tmp_path: Path,
) -> None:
    meta = {
        "promptTokenCount": 9,
        "candidatesTokenCount": 1690,
        "thoughtsTokenCount": 200,
        "candidatesTokensDetails": [
            {"modality": "IMAGE", "tokenCount": 1680},
            {"modality": "TEXT", "tokenCount": 10},
        ],
    }
    part = {"inlineData": {"mimeType": "image/png", "data": "aW1hZ2U="}}
    answer = {
        "candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}],
        "usageMetadata": meta,
    }
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(body=json.dumps(answer).encode()))
        response = await generate(s, {"model": "nano", "size": "2K"})
        usage = Usage(
            input_tokens=9, output_tokens=210, reasoning_tokens=200, image_output_tokens=1680
        )
        cost = priced(s, "google/gemini-image-test", usage)
        await settled_once(s, response, cost)
        assert response.json()["data"] == [{"b64_json": "aW1hZ2U="}]
        assert s.observer.held[0].hold.nano >= 65_536 * 30 * 1_000
        config = s.fake.requests[0].json()["generationConfig"]
        assert isinstance(config, dict)
        assert config["imageConfig"] == {"imageSize": "2K"}
        assert config["maxOutputTokens"] == 65_536


@async_test
async def test_m55_an_unpriced_size_quality_or_model_is_refused_before_upstream(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        for body, param in (
            ({"model": "img", "size": "2048x2048"}, "size"),
            ({"model": "img", "size": "1024x1024", "quality": "max"}, "quality"),
            ({"model": "bare", "size": "1024x1024"}, "model"),
            ({"model": "nano", "size": "4K", "aspect_ratio": "1:1"}, None),
        ):
            response = await generate(s, body)
            if param is None:  # 4K is listed: this one is served
                assert response.status_code == 200, response.text
                continue
            assert response.status_code == 404, response.text
            error = response.json()["error"]
            assert (error["code"], error["param"]) == ("model_not_priced", param)
        assert s.fake.calls == 1
        refused = await generate(s, {"model": "img", "size": "auto"})
        assert refused.status_code == 400 and s.fake.calls == 1


@async_test
async def test_m55_a_budget_without_room_for_the_hold_refuses_before_anything_is_made(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES, budget="0.20") as s:
        # 3 high-quality squares: 21,000 output tokens, USD 0.63 held, above the budget.
        response = await generate(
            s, {"model": "img", "size": "1024x1024", "quality": "high", "n": 3}
        )
        assert response.status_code == 402, response.text
        assert response.json()["error"]["code"] == "budget_exhausted"
        s.assert_no_contact()
        assert await s.totals() == (0, 0)
        cheap = await generate(s, {"model": "img", "size": "1024x1024", "quality": "low"})
        assert cheap.status_code == 200, cheap.text


@async_test
async def test_m55_an_answer_without_usage_charges_the_full_hold(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(final_usage=False))
        response = await generate(s, {"model": "img", "size": "1024x1024", "quality": "low"})
        assert response.status_code == 200
        (settled,) = s.observer.settled
        assert settled.charged.nano == settled.hold.nano > 0


@async_test
async def test_m55_streaming_an_image_is_refused(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        for extra in ({"stream": True}, {"partial_images": 2}):
            body = {"model": "img", "size": "1024x1024"} | extra
            assert (await generate(s, body)).status_code == 400
        s.assert_no_contact()
