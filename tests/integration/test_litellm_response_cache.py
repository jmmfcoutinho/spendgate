"""A LiteLLM proxy's response cache, through the gateway (M-52, T-PRV-05, ADR-0063).

LiteLLM answers a byte-identical request from its cache without calling the provider, replays
the first answer's `usage`, and says so with two headers: `x-litellm-cache-key` (only on a hit)
and `x-litellm-response-cost: 0.0`. On a deployment configured `upstream: litellm` such a hit is
settled at zero; any other answer, or the same headers from a `direct` upstream, is priced from
its usage as before. LiteLLM's stated cost is recorded beside the charge, never charged. The
header values here are shaped like those observed from LiteLLM 1.113.2 and are not real.
"""

from pathlib import Path

import pytest

from spendgate.core.cost import Usage, actual_cost
from spendgate.ledger.rows import CallRow
from spendgate.ledger.usage import UsageQuery
from tests.fakes import FakeUsage, Script
from tests.integration.harness import CHAT, MESSAGES_PATH, NOW_MS, Stack, async_test, open_stack

LITELLM = "https://litellm.upstream.test"
RELAY = "[x-litellm-model-id, x-litellm-response-cost]"
MODELS = f"""\
models:
  cached:
    catalog_id: openai/litellm-cache-test
    deployments:
      - {{provider: openai, base_url: "{LITELLM}", upstream: litellm,
         relay_upstream_headers: {RELAY}}}
  direct:
    catalog_id: openai/litellm-cache-test
    deployments: [{{provider: openai, base_url: "{LITELLM}", relay_upstream_headers: {RELAY}}}]
  messages:
    catalog_id: anthropic/litellm-cache-test
    deployments: [{{provider: anthropic, base_url: "{LITELLM}", upstream: litellm}}]
"""
PRICES = "".join(
    f"""\
  - id: {price_id}
    mode: chat
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: false
    meters: {{input_per_mtok: "2", cached_input_per_mtok: "0.1", output_per_mtok: "10",
              cache_write_per_mtok: "4"}}
    limits: {{max_output_tokens: 1000}}
"""
    for price_id in ("openai/litellm-cache-test", "anthropic/litellm-cache-test")
)
KEY = ("x-litellm-cache-key", "4f0c" * 16)  # a sha256 in hex, as LiteLLM sends it on a hit
MODEL_ID = ("x-litellm-model-id", "0b5e1c9d-fake-deployment")
HIT = (KEY, ("x-litellm-response-cost", "0.0"), MODEL_ID)
MISS = (("x-litellm-response-cost", "0.0096"), MODEL_ID)
USED = FakeUsage(input_tokens=1000, output_tokens=50)
SSE = (("content-type", "text/event-stream"),)


async def call(  # noqa: PLR0913 - one call's knobs, keyword-only
    s: Stack,
    alias: str,
    headers: tuple[tuple[str, str], ...],
    *,
    usage: FakeUsage = USED,
    stream: bool = False,
    path: str = CHAT,
) -> tuple[CallRow, dict[str, str]]:
    """One call answered with `headers`: its ledger row and the headers the client got."""
    s.fake.enqueue(Script(usage=usage, headers=headers))
    body: dict[str, object] = {"model": alias, "messages": [{"role": "user", "content": "hi"}]}
    body |= {"max_tokens": 100} | ({"stream": True} if stream else {})
    answer = await s.post(path, body)
    assert answer.status_code == 200, answer.text
    (row,) = await s.ledger.get_calls(s.observer.settled[-1].request_id)
    return row, dict(answer.headers)


def priced(s: Stack, alias: str, usage: Usage) -> int:
    entry = s.settings.routes[alias].price(s.settings.catalog, NOW_MS)
    return s.settings.catalog.in_ledger(actual_cost(entry, usage)).nano


PLAIN = Usage(input_tokens=1000, output_tokens=50)


async def assert_priced(s: Stack, alias: str, row: CallRow, usage: Usage = PLAIN) -> None:
    assert row.cache_hit is False
    assert row.charged_nano == row.usage_cost_nano == priced(s, alias, usage) > 0
    assert (await s.totals())[1] == 0  # nothing left held


@async_test
async def test_m52_four_identical_calls_through_a_litellm_cache_are_charged_once(
    tmp_path: Path,
) -> None:
    """The first call reaches the provider and is priced; the three hits replay its usage and
    are settled at zero, each hold released. LiteLLM's stated cost is recorded, not charged."""
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        first, _ = await call(s, "cached", MISS)
        hits = [await call(s, "cached", HIT) for _ in range(3)]
        once = priced(s, "cached", PLAIN)
        assert await s.totals() == (once, 0)
        assert (first.charged_nano, first.cache_hit, first.upstream_cost_nano) == (
            once,
            False,
            9_600_000,
        )
        for row, headers in hits:
            assert (row.charged_nano, row.usage_cost_nano, row.cache_hit) == (0, 0, True)
            assert (row.upstream_model_id, row.upstream_cost_nano) == (MODEL_ID[1], 0)
            assert headers["x-litellm-model-id"] == MODEL_ID[1]
            assert headers["x-litellm-response-cost"] == "0.0"
            assert "x-litellm-cache-key" not in headers  # not configured: never relayed
            assert headers["x-spendgate-cost"] == "0.000000000 USD"
        assert [held.hold.nano > 0 for held in s.observer.held] == [True] * 4  # each was held
        report = await s.ledger.usage(UsageQuery(group_by=("model",)), now=NOW_MS + 1)
        assert (report.total.calls, report.total.cache_hits, report.total.cost_nano) == (4, 3, once)
        assert [(r.calls, r.cache_hits) for r in report.rows] == [(4, 3)]


@async_test
async def test_m52_a_miss_is_priced_from_its_usage(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        row, headers = await call(s, "cached", MISS)
        await assert_priced(s, "cached", row)
        assert headers["x-litellm-response-cost"] == "0.0096"


@async_test
async def test_m52_a_prompt_cache_read_without_the_hit_signal_is_priced_at_the_cache_read_price(
    tmp_path: Path,
) -> None:
    """A provider's own prompt cache (same prefix, `cached_tokens` > 0) is billed by the provider:
    it is no response-cache hit, so its reads are booked at the cache-read price."""
    read = FakeUsage(input_tokens=1000, output_tokens=50, cached_input_tokens=600)
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        row, _ = await call(s, "cached", MISS, usage=read)
        want = Usage(input_tokens=1000, output_tokens=50, cached_input_tokens=600)
        await assert_priced(s, "cached", row, want)
        assert row.charged_nano < priced(s, "cached", PLAIN)


@async_test
async def test_m52_a_missing_cost_header_is_priced(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        row, _ = await call(s, "cached", (KEY, MODEL_ID))
        await assert_priced(s, "cached", row)
        assert row.upstream_cost_nano is None


@pytest.mark.parametrize(
    "cost", ["abc", "-0", "-0.0", "nan", "inf", "1e999", "0.0, 0.0", "0x0", "", " ", "0" * 31]
)
@async_test
async def test_m52_a_malformed_cost_header_is_priced(tmp_path: Path, cost: str) -> None:
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        row, _ = await call(s, "cached", (KEY, ("x-litellm-response-cost", cost), MODEL_ID))
        await assert_priced(s, "cached", row)
        assert row.upstream_cost_nano is None


@pytest.mark.parametrize("key", ["", "k" * 201])
@async_test
async def test_m52_a_malformed_cache_key_is_no_hit(tmp_path: Path, key: str) -> None:
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        sent = (("x-litellm-cache-key", key), ("x-litellm-response-cost", "0.0"))
        row, _ = await call(s, "cached", sent)
        await assert_priced(s, "cached", row)


@async_test
async def test_m52_a_zero_cost_without_the_hit_signal_is_priced(tmp_path: Path) -> None:
    """LiteLLM states 0 for a model it has no price for: a zero alone never makes a call free."""
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        row, _ = await call(s, "cached", (("x-litellm-response-cost", "0.0"), MODEL_ID))
        await assert_priced(s, "cached", row)
        assert row.upstream_cost_nano == 0


@async_test
async def test_m52_a_hit_signal_with_a_non_zero_cost_is_priced(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        row, _ = await call(s, "cached", (KEY, ("x-litellm-response-cost", "0.000000001")))
        await assert_priced(s, "cached", row)
        assert row.upstream_cost_nano == 1


@async_test
async def test_m52_the_hit_headers_on_a_direct_upstream_are_ignored_and_priced(
    tmp_path: Path,
) -> None:
    """Only an `upstream: litellm` deployment's headers are read; relaying is separate."""
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        row, headers = await call(s, "direct", HIT)
        await assert_priced(s, "direct", row)
        assert (row.upstream_model_id, row.upstream_cost_nano) == (None, None)
        assert headers["x-litellm-model-id"] == MODEL_ID[1]  # configured: relayed all the same


@pytest.mark.parametrize("hit", [True, False])
@async_test
async def test_m52_a_streamed_hit_is_settled_at_zero_and_a_streamed_miss_is_priced(
    tmp_path: Path, hit: bool
) -> None:
    """A stream is judged by its head's headers; its replayed final usage is kept, not priced."""
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        row, headers = await call(s, "cached", (HIT if hit else MISS) + SSE, stream=True)
        assert headers["x-litellm-model-id"] == MODEL_ID[1]
        if hit:
            assert (row.charged_nano, row.cache_hit, row.upstream_cost_nano) == (0, True, 0)
            assert await s.totals() == (0, 0)
        else:
            await assert_priced(s, "cached", row)


@pytest.mark.parametrize("hit", [True, False])
@async_test
async def test_m52_an_anthropic_messages_answer_behind_litellm_is_judged_the_same_way(
    tmp_path: Path, hit: bool
) -> None:
    """LiteLLM caches `/v1/messages` too: the rule is the deployment's, not the adapter's."""
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        row, _ = await call(s, "messages", HIT if hit else MISS, path=MESSAGES_PATH)
        assert row.cache_hit is hit
        assert (row.charged_nano == 0) is hit
        assert (await s.totals())[1] == 0


@async_test
async def test_m52_a_hit_stream_cut_before_its_end_still_costs_the_hold(tmp_path: Path) -> None:
    """The hit rule removes the price of the usage, not M-13's floor: a stream that did not end
    as it should is charged its hold, whatever its head said."""
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        s.fake.enqueue(Script(usage=USED, headers=HIT + SSE, cut_after_frames=1))
        body = {"model": "cached", "messages": [{"role": "user", "content": "hi"}]}
        await s.post(CHAT, body | {"max_tokens": 100, "stream": True})
        (row,) = await s.ledger.get_calls(s.observer.settled[-1].request_id)
        assert (row.cache_hit, row.charged_nano) == (True, s.observer.held[-1].hold.nano)
        assert await s.totals() == (row.charged_nano, 0)
