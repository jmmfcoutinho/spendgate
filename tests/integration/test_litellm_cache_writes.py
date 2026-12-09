"""Cache writes behind a LiteLLM proxy, through the gateway (M-50, T-PRV-04, ADR-0060).

A LiteLLM proxy may cache an Anthropic prompt on its own (its config, or automatic caching), so the
answer can report writes that no caller asked for. They are booked at the entry's write price; an
entry without one cannot say what they cost, so the call costs at least its hold as well. That last
rule covers only `openai` deployments off OpenAI's own hosts (ADR-0060).
"""

import json
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from spendgate.cli import serve
from spendgate.config import check_config
from spendgate.config.settings import unpriced_write_routes
from spendgate.core.catalog import PriceEntry, parse
from spendgate.core.cost import Estimate, Usage, actual_cost, unpriced_writes, worst_case
from spendgate.providers.port import Json
from tests.contract.providers.openai.test_litellm_cache_writes import litellm_usage
from tests.fakes import Script
from tests.integration.harness import CHAT, ENV, NOW_MS, Stack, async_test, open_stack
from tests.integration.stream_rig import sse

LITELLM = "https://litellm.upstream.test"
MODELS = f"""\
models:
  anthropic/claude-sonnet-5-5:
    catalog_id: openai/anthropic/claude-sonnet-5-5
    deployments: [{{provider: openai, base_url: "{LITELLM}"}}]
  no-write-price:
    catalog_id: openai/litellm-no-write-price
    deployments: [{{provider: openai, base_url: "{LITELLM}", model: anthropic/claude-sonnet-5-5}}]
  own-host:
    catalog_id: openai/litellm-no-write-price
    deployments: [{{provider: openai, base_url: "https://api.openai.com/v1"}}]
  azure:
    catalog_id: azure_openai/global.gpt-5.5
    deployments:
      - {{provider: azure_openai, base_url: "https://a.openai.azure.com",
         credential: "env:OPENAI_KEY", model: prod}}
"""
# What an operator writes for the routes (test prices): the model's own, with the 1-hour write
# price, and the same without a write price.
PRICES = "".join(
    f"""\
  - id: {price_id}
    mode: chat
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: false
    meters: {{input_per_mtok: "2", cached_input_per_mtok: "0.1", output_per_mtok: "10"{write}}}
    limits: {{max_output_tokens: 1000}}
"""
    for price_id, write in (
        ("openai/anthropic/claude-sonnet-5-5", ', cache_write_per_mtok: "4"'),
        ("openai/litellm-no-write-price", ""),
    )
)
MSG = [{"role": "user", "content": "hi"}]
SSE = (("content-type", "text/event-stream"),)


def body(usage: Json, stream: bool) -> bytes:
    choice = {
        "index": 0,
        "message": {"role": "assistant", "content": "Hi"},
        "finish_reason": "stop",
    }
    if not stream:
        answer = {"id": "c", "object": "chat.completion", "choices": [choice], "usage": usage}
        return json.dumps(answer).encode()
    delta = {"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}
    chunks: list[dict[str, object]] = [
        {"id": "c", "object": "chat.completion.chunk", "choices": [delta]},
        {"id": "c", "object": "chat.completion.chunk", "choices": [], "usage": usage},
    ]
    return b"".join(sse(chunk) for chunk in chunks) + b"data: [DONE]\n\n"


async def call(s: Stack, alias: str, usage: Json, stream: bool) -> tuple[int, int]:
    """One call answered with `usage`: what the ledger charged and what it held."""
    before = (await s.totals())[0]
    s.fake.enqueue(Script(status=200, body=body(usage, stream), headers=SSE if stream else ()))
    sent: dict[str, object] = {"model": alias, "messages": MSG, "max_tokens": 1000}
    answer = await s.post(CHAT, sent | ({"stream": True} if stream else {}))
    assert answer.status_code == 200, answer.text
    (row,) = await s.ledger.get_calls(s.observer.settled[-1].request_id)
    assert row.charged_nano == (await s.totals())[0] - before
    return row.charged_nano, s.observer.held[-1].hold.nano


def priced(s: Stack, alias: str, usage: Usage) -> int:
    entry = s.settings.routes[alias].price(s.settings.catalog, NOW_MS)
    return s.settings.catalog.in_ledger(actual_cost(entry, usage)).nano


def small(written: int = 40) -> dict[str, Json]:
    """A LiteLLM 1.95 usage object small enough for the call to fit its hold."""
    return litellm_usage("1.95", plain=10, read=20, five_min=written // 2, one_hour=written // 2)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("version", ["1.95", "1.80", "1.76"])
@async_test
async def test_m50_a_litellm_answer_with_cache_writes_is_booked_at_the_write_price(
    tmp_path: Path, version: str, stream: bool
) -> None:
    """Writes are booked at the entry's write price whichever field the proxy's version uses."""
    usage = litellm_usage(version)
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        charged, _ = await call(s, "anthropic/claude-sonnet-5-5", usage, stream)
        want = Usage(
            input_tokens=10_000, output_tokens=500, cached_input_tokens=3_000,
            cache_write_tokens=6_000,
        )  # fmt: skip
        assert charged == priced(s, "anthropic/claude-sonnet-5-5", want)
        # 0.9.0 booked these writes at the input price (and 1.76.0's not at all).
        assert charged > priced(s, "anthropic/claude-sonnet-5-5", Usage(10_000, 500, 3_000))


@pytest.mark.parametrize("stream", [False, True])
@async_test
async def test_m50_cache_writes_on_an_entry_without_a_write_price_cost_at_least_the_hold(
    tmp_path: Path, stream: bool
) -> None:
    """An entry without `cache_write_per_mtok` cannot say what a write costs: behind a compatible
    server the call costs the larger of its hold and its usage with the writes at the input price.
    Without writes it costs its usage, as before."""
    alias = "no-write-price"
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        charged, held = await call(s, alias, small(), stream)
        assert charged == held > priced(s, alias, Usage(70, 500, 20, 40))
        no_writes = small(0)
        charged, held = await call(s, alias, no_writes, stream)
        assert charged == priced(s, alias, Usage(30, 500, 20)) < held
        large = litellm_usage("1.95")  # more than the hold: booked as reported (M-03)
        charged, held = await call(s, alias, large, stream)
        assert charged == priced(s, alias, Usage(10_000, 500, 3_000, 6_000)) > held


def test_m50_the_hold_covers_a_prompt_written_to_the_cache_at_the_write_price() -> None:
    """The hold prices the input estimate at the dearest input meter, the write price included, so
    a prompt written to the cache in full stays within it (ADR-0042, M-25)."""
    doc = {"catalog_version": 1, "models": yaml.safe_load(PRICES)}
    catalog = parse([doc], "0" * 64, ledger_currency="USD")
    entry = catalog.lookup("openai", "anthropic/claude-sonnet-5-5", NOW_MS)
    hold = worst_case(entry, Estimate(input_tokens=5_000, max_output_tokens=1_000))
    written = Usage(input_tokens=5_000, output_tokens=1_000, cache_write_tokens=5_000)
    assert actual_cost(entry, written).nano <= hold.nano


@pytest.mark.parametrize("stream", [False, True])
@async_test
async def test_m50_cache_writes_on_an_entry_with_a_write_price_cost_their_usage_below_the_hold(
    tmp_path: Path, stream: bool
) -> None:
    """Behind a compatible server, an entry that prices writes books them at that price, and a
    small call costs its usage, not its hold: only an unpriced write raises the cost."""
    alias = "anthropic/claude-sonnet-5-5"
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        charged, held = await call(s, alias, small(), stream)
        assert charged == priced(s, alias, Usage(70, 500, 20, 40)) < held


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("alias", ["anthropic/claude-sonnet-5-5", "own-host", "azure"])
@async_test
async def test_m50_usage_with_less_input_than_its_parts_costs_the_hold_behind_a_compatible_server(
    tmp_path: Path, alias: str, stream: bool
) -> None:
    """Writes the details name above the input total would leave the plain input unbooked: behind
    a compatible server the call costs the larger of its hold and its usage; on OpenAI's own host
    and Azure OpenAI, whose counters are not known to add up so, the usage is booked as it is."""
    short: dict[str, Json] = {
        "prompt_tokens": 10,
        "completion_tokens": 500,
        "prompt_tokens_details": {"cache_creation_tokens": 60},
    }
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        charged, held = await call(s, alias, short, stream)
        usage = priced(s, alias, Usage(10, 500, 0, 60))
        assert charged == (held if alias == "anthropic/claude-sonnet-5-5" else usage)
        assert usage < held


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("alias", ["own-host", "azure"])
@async_test
async def test_m50_cache_writes_on_openais_own_host_or_azure_keep_the_input_price(
    tmp_path: Path, alias: str, stream: bool
) -> None:
    """The hold rule covers only OpenAI-compatible servers: on OpenAI's own host and on Azure
    OpenAI (bundled `global.gpt-5.5`, no write price) an entry without a write price books the
    writes at its input price, as before (ADR-0042)."""
    async with open_stack(tmp_path, models=MODELS, catalog_override=PRICES) as s:
        charged, held = await call(s, alias, small(), stream)
        assert charged == priced(s, alias, Usage(70, 500, 20, 40)) < held


def scoped(catalog_id: str) -> PriceEntry:
    meters = {"input_per_mtok": "2", "output_per_mtok": "10"}
    return PriceEntry.model_validate(
        {
            "id": catalog_id,
            "mode": "chat",
            "currency": "USD",
            "effective_from": "2026-11-01",
            "source_url": "https://example.test/pricing",
            "verified": False,
            "meters": meters,
            "limits": {"max_output_tokens": 1000},
        }
    )


@pytest.mark.parametrize(
    ("catalog_id", "openai_host", "unsure"),
    [
        ("openai/m", False, True),  # a LiteLLM proxy or another compatible server
        ("openai/m", True, False),  # OpenAI's own hosts
        ("azure_openai/m", False, False),
        ("bedrock/m", False, False),
        ("google/m", False, False),
    ],
)
def test_m50_unpriced_cache_writes_raise_the_cost_only_behind_a_compatible_server(
    catalog_id: str, openai_host: bool, unsure: bool
) -> None:
    """Where the rule applies is one condition, `core.cost.compatible_server`; no writes, or an
    entry with a write price, never makes the cost unsure. (An `anthropic` entry must price writes,
    M-27.)"""
    entry = scoped(catalog_id)
    writes = Usage(input_tokens=100, output_tokens=10, cache_write_tokens=50)
    assert unpriced_writes(entry, writes, openai_host=openai_host) is unsure
    assert not unpriced_writes(entry, Usage(100, 10), openai_host=openai_host)
    priced_writes = entry.model_copy(
        update={"meters": entry.meters.model_copy(update={"cache_write_per_mtok": Decimal(4)})}
    )
    assert not unpriced_writes(priced_writes, writes, openai_host=openai_host)


# Routes the warning must leave alone: a data residency host (OpenAI's own), an entry that is not
# for chat, and an id whose newer entry prices writes.
QUIET_MODELS = f"""\
  eu-host:
    catalog_id: openai/residency-no-write-price
    deployments: [{{provider: openai, base_url: "https://eu.api.openai.com/v1"}}]
  embed:
    catalog_id: openai/litellm-embed
    deployments: [{{provider: openai, base_url: "{LITELLM}"}}]
  repriced:
    catalog_id: openai/litellm-repriced
    deployments: [{{provider: openai, base_url: "{LITELLM}"}}]
"""
CHAT_METERS = '{input_per_mtok: "2", output_per_mtok: "10"}'
QUIET_PRICES = "".join(
    f"""\
  - id: {price_id}
    mode: {mode}
    currency: USD
    effective_from: "{day}"
    source_url: https://example.test/pricing
    verified: false
    meters: {meters}
{more}"""
    for price_id, mode, day, meters, more in (
        (
            "openai/residency-no-write-price",
            "chat",
            "2026-11-01",
            CHAT_METERS,
            "    regions: [eu]\n    limits: {max_output_tokens: 1000}\n",
        ),
        ("openai/litellm-embed", "embedding", "2026-11-01", '{input_per_mtok: "0.1"}', ""),
        (
            "openai/litellm-repriced",
            "chat",
            "2026-10-01",
            CHAT_METERS,
            "    limits: {max_output_tokens: 1000}\n",
        ),
        (
            "openai/litellm-repriced",
            "chat",
            "2026-11-01",
            '{input_per_mtok: "2", cache_write_per_mtok: "4", output_per_mtok: "10"}',
            "    limits: {max_output_tokens: 1000}\n",
        ),
    )
)


@async_test
async def test_m50_a_compatible_server_route_without_a_write_price_is_warned_about(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """At start and in `check-config`: only the chat or Responses `openai` route to a server other
    than OpenAI's own whose entry prices no writes; not a priced one, OpenAI's own hosts (a data
    residency one included), Azure, an embedding entry, or an id whose newer entry prices writes.
    A warning, not a refusal: a model there may never write a cache."""
    models, prices = MODELS + QUIET_MODELS, PRICES + QUIET_PRICES
    async with open_stack(tmp_path, models=models, catalog_override=prices) as s:
        (line,) = (w for w in s.settings.override_warnings if "cache_write_per_mtok" in w)
        assert line.startswith("models.no-write-price: openai/litellm-no-write-price ")
        serve.print_start_warnings(s.settings, NOW_MS)
        assert f"warning: {line}" in capsys.readouterr().err
        report = check_config(s.settings.source, env=ENV, now_ms=NOW_MS)
        assert report.ok
        assert [w for w in report.override_warnings if "cache_write_per_mtok" in w] == [line]
        # Without a clock: only an id no entry of which prices writes.
        assert unpriced_write_routes(s.settings.routes, s.settings.catalog, None) == [line]
