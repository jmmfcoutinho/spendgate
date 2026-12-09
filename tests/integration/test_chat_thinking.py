"""`thinking` on chat completions to an OpenAI-compatible server (M-48, ADR-0058, #189).

Thinking tokens are output tokens inside the one ceiling that is held and forwarded (M-15). The
field is forwarded unchanged, the hold's output part stays the ceiling (the field's own bytes count
as input, like any other), and a budget that is not below the ceiling is refused before the hold.
It is refused where the provider does not take it: OpenAI's own hosts and Azure OpenAI.
"""

from pathlib import Path

from spendgate.core.cost import Usage, actual_cost
from tests.integration.harness import MODELS, NOW_MS, Stack, async_test, open_stack

BUDGET = 64
THINKING = {"type": "enabled", "budget_tokens": BUDGET, "display": "summarized"}
ROUTES = (
    MODELS
    + """\
  openai-own:
    catalog_id: openai/gpt-6-luna
    deployments: [{provider: openai, base_url: "https://api.openai.com/v1"}]
  az:
    catalog_id: azure_openai/global.gpt-5.5
    deployments:
      - {provider: azure_openai, base_url: "https://a.openai.azure.com",
         credential: "env:OPENAI_KEY", model: prod}
"""
)


def priced(s: Stack, alias: str, usage: Usage) -> int:
    entry = s.settings.routes[alias].price(s.settings.catalog, NOW_MS)
    return s.settings.catalog.in_ledger(actual_cost(entry, usage)).nano


async def refused_before_any_hold(s: Stack, alias: str, thinking: object, param: str) -> None:
    resp = await s.chat(alias, thinking=thinking)
    assert resp.status_code == 400, resp.text
    error = resp.json()["error"]
    assert (error["code"], error["param"]) == ("invalid_request", param), thinking
    assert not s.observer.held
    assert await s.totals() == (0, 0)
    s.assert_no_contact()


@async_test
async def test_m48_thinking_is_forwarded_unchanged_and_held_within_the_ceiling(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=ROUTES) as s:
        assert (await s.chat("alpha")).status_code == 200
        resp = await s.chat("alpha", thinking=THINKING)
        assert resp.status_code == 200, resp.text
        sent = s.fake.requests[-1].json()
        assert sent["thinking"] == THINKING
        assert sent["max_completion_tokens"] == 100  # the one ceiling, as without the field
        without, with_thinking = (h.hold.nano for h in s.observer.held)
        # Only the field's own bytes are added, as input: the budget is not held on top of the
        # ceiling, which already covers it.
        budget = priced(s, "alpha", Usage(output_tokens=BUDGET))
        assert without < with_thinking < without + budget
        once = priced(s, "alpha", Usage(input_tokens=10, output_tokens=5))  # the fake's usage
        assert await s.totals() == (2 * once, 0)


@async_test
async def test_m48_a_thinking_budget_not_below_the_ceiling_is_refused_before_any_hold(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=ROUTES) as s:
        for budget in (100, 101):  # the harness sends max_tokens 100
            thinking = {"type": "enabled", "budget_tokens": budget}
            await refused_before_any_hold(s, "alpha", thinking, "thinking.budget_tokens")


@async_test
async def test_m48_a_thinking_object_outside_the_allowlist_is_refused_before_any_hold(
    tmp_path: Path,
) -> None:
    cases: list[tuple[object, str]] = [
        ("enabled", "thinking"),
        ({"type": "enabled", "budget_tokens": 8, "effort": "high"}, "thinking.effort"),
        ({"type": "on", "budget_tokens": 8}, "thinking.type"),
        ({"budget_tokens": 8}, "thinking.type"),
        ({"type": "enabled", "budget_tokens": True}, "thinking.budget_tokens"),
        ({"type": "enabled", "budget_tokens": 0}, "thinking.budget_tokens"),
        ({"type": "enabled", "budget_tokens": "64"}, "thinking.budget_tokens"),
        ({"type": "enabled", "display": 1}, "thinking.display"),
        ({"type": "adaptive", "display": "full"}, "thinking.display"),
        ({"type": "adaptive", "display": "Updates"}, "thinking.display"),
        ({"type": "disabled", "display": "updates"}, "thinking.display"),
        # Fields a type does not take in Anthropic's reference (`ThinkingConfig*`).
        ({"type": "adaptive", "budget_tokens": 8}, "thinking.budget_tokens"),
        ({"type": "disabled", "display": "omitted"}, "thinking.display"),
        ({"type": "between_tools", "budget_tokens": 8}, "thinking.budget_tokens"),
        ({"type": "between_tools", "display": "summarized"}, "thinking.display"),
    ]
    async with open_stack(tmp_path, models=ROUTES) as s:
        for thinking, param in cases:
            await refused_before_any_hold(s, "alpha", thinking, param)


@async_test
async def test_m48_every_thinking_type_anthropic_documents_is_forwarded_as_sent(
    tmp_path: Path,
) -> None:
    """`between_tools` is Claude Sonnet 5.5's lowest setting: it rejects `disabled`."""
    shapes: list[dict[str, object]] = [
        {"type": "enabled", "budget_tokens": 16, "display": "summarized"},
        {"type": "adaptive", "display": "omitted"},
        {"type": "adaptive", "display": "updates"},  # beta: the server adds its header
        {"type": "enabled", "budget_tokens": 16, "display": "updates"},
        {"type": "adaptive"},
        {"type": "disabled"},
        {"type": "between_tools"},
    ]
    async with open_stack(tmp_path, models=ROUTES) as s:
        for thinking in shapes:
            resp = await s.chat("alpha", thinking=thinking)
            assert resp.status_code == 200, (thinking, resp.text)
            assert s.fake.requests[-1].json()["thinking"] == thinking


@async_test
async def test_m48_thinking_is_refused_on_azure_openai_before_any_hold(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=ROUTES) as s:
        await refused_before_any_hold(s, "az", THINKING, "thinking")


@async_test
async def test_m48_thinking_is_never_sent_to_openais_own_hosts(tmp_path: Path) -> None:
    async with open_stack(tmp_path, models=ROUTES) as s:
        resp = await s.chat("openai-own", thinking=THINKING)
        assert resp.status_code == 400, resp.text
        assert resp.json()["error"]["param"] == "thinking"
        assert await s.totals() == (0, 0)  # held, then released: nothing was sent
        s.assert_no_contact()
