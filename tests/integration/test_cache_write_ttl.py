"""Cache writes charged by lifetime, through the gateway (M-54, T-PRV-04, ADR-0064).

Anthropic bills a 5-minute write at 1.25 times the input price and a 1-hour write at twice it; the
bundled entries price both (`cache_write_5m_per_mtok`, `cache_write_1h_per_mtok`) and keep the
1-hour price in `cache_write_per_mtok` for writes an answer does not split. The hold is unchanged:
the whole prompt at the dearest input meter. The ledger records each lifetime's writes per call,
and GET /usage sums them.
"""

import json
from pathlib import Path

import pytest

from spendgate.core.cost import Usage, actual_cost
from spendgate.providers.port import Json
from tests.contract.providers.openai.test_litellm_cache_writes import litellm_usage
from tests.fakes import Script
from tests.integration.harness import (
    CHAT,
    MESSAGES_PATH,
    MODELS,
    NOW_MS,
    Stack,
    async_test,
    open_stack,
)
from tests.integration.stream_rig import sse
from tests.integration.test_admin import BASE
from tests.integration.test_admin_support import open_admin

LITELLM = "https://litellm.upstream.test"
ROUTES = (
    MODELS
    + f"""\
  old:
    catalog_id: anthropic/claude-test-old
    deployments: [{{provider: anthropic, base_url: "https://anthropic.upstream.test"}}]
  own-1h:
    catalog_id: anthropic/claude-test-own-1h
    deployments: [{{provider: anthropic, base_url: "https://anthropic.upstream.test"}}]
  five-only:
    catalog_id: anthropic/claude-test-five-only
    deployments: [{{provider: anthropic, base_url: "https://anthropic.upstream.test"}}]
  litellm:
    catalog_id: openai/litellm-sonnet-split
    deployments: [{{provider: openai, base_url: "{LITELLM}", model: anthropic/claude-sonnet-5-5}}]
  litellm-own-1h:
    catalog_id: openai/litellm-own-1h
    deployments: [{{provider: openai, base_url: "{LITELLM}", model: anthropic/claude-haiku-5-5}}]
"""
)


def price(price_id: str, mode: str, writes: str) -> str:
    return f"""\
  - id: {price_id}
    mode: {mode}
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: false
    meters: {{input_per_mtok: "0.1", cached_input_per_mtok: "0.01", output_per_mtok: "0.5",
             {writes}}}
    limits: {{max_output_tokens: 1000}}
"""


# Test prices. `old`: a catalog written before M-54 (one write price, the 1-hour one). `own-1h`: an
# operator's 1-hour price below twice the input. `five-only`: the 5-minute price alone.
PRICES = "".join(
    (
        price("anthropic/claude-test-old", "messages", 'cache_write_per_mtok: "0.2"'),
        price(
            "anthropic/claude-test-own-1h", "messages",
            'cache_write_per_mtok: "0.15", cache_write_1h_per_mtok: "0.15"',
        ),
        price(
            "anthropic/claude-test-five-only", "messages",
            'cache_write_per_mtok: "0.125", cache_write_5m_per_mtok: "0.125"',
        ),
        price(
            "openai/litellm-sonnet-split", "chat",
            'cache_write_per_mtok: "0.2", cache_write_5m_per_mtok: "0.125", '
            'cache_write_1h_per_mtok: "0.2"',
        ),
        price(
            "openai/litellm-own-1h", "chat",
            'cache_write_per_mtok: "0.15", cache_write_1h_per_mtok: "0.15"',
        ),
    )
)  # fmt: skip
PLAIN, WRITTEN, OUT = 10, 4_000, 20
SSE = (("content-type", "text/event-stream"),)


def anthropic_usage(five: int, hour: int, *, split: bool = True) -> dict[str, Json]:
    usage: dict[str, Json] = {
        "input_tokens": PLAIN,
        "output_tokens": OUT,
        "cache_creation_input_tokens": five + hour,
        "cache_read_input_tokens": 0,
    }
    lifetimes = {"ephemeral_5m_input_tokens": five, "ephemeral_1h_input_tokens": hour}
    return usage | ({"cache_creation": lifetimes} if split else {})


def anthropic_body(usage: dict[str, Json], stream: bool) -> bytes:
    text = [{"type": "text", "text": "Hi"}]
    message = {"id": "msg_1", "type": "message", "role": "assistant", "content": text}
    if not stream:
        return json.dumps(message | {"stop_reason": "end_turn", "usage": usage}).encode()
    start = {k: v for k, v in usage.items() if k != "output_tokens"} | {"output_tokens": 1}
    delta = {
        "output_tokens": OUT,
        "cache_creation_input_tokens": usage["cache_creation_input_tokens"],
    }
    events: list[tuple[str, dict[str, object]]] = [
        ("message_start", {"type": "message_start", "message": message | {"usage": start}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": "Hi"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                           "usage": delta}),
        ("message_stop", {"type": "message_stop"}),
    ]  # fmt: skip
    return b"".join(sse(data, event) for event, data in events)


def chat_body(usage: Json, stream: bool) -> bytes:
    choice = {
        "index": 0,
        "message": {"role": "assistant", "content": "Hi"},
        "finish_reason": "stop",
    }
    if not stream:
        answer = {"id": "c", "object": "chat.completion", "choices": [choice], "usage": usage}
        return json.dumps(answer).encode()
    delta = {"index": 0, "delta": {"content": "Hi"}, "finish_reason": "stop"}
    chunks: list[dict[str, object]] = [
        {"id": "c", "object": "chat.completion.chunk", "choices": [delta]},
        {"id": "c", "object": "chat.completion.chunk", "choices": [], "usage": usage},
    ]
    return b"".join(sse(chunk) for chunk in chunks) + b"data: [DONE]\n\n"


def mark(ttl: str | None) -> dict[str, str]:
    return {"type": "ephemeral"} | ({"ttl": ttl} if ttl else {})


async def call(s: Stack, route: str, answer: bytes, *, stream: bool, ttl: str | None = "5m") -> int:
    """One call answered with `answer`: what the ledger charged it."""
    s.fake.enqueue(Script(status=200, body=answer, headers=SSE if stream else ()))
    part = {"type": "text", "text": "a long, cached prompt", "cache_control": mark(ttl)}
    sent: dict[str, object] = {"model": route, "max_tokens": 1000}
    sent["messages"] = [{"role": "user", "content": [part]}]
    path = CHAT if route.startswith("litellm") else MESSAGES_PATH
    resp = await s.post(path, sent | ({"stream": True} if stream else {}))
    assert resp.status_code == 200, resp.text
    (row,) = await s.ledger.get_calls(s.observer.settled[-1].request_id)
    assert row.charged_nano == row.usage_cost_nano  # its usage: the prompt is small, the writes not
    return row.charged_nano


def priced(s: Stack, route: str, usage: Usage) -> int:
    entry = s.settings.routes[route].price(s.settings.catalog, NOW_MS)
    return s.settings.catalog.in_ledger(actual_cost(entry, usage)).nano


def usage(five: int, hour: int, unsplit: int = 0) -> Usage:
    written = five + hour + unsplit
    return Usage(
        input_tokens=PLAIN + written,
        output_tokens=OUT,
        cache_write_tokens=written,
        cache_write_5m_tokens=five,
        cache_write_1h_tokens=hour,
    )


def nano_per_token(per_mtok: str) -> int:
    return int(float(per_mtok) * 1000)  # nano-USD per token at a price per 1M tokens


@pytest.mark.parametrize("stream", [False, True])
@async_test
async def test_m54_a_bundled_anthropic_write_is_charged_at_the_price_of_its_lifetime(
    tmp_path: Path, stream: bool
) -> None:
    """Bundled Haiku 5.5: input 0.10, 5-minute write 0.125 (1.25x), 1-hour write 0.20 (2x)."""
    plain_and_out = PLAIN * 100 + OUT * 500  # nano-USD: input 0.10 and output 0.50 per 1M
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        five = await call(
            s, "haiku", anthropic_body(anthropic_usage(WRITTEN, 0), stream), stream=stream
        )
        assert five == WRITTEN * 125 + plain_and_out == priced(s, "haiku", usage(WRITTEN, 0))
        hour = await call(
            s, "haiku", anthropic_body(anthropic_usage(0, WRITTEN), stream), stream=stream, ttl="1h"
        )
        assert hour == WRITTEN * 200 + plain_and_out
        mixed = await call(
            s, "haiku", anthropic_body(anthropic_usage(1_000, 3_000), stream), stream=stream
        )
        assert mixed == 1_000 * 125 + 3_000 * 200 + plain_and_out
        unsplit = anthropic_body(anthropic_usage(WRITTEN, 0, split=False), stream)
        assert await call(s, "haiku", unsplit, stream=stream) == hour  # the fallback: 1-hour price
        garbled = anthropic_usage(WRITTEN, 0) | {
            "cache_creation": {"ephemeral_5m_input_tokens": "x"}
        }
        assert await call(s, "haiku", anthropic_body(garbled, stream), stream=stream) == hour
        iterated = anthropic_usage(WRITTEN, 0) | {"iterations": [{"type": "compaction"}]}
        assert await call(s, "haiku", anthropic_body(iterated, stream), stream=stream) == hour


@pytest.mark.parametrize("stream", [False, True])
@async_test
async def test_m54_an_old_catalog_entry_charges_every_write_at_its_one_price(
    tmp_path: Path, stream: bool
) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        for five, hour in ((WRITTEN, 0), (0, WRITTEN), (0, 0)):
            unsplit = WRITTEN - five - hour
            body = anthropic_body(anthropic_usage(five, hour + unsplit), stream)
            charged = await call(s, "old", body, stream=stream, ttl="1h")
            assert charged == WRITTEN * 200 + PLAIN * 100 + OUT * 500


@pytest.mark.parametrize("stream", [False, True])
@async_test
async def test_m54_a_litellm_answer_is_charged_by_the_lifetime_it_reports(
    tmp_path: Path, stream: bool
) -> None:
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        raw = litellm_usage("1.95", plain=PLAIN, read=0, five_min=1_000, one_hour=3_000, out=OUT)
        charged = await call(s, "litellm", chat_body(raw, stream), stream=stream)
        if stream:  # a LiteLLM stream's split is not read (ADR-0064): every write at the fallback
            assert charged == WRITTEN * 200 + PLAIN * 100 + OUT * 500
        else:
            assert charged == 1_000 * 125 + 3_000 * 200 + PLAIN * 100 + OUT * 500
            assert charged == priced(s, "litellm", usage(1_000, 3_000))
        iterated = raw | {"iterations": [{"type": "compaction", "cache_creation_input_tokens": 9}]}
        assert await call(s, "litellm", chat_body(iterated, stream), stream=stream) == (
            WRITTEN * 200 + PLAIN * 100 + OUT * 500
        )  # iterations: no split
        old = litellm_usage("1.76", plain=PLAIN, read=0, five_min=1_000, one_hour=3_000, out=OUT)
        assert await call(s, "litellm", chat_body(old, stream), stream=stream) == (
            WRITTEN * 200 + PLAIN * 100 + OUT * 500
        )  # no split: every write at the fallback


@pytest.mark.parametrize(("route", "path"), [("own-1h", MESSAGES_PATH), ("litellm-own-1h", CHAT)])
@async_test
async def test_m54_a_1_hour_mark_is_accepted_where_the_entry_prices_1_hour_writes(
    tmp_path: Path, route: str, path: str
) -> None:
    """An operator's own 1-hour price serves 1-hour marks, even below twice the input (which the
    M-51 rule alone would refuse); an entry with no 1-hour price refuses them before any hold."""
    async with open_stack(tmp_path, models=ROUTES, catalog_override=PRICES) as s:
        body = anthropic_body(anthropic_usage(0, WRITTEN), False)
        if path == CHAT:
            body = chat_body(litellm_usage("1.95", plain=PLAIN, read=0, five_min=0,
                                           one_hour=WRITTEN, out=OUT), False)  # fmt: skip
        assert (
            await call(s, route, body, stream=False, ttl="1h")
            == priced(s, route, usage(0, WRITTEN))
            == WRITTEN * 150 + PLAIN * 100 + OUT * 500
        )
        held, calls = len(s.observer.held), s.fake.calls
        part = {"type": "text", "text": "hi", "cache_control": mark("1h")}
        sent = {
            "model": "five-only",
            "max_tokens": 10,
            "messages": [{"role": "user", "content": [part]}],
        }
        resp = await s.post(MESSAGES_PATH, sent)
        assert resp.status_code == 400, resp.text
        assert "cache_write_1h_per_mtok" in resp.json()["error"]["message"]
        assert len(s.observer.held) == held and s.fake.calls == calls


@async_test
async def test_m54_the_ledger_records_each_lifetime_and_usage_sums_them(tmp_path: Path) -> None:
    async with open_admin(tmp_path, models=ROUTES, catalog_override=PRICES) as a:
        s = a.stack
        await call(s, "haiku", anthropic_body(anthropic_usage(1_000, 3_000), False), stream=False)
        row = await s.ledger.get_call(s.observer.settled[-1].request_id)
        assert row is not None
        assert (
            row["tokens_cache_write"],
            row["tokens_cache_write_5m"],
            row["tokens_cache_write_1h"],
        ) == (4_000, 1_000, 3_000)
        await call(
            s, "haiku", anthropic_body(anthropic_usage(500, 0, split=False), True), stream=True
        )
        report = await a.ok("GET", f"{BASE}/usage", params={"by": "model"})
        rows = report["rows"]
        assert isinstance(rows, list)
        [haiku] = [r for r in rows if r["group"]["model"] == "anthropic/claude-haiku-5-5"]
        assert (haiku["tokens_cache_write"], haiku["tokens_cache_write_5m"]) == (4_500, 1_000)
        assert haiku["tokens_cache_write_1h"] == 3_000
        listed = await a.ok("GET", f"{BASE}/calls", params={"limit": 1})
        calls = listed["data"]
        assert isinstance(calls, list)
        [last] = calls
        assert (last["tokens_cache_write_5m"], last["tokens_cache_write_1h"]) == (0, 0)
