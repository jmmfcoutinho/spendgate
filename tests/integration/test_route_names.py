"""A LiteLLM name such as `anthropic/claude-sonnet-5-5` routes as it is sent (ADR-0057, #188).

The app sends the name its upstream (a LiteLLM proxy, OpenAI-compatible) expects. The route key is
that name, the deployment's `model` is what is sent upstream, and the catalog id prices the call.
A name without a route is still refused before anything is held or sent.
"""

from decimal import Decimal
from pathlib import Path

from spendgate.core.cost import Usage, actual_cost
from tests.integration.harness import MODELS, NOW_MS, Stack, async_test, open_stack

LITELLM = "https://litellm.upstream.test"
ROUTES = (
    MODELS
    + f"""\
  anthropic/claude-sonnet-5-5:
    catalog_id: openai/anthropic/claude-sonnet-5-5
    deployments: [{{provider: openai, base_url: "{LITELLM}"}}]
  gemini/gemini-3.1-pro-preview:
    catalog_id: openai/litellm-gemini-pro
    deployments:
      - {{provider: openai, base_url: "{LITELLM}", model: gemini/gemini-3.1-pro-preview}}
"""
)
# Test prices, not the providers' own: what the operator writes for a model behind the proxy.
PRICES = "".join(
    f"""\
  - id: {price_id}
    mode: chat
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: false
    meters: {{input_per_mtok: "3", output_per_mtok: "15"}}
    limits: {{max_output_tokens: 1000}}
"""
    for price_id in ("openai/anthropic/claude-sonnet-5-5", "openai/litellm-gemini-pro")
)


def cost(s: Stack, alias: str) -> int:
    """What the fake's default usage (10 in, 5 out) costs at the alias's catalog entry."""
    entry = s.settings.routes[alias].price(s.settings.catalog, NOW_MS)
    return s.settings.catalog.in_ledger(
        actual_cost(entry, Usage(input_tokens=10, output_tokens=5))
    ).nano


@async_test
async def test_a_litellm_name_is_sent_upstream_as_the_deployment_model_and_charged(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        for alias in ("anthropic/claude-sonnet-5-5", "gemini/gemini-3.1-pro-preview"):
            spent = (await s.totals())[0]
            resp = await s.chat(alias)
            assert resp.status_code == 200, resp.text
            sent = s.fake.requests[-1]
            assert sent.headers["host"] == "litellm.upstream.test"
            assert sent.json()["model"] == alias  # the default (catalog) model or the one set
            assert (await s.totals()) == (spent + cost(s, alias), 0)
        assert cost(s, "anthropic/claude-sonnet-5-5") == int(Decimal("0.000105") * 10**9)


@async_test
async def test_a_litellm_name_without_a_route_is_refused_before_any_hold(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        for name in ("gemini/gemini-unrouted", "anthropic/claude-opus-5-5"):
            resp = await s.chat(name)
            assert resp.status_code == 403, resp.text
            assert resp.json()["error"]["code"] == "model_not_allowed"
        assert not s.observer.held
        assert await s.totals() == (0, 0)
        s.assert_no_contact()


@async_test
async def test_a_key_allow_list_matches_a_slash_alias_or_its_catalog_id(tmp_path: Path) -> None:
    """An allow list names aliases or catalog ids; a glob such as `anthropic/*` matches both."""
    alias = "anthropic/claude-sonnet-5-5"
    cases = {
        ("anthropic/*",): 200,
        ("openai/anthropic/*",): 200,
        ("gemini/*",): 403,
    }
    for i, (allowed, status) in enumerate(cases.items()):
        here = tmp_path / str(i)
        here.mkdir()
        async with open_stack(
            here, models=ROUTES, catalog_override=PRICES, allowed_models=allowed
        ) as s:
            assert (await s.chat(alias)).status_code == status, allowed
