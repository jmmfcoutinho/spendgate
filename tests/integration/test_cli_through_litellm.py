"""The `claude` CLI and the Claude Agent SDK through the gateway to a LiteLLM proxy (ADR-0062).

The upstream is an Anthropic-compatible server on a host of its own that wants a bearer token and
the LiteLLM model name as it is. The bodies, query string and headers are the ones recorded
2026-12-11 (CLI 2.1.341, claude-agent-sdk 0.2.192). Cache reads and writes are booked at their own
prices; a token count is relayed and never held or charged (M-53), and reaches a server other than
api.anthropic.com only where the deployment has `forward_count_tokens: true` (T-PRV-06).
"""

import io
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast

import httpx
import pytest

from spendgate.core.cost import Usage, actual_cost
from spendgate.core.money import Money
from spendgate.core.policy import KillSwitch, KillTarget
from spendgate.gateway.logs import JsonFormatter
from spendgate.gateway.metrics import Metrics
from spendgate.gateway.wiring import GatewayObserver
from spendgate.ledger.key_types import KeySpec
from spendgate.ledger.port import LedgerUnavailable, Refused, StopQuery
from spendgate.providers.anthropic import AnthropicConfig, AnthropicProvider
from spendgate.providers.port import Json
from tests.contract.providers.anthropic.test_cli_shapes import (
    CLI_BETAS,
    CLI_HEADERS,
    COUNT_BETAS,
    FIRST_TURN,
    MAIN_BETAS,
)
from tests.fakes import FakeUsage, Script
from tests.fakes.ledger import MoneyLedgerProxy
from tests.integration.harness import MODELS, NOW_MS, Stack, async_test, open_stack
from tests.integration.stream_rig import sse

LITELLM = "https://litellm.upstream.test"
SONNET = "anthropic/claude-sonnet-5-5"
# This LiteLLM proxy is taken not to bill counts, so it may be sent them.
FORWARD = "forward_count_tokens: true"
ROUTES = (
    MODELS
    + f"""\
  {SONNET}:
    catalog_id: {SONNET}
    deployments:
      - {{provider: anthropic, base_url: "{LITELLM}", auth: bearer_token, model: {SONNET},
         {FORWARD}}}
  claude-sonnet-5-5:
    catalog_id: {SONNET}
    deployments:
      - {{provider: anthropic, base_url: "{LITELLM}", auth: bearer_token, model: {SONNET},
         {FORWARD}}}
"""
)
PROVIDERS = {"anthropic": AnthropicProvider(AnthropicConfig(allowed_betas=CLI_BETAS))}
MESSAGES = "/v1/messages?beta=true"
COUNT = "/v1/messages/count_tokens?beta=true"
SSE = (("content-type", "text/event-stream"),)
CACHED = FakeUsage(input_tokens=1_200, output_tokens=300, cached_input_tokens=40_000,
                   cache_write_tokens=9_000)  # fmt: skip


# Sonnet 5.5's bundled price is in force from 2026-11-26; the rig starts on 2026-11-17.
PRICED_FROM = 10 * 86_400


@asynccontextmanager
async def cli_stack(tmp_path: Path, routes: str = ROUTES, **knobs: object) -> AsyncIterator[Stack]:
    """The rig with the LiteLLM routes and the CLI's betas, on a day Sonnet 5.5 is priced."""
    async with open_stack(tmp_path, models=routes, providers=PROVIDERS, **knobs) as s:  # type: ignore[arg-type]
        s.clock.advance(seconds=PRICED_FROM)
        yield s


def cli_headers(s: Stack, betas: str = MAIN_BETAS, *, bearer: bool = False) -> dict[str, str]:
    """The CLI's headers: its key in x-api-key (ANTHROPIC_API_KEY) or as a bearer token."""
    auth = {"Authorization": f"Bearer {s.secret}"} if bearer else {"x-api-key": s.secret}
    return CLI_HEADERS | {"anthropic-beta": betas} | auth


async def send(
    s: Stack, path: str, body: dict[str, Json], *, bearer: bool = False, betas: str = MAIN_BETAS
) -> httpx.Response:
    return await s.client.post(path, json=body, headers=cli_headers(s, betas, bearer=bearer))


def booked(s: Stack, usage: FakeUsage) -> int:
    """What the catalog says the usage costs: cache reads and writes at their own prices."""
    entry = s.settings.routes[SONNET].price(s.settings.catalog, s.clock.now())
    plain = usage.input_tokens + usage.cached_input_tokens + usage.cache_write_tokens
    used = Usage(plain, usage.output_tokens, usage.cached_input_tokens, usage.cache_write_tokens)
    return s.settings.catalog.in_ledger(actual_cost(entry, used)).nano


async def charged(s: Stack) -> int:
    (row,) = await s.ledger.get_calls(s.observer.settled[-1].request_id)
    return row.charged_nano


def tool_use_stream(usage: FakeUsage) -> bytes:
    """A streamed turn that ends in a tool call, as the Messages API streams one."""
    start: dict[str, object] = {
        "type": "message_start",
        "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "content": [],
            "usage": {"input_tokens": usage.input_tokens, "output_tokens": 1,
                      "cache_creation_input_tokens": usage.cache_write_tokens,
                      "cache_read_input_tokens": usage.cached_input_tokens},
        },
    }  # fmt: skip
    block = {"type": "tool_use", "id": "toolu_01", "name": "Read", "input": {}}
    events: list[tuple[dict[str, object], str]] = [
        (start, "message_start"),
        ({"type": "content_block_start", "index": 0, "content_block": block},
         "content_block_start"),
        ({"type": "content_block_delta", "index": 0,
          "delta": {"type": "input_json_delta", "partial_json": '{"file_path": "a"}'}},
         "content_block_delta"),
        ({"type": "content_block_stop", "index": 0}, "content_block_stop"),
        ({"type": "message_delta", "delta": {"stop_reason": "tool_use"},
          "usage": {"output_tokens": usage.output_tokens}}, "message_delta"),
        ({"type": "message_stop"}, "message_stop"),
    ]  # fmt: skip
    return b"".join(sse(payload, name) for payload, name in events)


@pytest.mark.parametrize("bearer", [False, True])
@async_test
async def test_a_streamed_first_turn_reaches_litellm_with_its_token_and_is_charged_exactly(
    tmp_path: Path, bearer: bool
) -> None:
    async with cli_stack(tmp_path) as s:
        s.fake.enqueue(Script(usage=CACHED))
        answer = await send(s, MESSAGES, dict(FIRST_TURN) | {"model": SONNET}, bearer=bearer)
        assert answer.status_code == 200, answer.text
        assert b"event: message_stop" in answer.content
        (seen,) = s.fake.requests
        assert (seen.path, seen.query) == ("/v1/messages", {})  # the query is never forwarded
        assert seen.headers["authorization"] == "Bearer sk-ant-test-not-real"
        assert "x-api-key" not in seen.headers
        assert seen.headers["anthropic-beta"] == MAIN_BETAS
        assert not {"x-app", "x-claude-code-session-id", "x-stainless-lang"} & set(seen.headers)
        assert seen.json() == dict(FIRST_TURN) | {"model": SONNET}
        assert await charged(s) == booked(s, CACHED) == (await s.totals())[0]


@async_test
async def test_a_buffered_answer_with_cache_reads_and_writes_is_charged_exactly(
    tmp_path: Path,
) -> None:
    async with cli_stack(tmp_path) as s:
        s.fake.enqueue(Script(usage=CACHED))
        body = dict(FIRST_TURN) | {"model": "claude-sonnet-5-5", "stream": False}
        answer = await send(s, MESSAGES, body)
        assert answer.status_code == 200, answer.text
        assert s.fake.requests[0].json()["model"] == SONNET  # the CLI's default name, routed
        assert await charged(s) == booked(s, CACHED)
        assert answer.headers["x-spendgate-cost"] == s.observer.settled[-1].charged.format()


@async_test
async def test_a_tool_loop_runs_turn_after_turn_each_charged_exactly(tmp_path: Path) -> None:
    async with cli_stack(tmp_path) as s:
        s.fake.enqueue(Script(body=tool_use_stream(CACHED), headers=SSE), Script(usage=CACHED))
        first = await send(s, MESSAGES, dict(FIRST_TURN) | {"model": SONNET})
        assert first.status_code == 200, first.text
        assert b'"stop_reason": "tool_use"' in first.content
        assert await charged(s) == booked(s, CACHED)
        call: Json = {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "toolu_01", "name": "Read", "input": {"file_path": "a"}}
            ],
        }
        result: Json = {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_01", "content": "text",
             "cache_control": {"type": "ephemeral"}}]}  # fmt: skip
        turns = [*cast("list[Json]", FIRST_TURN["messages"]), call, result]
        second = await send(s, MESSAGES, dict(FIRST_TURN) | {"model": SONNET, "messages": turns})
        assert second.status_code == 200, second.text
        assert s.fake.requests[1].json()["messages"] == turns
        assert await charged(s) == booked(s, CACHED)
        assert (await s.totals())[0] == 2 * booked(s, CACHED)


@async_test
async def test_a_spent_scope_stops_the_session_cleanly_before_upstream(tmp_path: Path) -> None:
    """128,000 output tokens at Sonnet's price is a hold of 1.28 USD: a 1 USD cap refuses it
    with the Anthropic-shaped 402 the CLI does not retry."""
    async with cli_stack(tmp_path, budget="1") as s:
        answer = await send(s, MESSAGES, dict(FIRST_TURN) | {"model": SONNET})
        assert answer.status_code == 402, answer.text
        error = answer.json()
        assert error["type"] == "error" and error["error"]["code"] == "budget_exhausted"
        assert error["error"]["type"] == "billing_error"
        s.assert_no_contact()
        assert await s.totals() == (0, 0)


@async_test
async def test_a_key_output_cap_bounds_what_the_cli_may_ask_for(tmp_path: Path) -> None:
    """The CLI asks for 128,000 output tokens. A key capped lower refuses that before any hold
    (`request_too_large`, naming the cap); a request within the cap is held and sent as asked."""
    async with cli_stack(tmp_path) as s:
        made = await s.keys.create_key(
            KeySpec(s.scope.id, "capped", max_output_tokens=32_000), actor="t", now=NOW_MS
        )
        headers = CLI_HEADERS | {"anthropic-beta": MAIN_BETAS, "x-api-key": made.secret}
        body = dict(FIRST_TURN) | {"model": SONNET}
        too_many = await s.client.post(MESSAGES, json=body, headers=headers)
        assert too_many.status_code == 413, too_many.text
        assert too_many.json()["error"]["details"] == {"max_output_tokens": 32_000}
        s.assert_no_contact()
        within = await s.client.post(MESSAGES, json=body | {"max_tokens": 32_000}, headers=headers)
        assert within.status_code == 200, within.text
        assert s.fake.requests[0].json()["max_tokens"] == 32_000


@async_test
async def test_openai_routes_are_unchanged_beside_the_cli_routes(tmp_path: Path) -> None:
    async with cli_stack(tmp_path) as s:
        assert (await s.chat()).status_code == 200
        assert s.fake.requests[0].headers["authorization"] == "Bearer sk-test-openai-not-real"
        assert s.fake.requests[0].path == "/v1/chat/completions"


# --- count_tokens --------------------------------------------------------------------------------

COUNT_BODY: dict[str, Json] = {
    "model": SONNET,
    "messages": [{"role": "user", "content": "foo"}],
    "tools": FIRST_TURN["tools"],
}


async def count(s: Stack, body: dict[str, Json] = COUNT_BODY, **kw: bool) -> httpx.Response:
    return await send(s, COUNT, body, betas=COUNT_BETAS, **kw)


@pytest.mark.parametrize("bearer", [False, True])
@async_test
async def test_m53_a_token_count_is_relayed_and_never_held_or_charged(
    tmp_path: Path, bearer: bool
) -> None:
    async with cli_stack(tmp_path) as s:
        s.fake.enqueue(Script(usage=FakeUsage(input_tokens=4_321)))
        answer = await count(s, bearer=bearer)
        assert answer.status_code == 200, answer.text
        assert answer.json() == {"input_tokens": 4_321}
        assert answer.headers["x-spendgate-cost"] == Money.zero("USD").format()
        (seen,) = s.fake.requests
        assert (seen.path, seen.query) == ("/v1/messages/count_tokens", {})
        assert seen.headers["authorization"] == "Bearer sk-ant-test-not-real"
        assert seen.headers["anthropic-beta"] == COUNT_BETAS
        assert seen.json() == COUNT_BODY  # the deployment's model name is the LiteLLM one
        assert not (s.observer.held or s.observer.settled or s.observer.attempts)
        assert await s.totals() == (0, 0)


@pytest.mark.parametrize(
    ("script", "status"),
    [
        (Script(status=500), 502),
        (Script(status=429, retry_after="3"), 429),
        (Script(status=400), 400),
        (Script(body=b'{"input_tokens": "many"}'), 502),
        (Script(body=b'{"tokens": 1}'), 502),
        (Script(refuse_connection=True), 502),
    ],
)
@async_test
async def test_m53_a_failed_count_is_an_error_never_a_made_up_number(
    tmp_path: Path, script: Script, status: int
) -> None:
    async with cli_stack(tmp_path) as s:
        s.fake.enqueue(script)
        answer = await count(s)
        assert answer.status_code == status, answer.text
        assert answer.json()["type"] == "error"
        assert "input_tokens" not in answer.text
        assert await s.totals() == (0, 0)


@pytest.mark.parametrize(
    ("target", "ref"),
    [
        (KillTarget.MODEL, SONNET),
        (KillTarget.MODEL, "claude-sonnet-5-5"),  # another route key to the same model (M-49)
        (KillTarget.PROVIDER, "anthropic"),
        (KillTarget.GLOBAL, ""),
    ],
)
@async_test
async def test_m53_a_kill_switch_stops_a_token_count_before_upstream(
    tmp_path: Path, target: KillTarget, ref: str
) -> None:
    async with cli_stack(tmp_path) as s:
        await s.ledger.engage_kill_switch(
            KillSwitch(target, ref), actor="t", reason="t", now=NOW_MS
        )
        answer = await count(s)
        assert answer.status_code == 503, answer.text
        assert answer.json()["error"]["code"] == "kill_switch"
        s.assert_no_contact()


@async_test
async def test_m53_a_token_count_needs_the_model_allowed_and_an_anthropic_route(
    tmp_path: Path,
) -> None:
    async with cli_stack(tmp_path, allowed_models=("alpha",)) as s:
        assert (await count(s)).status_code == 403
        assert (await count(s, COUNT_BODY | {"model": "alpha"})).status_code == 400
        s.assert_no_contact()
        bad = await count(s, COUNT_BODY | {"max_tokens": 10})
        assert bad.status_code == 403  # the model check comes first


@async_test
async def test_m53_a_token_count_counts_against_the_keys_request_rate(tmp_path: Path) -> None:
    async with cli_stack(tmp_path, rpm=1) as s:
        assert (await count(s)).status_code == 200
        limited = await count(s)
        assert limited.status_code == 429, limited.text
        assert limited.json()["error"]["code"] == "rate_limited"
        assert s.fake.calls == 1


@async_test
async def test_a_token_count_without_a_valid_key_is_unauthorized(tmp_path: Path) -> None:
    async with cli_stack(tmp_path) as s:
        answer = await s.client.post(COUNT, json=COUNT_BODY, headers={"x-api-key": "sg-nope"})
        assert answer.status_code == 401
        assert json.loads(answer.content)["type"] == "error"
        s.assert_no_contact()


class Unreadable(MoneyLedgerProxy):
    """A ledger whose stop check cannot be read."""

    async def stopped(self, query: StopQuery) -> Refused | None:
        raise LedgerUnavailable("down")


@async_test
async def test_m53_a_token_count_is_refused_when_its_stops_cannot_be_read(tmp_path: Path) -> None:
    async with cli_stack(tmp_path, wrap_ledger=Unreadable) as s:
        answer = await count(s)
        assert answer.status_code == 503, answer.text
        assert answer.json()["error"]["code"] == "ledger_unavailable"
        s.assert_no_contact()


@async_test
async def test_m53_a_count_for_a_server_not_marked_forward_count_tokens_is_refused_before_contact(
    tmp_path: Path,
) -> None:
    unmarked = ROUTES.replace(f",\n         {FORWARD}", "")
    assert FORWARD not in unmarked
    async with cli_stack(tmp_path, unmarked) as s:
        answer = await count(s)
        assert answer.status_code == 400, answer.text
        error = answer.json()["error"]
        assert error["code"] == "invalid_request"
        assert "forward_count_tokens" in error["message"]
        s.assert_no_contact()
        assert not s.observer.counted
        assert await s.totals() == (0, 0)


@async_test
async def test_m53_a_count_skips_a_deployment_not_marked_for_one_that_is(tmp_path: Path) -> None:
    first = '      - {provider: anthropic, base_url: "https://other.upstream.test"}\n'
    ours = ROUTES.removeprefix(MODELS)
    routes = MODELS + ours.replace("    deployments:\n", "    deployments:\n" + first)
    async with cli_stack(tmp_path, routes) as s:
        s.fake.enqueue(Script(usage=FakeUsage(input_tokens=7)))
        assert (await count(s)).status_code == 200
        (seen,) = s.fake.requests
        assert seen.headers["host"] == "litellm.upstream.test"
        assert s.observer.counted[-1].deployment == f"{SONNET}/1"


@async_test
async def test_m53_a_count_for_anthropics_own_api_is_forwarded_without_the_key(
    tmp_path: Path,
) -> None:
    own = f"""\
  {SONNET}:
    catalog_id: {SONNET}
    deployments: [{{provider: anthropic, base_url: "https://api.anthropic.com"}}]
"""
    async with cli_stack(tmp_path, MODELS + own) as s:
        s.fake.enqueue(Script(usage=FakeUsage(input_tokens=11)))
        answer = await count(s)
        assert answer.status_code == 200, answer.text
        assert answer.json() == {"input_tokens": 11}
        (seen,) = s.fake.requests
        assert (seen.headers["host"], seen.path) == (
            "api.anthropic.com",
            "/v1/messages/count_tokens",
        )


@pytest.mark.parametrize(("script", "status", "upstream"), [
    (Script(usage=FakeUsage(input_tokens=5)), 200, 200),
    (Script(status=400), 400, 400),
    (Script(refuse_connection=True), 502, None),
])  # fmt: skip
@async_test
async def test_m53_each_count_sent_upstream_is_reported_and_logged_without_its_body(
    tmp_path: Path, script: Script, status: int, upstream: int | None
) -> None:
    async with cli_stack(tmp_path) as s:
        s.fake.enqueue(script)
        answer = await count(s)
        assert answer.status_code == status
        (event,) = s.observer.counted
        rid = answer.headers["x-spendgate-request-id"]
        assert (event.request_id, event.route, event.deployment) == (rid, SONNET, f"{SONNET}/0")
        assert (event.provider, event.status, event.http_status) == ("anthropic", status, upstream)
        assert event.key_id
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(JsonFormatter())
        logger = logging.getLogger("test.m53.count")
        logger.handlers, logger.propagate = [handler], False
        logger.setLevel(logging.INFO)
        GatewayObserver(Metrics(), logger).on_counted(event)
        line = json.loads(buf.getvalue())
        assert line == {
            "event": "count", "request_id": rid, "key_prefix": event.key_id[:8], "route": SONNET,
            "deployment": f"{SONNET}/0", "provider": "anthropic", "status": status,
            "http_status": upstream, "level": "INFO", "ts": line["ts"],
        }  # fmt: skip
        assert "foo" not in buf.getvalue()  # the counted message's text is never logged
