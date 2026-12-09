"""An agent app on the LiteLLM SDK runs through spendgate unchanged (ADR-0058, ADR-0061).

The bodies are the ones the SDK sent (LiteLLM 1.113.0, `tests/data/litellm_sweep/`, fake values):
two-turn tool loops for Claude and Gemini 3, where the second turn appends the model's answer as
LiteLLM returned it, and a Claude agent turn that marks its system prompt for caching. Each is
accepted and forwarded unchanged but for the one ceiling (M-15) and `store`, and held at least for
what it sends: history fields at their bytes (M-42), a cached prompt at the cache write price
(M-51). Route keys are the names LiteLLM sends (ADR-0057).
"""

import json
from pathlib import Path
from typing import Any

from spendgate.core.cost import Estimate, Usage, actual_cost
from spendgate.core.estimate import RequestKind, estimate
from spendgate.core.heuristic import utf8_bound
from tests.integration.harness import MODELS, NOW_MS, Stack, async_test, open_stack

DATA = Path(__file__).parent.parent / "data" / "litellm_sweep"
LITELLM = "https://litellm.upstream.test"
CLAUDE = ("anthropic/claude-sonnet-5-5", "anthropic/claude-opus-5-5")
GEMINI = "gemini/gemini-3.1-pro-preview"
UNCACHED = "anthropic/claude-sonnet-5-5-uncached"
ROUTES = MODELS + "".join(
    f"""\
  {name}:
    catalog_id: openai/litellm-{i}
    deployments: [{{provider: openai, base_url: "{LITELLM}", model: {upstream}}}]
"""
    for i, name in enumerate((*CLAUDE, GEMINI, UNCACHED))
    if (upstream := name.removesuffix("-uncached"))
)
# Test prices, not the providers' own: what an operator writes for models behind the proxy. The
# Claude entries price cache writes, the first at the 1-hour price (twice the input) and the second
# at the 5-minute one (1.25 times); the Gemini one and the uncached Claude route do not.
_WRITES = ('cache_write_per_mtok: "6", ', 'cache_write_per_mtok: "3.75", ')
PRICES = "".join(
    f"""\
  - id: openai/litellm-{i}
    mode: chat
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: false
    meters: {{input_per_mtok: "3", {_WRITES[i] if i < len(CLAUDE) else ""}output_per_mtok: "15"}}
    limits: {{max_output_tokens: 16000}}
"""
    for i in range(len(CLAUDE) + 2)
)
NOT_FORWARDED = frozenset({"max_tokens", "max_completion_tokens", "store"})
OPAQUE = ("reasoning_content", "thinking_blocks", "provider_specific_fields")


def bodies(name: str) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = json.loads((DATA / name).read_text())["bodies"]
    return recorded


def strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (k, *strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in strings(v)]
    return []


def history_bytes(body: dict[str, Any]) -> int:
    """UTF-8 bytes of LiteLLM's history fields: thinking, signatures, thought signatures."""
    found: list[str] = []
    for message in body["messages"]:
        found += strings([message.get(field) for field in OPAQUE])
        for call in message.get("tool_calls") or []:
            found += strings(call.get("provider_specific_fields"))
    return sum(map(utf8_bound, found))


def price(s: Stack, alias: str, usage: Usage) -> int:
    entry = s.settings.routes[alias].price(s.settings.catalog, NOW_MS)
    return s.settings.catalog.in_ledger(actual_cost(entry, usage)).nano


async def forwarded_unchanged(s: Stack, body: dict[str, Any]) -> int:
    """Posts `body`; returns its hold, once it was sent as the client wrote it."""
    resp = await s.post("/v1/chat/completions", body)
    assert resp.status_code == 200, resp.text
    sent = dict(s.fake.requests[-1].json())
    assert sent["max_completion_tokens"] == body["max_tokens"]
    if body.get("stream") is True and "stream_options" not in body:  # forced, its chunk hidden
        assert sent.pop("stream_options") == {"include_usage": True}
    assert {k: v for k, v in sent.items() if k not in NOT_FORWARDED} == {
        k: v for k, v in body.items() if k not in NOT_FORWARDED
    }
    return s.observer.held[-1].hold.nano


async def two_turns(tmp_path: Path, alias: str, fixture: str) -> None:
    first, second = bodies(fixture)
    assert first["model"] == second["model"] == alias
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        held = [await forwarded_unchanged(s, body) for body in (first, second)]
        # The second turn holds its history fields at no less than their bytes, at input prices.
        added = history_bytes(second)
        assert added > 0
        assert held[1] - held[0] >= price(s, alias, Usage(input_tokens=added))
        assert (await s.totals())[1] == 0  # every hold settled


@async_test
async def test_m42_a_claude_tool_loop_from_the_litellm_sdk_is_forwarded_unchanged(
    tmp_path: Path,
) -> None:
    await two_turns(tmp_path, CLAUDE[0], "claude_tool_loop.json")


@async_test
async def test_m42_a_streamed_claude_tool_loop_from_the_litellm_sdk_is_forwarded_unchanged(
    tmp_path: Path,
) -> None:
    await two_turns(tmp_path, CLAUDE[1], "claude_tool_loop_stream.json")


@async_test
async def test_m42_a_gemini_3_tool_loop_with_a_thought_signature_is_forwarded_unchanged(
    tmp_path: Path,
) -> None:
    second = bodies("gemini_tool_loop.json")[1]
    call = second["messages"][2]["tool_calls"][0]
    assert set(call["provider_specific_fields"]) == {"thought_signature"}
    await two_turns(tmp_path, GEMINI, "gemini_tool_loop.json")


@async_test
async def test_m51_a_cached_agent_turn_is_forwarded_unchanged_and_held_as_written_in_full(
    tmp_path: Path,
) -> None:
    (body,) = bodies("claude_agent_turn_cached.json")
    assert body["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        held = await forwarded_unchanged(s, body)
        entry = s.settings.routes[CLAUDE[0]].price(s.settings.catalog, NOW_MS)
        est = estimate(RequestKind.CHAT, body, entry=entry)
        assert isinstance(est, Estimate)
        # Every input token a cache write, at the write price: the hold still covers it.
        written = Usage(
            input_tokens=est.input_tokens,
            cache_write_tokens=est.input_tokens,
            output_tokens=body["max_tokens"],
        )
        assert held >= price(s, CLAUDE[0], written)
        plain = Usage(input_tokens=est.input_tokens, output_tokens=body["max_tokens"])
        assert held > price(s, CLAUDE[0], plain)


@async_test
async def test_m51_a_cached_agent_turn_is_refused_before_any_hold_without_a_write_price(
    tmp_path: Path,
) -> None:
    (body,) = bodies("claude_agent_turn_cached.json")
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        for alias in (UNCACHED, GEMINI):
            resp = await s.post("/v1/chat/completions", {**body, "model": alias})
            assert resp.status_code == 400, resp.text
            error = resp.json()["error"]
            assert error["code"] == "invalid_request"
            assert error["param"] == "messages[0].content[0].cache_control"
            assert "cache_write_per_mtok" in error["message"]
        assert not s.observer.held
        assert await s.totals() == (0, 0)
        s.assert_no_contact()


@async_test
async def test_m51_a_1_hour_cache_mark_needs_a_write_price_of_twice_the_input(
    tmp_path: Path,
) -> None:
    """Anthropic bills a 1-hour write at twice the input price. Where the entry prices writes at
    the 5-minute rate (1.25 times) the hold and the booking would fall below the bill, so a 1-hour
    mark is refused there before any hold; a 5-minute mark is still served."""
    (body,) = bodies("claude_agent_turn_cached.json")
    one_hour = {**body}
    one_hour["messages"] = [dict(m) for m in body["messages"]]
    first = one_hour["messages"][0]
    first["content"] = [dict(p) for p in first["content"]]
    first["content"][0]["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        await forwarded_unchanged(s, {**one_hour, "model": CLAUDE[0]})
        await forwarded_unchanged(s, {**body, "model": CLAUDE[1]})
        held, calls = len(s.observer.held), s.fake.calls
        resp = await s.post("/v1/chat/completions", {**one_hour, "model": CLAUDE[1]})
        assert resp.status_code == 400, resp.text
        error = resp.json()["error"]
        assert error["param"] == "messages[0].content[0].cache_control"
        assert "1-hour" in error["message"]
        assert len(s.observer.held) == held and s.fake.calls == calls
