"""A 1-hour cache mark on `/v1/messages` needs a write price of twice the input (M-51).

Anthropic bills a 1-hour cache write at twice the input price. The bundled entries store that price,
so they serve 1-hour marks; an operator's entry with the 5-minute price (1.25 times) would hold and
book a 1-hour write below its bill, so such a mark is refused there before any hold, and a 5-minute
mark is still served.
"""

from pathlib import Path

from tests.integration.harness import MESSAGES_PATH, MODELS, Stack, async_test, open_stack

ROUTES = (
    MODELS
    + """\
  haiku-5m:
    catalog_id: anthropic/claude-test-5m
    deployments: [{provider: anthropic, base_url: "https://anthropic.upstream.test"}]
"""
)
PRICES = """\
  - id: anthropic/claude-test-5m
    mode: messages
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: false
    meters:
      input_per_mtok: "0.1"
      cached_input_per_mtok: "0.01"
      cache_write_per_mtok: "0.125"
      output_per_mtok: "0.5"
    limits: {max_output_tokens: 1000}
"""


def body(route: str, ttl: str | None) -> dict[str, object]:
    mark: dict[str, str] = {"type": "ephemeral"} | ({"ttl": ttl} if ttl else {})
    text = {"type": "text", "text": "a long, cached prompt", "cache_control": mark}
    return {"model": route, "max_tokens": 40, "messages": [{"role": "user", "content": [text]}]}


async def status(s: Stack, route: str, ttl: str | None) -> int:
    return (await s.post(MESSAGES_PATH, body(route, ttl))).status_code


@async_test
async def test_m51_a_1_hour_cache_mark_on_messages_needs_a_write_price_of_twice_the_input(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        assert await status(s, "haiku", "1h") == 200  # bundled: the 1-hour price, twice the input
        assert await status(s, "haiku-5m", "5m") == 200
        assert await status(s, "haiku-5m", None) == 200
        held, calls = len(s.observer.held), s.fake.calls
        resp = await s.post(MESSAGES_PATH, body("haiku-5m", "1h"))
        assert resp.status_code == 400, resp.text
        error = resp.json()["error"]
        assert error["param"] == "messages[0].content[0].cache_control"
        assert "1-hour" in error["message"]
        assert len(s.observer.held) == held and s.fake.calls == calls
