"""A call the provider rejected costs what its provider may bill for it (M-28, ADR-0044).

A rejection used to settle at 0 (S-03 was "provider 4xx: rejected, free"), so a key whose prompts a
provider refuses after reading them could spend without limit: the hold bounded each call and was
released each time. Microsoft says a 400 from a content filter is charged "if the service performs
processing"; no page found says outright that a refused prompt is, and none that it is not.
"""

import json
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from pathlib import Path

import pytest

from spendgate.core.catalog import PriceEntry
from spendgate.core.cost import Estimate, Usage, actual_cost, worst_case
from spendgate.core.health import HealthConfig
from spendgate.core.outcomes import Outcome
from tests.fakes import Script
from tests.integration.harness import CHAT, MESSAGES_PATH, NOW_MS, Stack, async_test, open_stack
from tests.integration.stream_rig import sse
from tests.integration.test_gateway_streaming import gated, open_call

MODELS = """\
models:
  az:
    catalog_id: azure_openai/global.gpt-6.2-astra
    deployments:
      - {provider: azure_openai, base_url: "https://a.openai.azure.com",
         credential: "env:OPENAI_KEY", model: prod}
      - {provider: azure_openai, base_url: "https://b.openai.azure.com",
         credential: "env:OPENAI_KEY", model: prod}
  alpha:
    catalog_id: openai/gpt-6-luna
    deployments:
      - {provider: openai, base_url: "https://eu.api.openai.com"}
      - {provider: openai, base_url: "https://us.api.openai.com"}
  alpha-elsewhere:
    catalog_id: openai/gpt-6-luna
    deployments: [{provider: openai, base_url: "https://litellm.upstream.test"}]
  az-elsewhere:
    catalog_id: azure_openai/global.gpt-6.2-astra
    deployments:
      - {provider: azure_openai, base_url: "https://litellm.upstream.test",
         credential: "env:OPENAI_KEY", model: prod}
  haiku:
    catalog_id: anthropic/claude-haiku-5-5
    deployments: [{provider: anthropic, base_url: "https://api.anthropic.com"}]
  haiku-elsewhere:
    catalog_id: anthropic/claude-haiku-5-5
    deployments: [{provider: anthropic, base_url: "https://litellm.upstream.test"}]
  gemini:
    catalog_id: google/gemini-4-carbon
    deployments:
      - {provider: google, base_url: "https://generativelanguage.googleapis.com"}
  bedrock-haiku:
    catalog_id: bedrock/anthropic.claude-haiku-5-5
    deployments:
      - {provider: bedrock, base_url: "https://bedrock-runtime.eu-west-1.amazonaws.com",
         auth: sigv4, region: eu-west-1}
  voice:
    catalog_id: elevenlabs/tts-test
    deployments:
      - {provider: elevenlabs, base_url: "https://api.elevenlabs.io",
         credential: "env:OPENAI_KEY", model: eleven}
"""
VOICE_ID = "21m00Tcm4TlvDq8ikWAM"
VOICE = """\
  - id: elevenlabs/tts-test
    mode: speech
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    meters: {per_1k_characters: "0.10"}
"""
FILTERED = {
    "error": {
        "message": "The response was filtered due to the prompt triggering the policy.",
        "type": None,
        "param": "prompt",
        "code": "content_filter",
        "status": 400,
    }
}
MSG = [{"role": "user", "content": "hi"}]


def stack(
    tmp_path: Path, override: str = "", budget: str = "10"
) -> AbstractAsyncContextManager[Stack]:
    return open_stack(tmp_path, models=MODELS, catalog_override=VOICE + override, budget=budget)


def reply(status: int, body: object, *, headers: Mapping[str, str] | None = None) -> Script:
    extra = tuple((headers or {}).items())
    return Script(status=status, body=json.dumps(body).encode(), headers=extra)


def openai_error(status: int, code: str | None) -> Script:
    return reply(
        status,
        {"error": {"message": "x", "type": "invalid_request_error", "param": None, "code": code}},
    )


def bedrock_400(message: str) -> Script:
    return reply(400, {"message": message}, headers={"x-amzn-errortype": "ValidationException"})


def entry_of(s: Stack, alias: str) -> PriceEntry:
    """The entry that prices `alias` as the gateway does: by its deployments' Regions, so `alpha`
    on OpenAI's data residency hosts takes the regional entry with its uplift (ADR-0051)."""
    return s.settings.routes[alias].price(s.settings.catalog, NOW_MS)


def part_of(s: Stack, alias: str) -> int:
    """The input part of the last hold: what is left of it without 100 output tokens' worth."""
    entry = entry_of(s, alias)
    if entry.meters.output_per_mtok is None:
        return held(s)
    ceiling = worst_case(entry, Estimate(max_output_tokens=100))
    return held(s) - s.settings.catalog.in_ledger(ceiling).nano


def held(s: Stack, n: int = -1) -> int:
    return s.observer.held[n].hold.nano


def prompt_cost(s: Stack, model: str, tokens: int) -> int:
    provider, name = model.split("/", 1)
    entry = s.settings.catalog.lookup(provider, name, NOW_MS)
    return s.settings.catalog.in_ledger(actual_cost(entry, Usage(input_tokens=tokens))).nano


async def row_of(s: Stack) -> tuple[Outcome, int]:
    """(outcome, charge) of the one `calls` row of the last request: no failover happened."""
    (row,) = await s.ledger.get_calls(s.observer.settled[-1].request_id)
    return row.outcome, row.charged_nano


@async_test
async def test_m28_filtered_prompts_cannot_spend_past_the_budget(tmp_path: Path) -> None:
    """The proof: 20,000-token prompts that Azure refuses and may bill."""
    async with stack(tmp_path, budget="1.00") as s:
        body = {
            "model": "az",
            "messages": [{"role": "user", "content": "word " * 20_000}],
            "max_tokens": 16,
        }
        s.fake.default = reply(400, FILTERED)
        answers = [(await s.post(CHAT, body)).status_code for _ in range(20)]
        bill = s.fake.calls * prompt_cost(s, "azure_openai/global.gpt-6.2-astra", 20_000)
        spent, still_held = await s.totals()
        assert answers[0] == 400 and answers[-1] == 402  # rejected, then out of budget
        assert s.fake.calls < 3
        assert bill <= spent <= 10**9 and still_held == 0


@pytest.mark.parametrize("stream", [False, True])
@async_test
async def test_m28_a_filtered_azure_prompt_costs_the_input_part_of_the_hold(
    tmp_path: Path, stream: bool
) -> None:
    async with stack(tmp_path) as s:
        s.fake.enqueue(reply(400, FILTERED))
        r = await s.chat("az", max_tokens=50_000, stream=stream)
        assert r.status_code == 400 and s.fake.calls == 1  # not failed over to the other one
        outcome, charged = await row_of(s)
        assert outcome is Outcome.CLIENT_ERROR and await s.totals() == (charged, 0)
        bill = prompt_cost(
            s, "azure_openai/global.gpt-6.2-astra", 10
        )  # fewer tokens than the prompt
        assert bill <= charged < held(s) // 100  # the prompt, none of the 50,000 output tokens


TOO_MANY = "max_tokens: 200000 > 128000, which is the maximum allowed number of output tokens"
HOLD, INPUT, FREE = "hold", "input", "free"
CASES: dict[str, tuple[str, Script, str]] = {
    "azure_400_naming_nothing": ("az", openai_error(400, None), HOLD),
    "azure_bad_parameter": ("az", openai_error(400, "unsupported_parameter"), INPUT),
    "azure_wrong_path": ("az", openai_error(404, "404"), INPUT),
    "azure_too_long": ("az", openai_error(400, "context_length_exceeded"), FREE),
    "azure_missing_deployment": ("az", openai_error(404, "DeploymentNotFound"), FREE),
    "openai_400_naming_nothing": ("alpha", openai_error(400, None), HOLD),
    "openai_bad_parameter": ("alpha", openai_error(400, "unsupported_parameter"), INPUT),
    "openai_404": ("alpha", openai_error(404, None), INPUT),
    "openai_422": ("alpha", openai_error(422, None), INPUT),
    "openai_invalid_prompt": ("alpha", openai_error(400, "invalid_prompt"), HOLD),
    "openai_403": ("alpha", openai_error(403, "misalignment_policy_violation"), HOLD),
    "openai_401": ("alpha", openai_error(401, "invalid_api_key"), FREE),
    "openai_no_model": ("alpha", openai_error(404, "model_not_found"), FREE),
    "openai_proxy_401": ("alpha-elsewhere", openai_error(401, "invalid_api_key"), HOLD),
    "openai_proxy_no_model": ("alpha-elsewhere", openai_error(404, "model_not_found"), HOLD),
    "azure_proxy_filtered": ("az-elsewhere", reply(400, FILTERED), HOLD),
    "anthropic_400": ("haiku", reply(400, {"error": {"type": "invalid_request_error"}}), FREE),
    "anthropic_output_tokens": (
        "haiku",
        reply(400, {"error": {"type": "invalid_request_error", "message": TOO_MANY}}), FREE,
    ),
    "gemini_output_limit": (
        "gemini", reply(400, {"error": {"status": "INVALID_ARGUMENT", "message": TOO_MANY}}), FREE,
    ),
    "anthropic_proxy_400": (
        "haiku-elsewhere", reply(400, {"error": {"type": "invalid_request_error"}}), HOLD,
    ),
    "gemini_400": ("gemini", reply(400, {"error": {"status": "INVALID_ARGUMENT"}}), FREE),
    "bedrock_424": (
        "bedrock-haiku", reply(424, {}, headers={"x-amzn-errortype": "ModelErrorException"}), HOLD,
    ),
    "bedrock_400": (
        "bedrock-haiku", bedrock_400("Schema is too complex."), INPUT,
    ),
    "bedrock_blocked_output": (
        "bedrock-haiku", bedrock_400("Output blocked by content filtering policy"), HOLD,
    ),
    "bedrock_denied": (
        "bedrock-haiku", reply(403, {}, headers={"x-amzn-errortype": "AccessDeniedException"}),
        FREE,
    ),
    "elevenlabs_422": ("voice", reply(422, {"detail": {"code": "invalid_text"}}), HOLD),
    "elevenlabs_voice": ("voice", reply(404, {"detail": {"code": "voice_not_found"}}), HOLD),
    "elevenlabs_key": ("voice", reply(401, {"detail": {"code": "invalid_api_key"}}), FREE),
}  # fmt: skip


@pytest.mark.parametrize("case", CASES)
@async_test
async def test_m28_a_rejected_call_costs_the_hold_unless_the_provider_frees_it(
    tmp_path: Path, case: str
) -> None:
    model, script, expected = CASES[case]
    async with stack(tmp_path) as s:
        s.fake.enqueue(script)
        if model == "voice":
            speech: dict[str, object] = {
                "model": model,
                "input": "hello",
                "voice": "21m00Tcm4TlvDq8ikWAM",
            }
            await s.post("/v1/audio/speech", speech)
        elif model.startswith("haiku"):
            await s.post(MESSAGES_PATH, {"model": model, "messages": MSG, "max_tokens": 100})
        else:
            await s.chat(model)
        assert s.fake.calls == 1
        cost = {HOLD: held(s), INPUT: part_of(s, model), FREE: 0}[expected]
        assert cost > 0 or expected == FREE
        assert part_of(s, model) < held(s) or model == "voice"
        assert await row_of(s) == (Outcome.CLIENT_ERROR, cost)
        assert await s.totals() == (cost, 0)


@async_test
async def test_m28_usage_reported_on_a_429_ends_the_failover_and_is_charged(tmp_path: Path) -> None:
    async with stack(tmp_path) as s:
        usage = {"prompt_tokens": 10, "completion_tokens": 5}
        s.fake.enqueue(reply(429, {"error": {"code": "rate_limit_exceeded"}, "usage": usage}))
        r = await s.chat()
        assert r.status_code == 429 and s.fake.calls == 1
        assert await row_of(s) == (Outcome.CLIENT_ERROR, held(s))


@async_test
async def test_m28_usage_on_an_error_above_the_hold_is_booked_as_reported(tmp_path: Path) -> None:
    async with stack(tmp_path) as s:
        usage = {"prompt_tokens": 10**6, "completion_tokens": 10**6}
        tier = {"service_tier": "default"}  # usage costs the tier the answer names (M-46)
        s.fake.enqueue(reply(400, {"error": {"code": None}, "usage": usage, **tier}))
        await s.chat()
        spent, _ = await s.totals()
        reported = Usage(input_tokens=10**6, output_tokens=10**6)
        entry = entry_of(s, "alpha")
        assert spent == s.settings.catalog.in_ledger(actual_cost(entry, reported)).nano > held(s)


@async_test
async def test_m28_a_429_the_operator_calls_billed_is_charged_and_not_failed_over(
    tmp_path: Path,
) -> None:
    """`free_statuses: []` used to turn a 429 into a free client error instead of a charged one."""
    override = "providers:\n  openai: {free_statuses: []}\n"
    async with stack(tmp_path, override) as s:
        s.fake.enqueue(Script(status=429))
        await s.chat()
        assert s.fake.calls == 1
        assert await row_of(s) == (Outcome.CLIENT_ERROR, held(s))


@async_test
async def test_m28_a_failed_responses_answer_is_at_least_the_hold(tmp_path: Path) -> None:
    async with stack(tmp_path) as s:
        body = {"status": "failed", "error": {"code": "server_error"},
                "usage": {"input_tokens": 0, "output_tokens": 0}}  # fmt: skip
        s.fake.enqueue(Script(body=json.dumps(body).encode()))
        sent = {"model": "alpha", "input": "hi", "max_output_tokens": 100}
        r = await s.post("/v1/responses", sent)
        assert r.status_code == 200
        assert await row_of(s) == (Outcome.OK, held(s))


@pytest.mark.parametrize("tokens", [5, 10**6])
@async_test
async def test_m28_a_stream_with_an_error_event_costs_the_larger_of_usage_and_hold(
    tmp_path: Path, tokens: int
) -> None:
    async with gated(tmp_path) as (s, up):
        call = await open_call(s, {"model": "alpha", "max_tokens": 100, "stream": True,
                                   "messages": MSG})  # fmt: skip
        usage = {"prompt_tokens": 10, "completion_tokens": tokens}
        up.streams[0].put(sse({"choices": [], "usage": usage, "service_tier": "default"}))
        up.streams[0].put(sse({"error": {"code": "server_error", "message": "x"}}))
        up.streams[0].end()
        await call.read_all()
        await call.finish()
        entry = s.settings.catalog.lookup("openai", "gpt-6-luna", NOW_MS)
        cost = actual_cost(entry, Usage(input_tokens=10, output_tokens=tokens))
        reported = s.settings.catalog.in_ledger(cost).nano
        assert await s.totals() == (max(reported, held(s)), 0)


@async_test
async def test_m28_a_stream_that_ends_with_a_content_filter_is_charged_its_usage(
    tmp_path: Path,
) -> None:
    """Azure: "Charges will also occur when a status 200 is received with a finish_reason of
    content_filter." Its usage says how much; without usage it is the hold (M-13)."""
    filtered = sse({"choices": [{"index": 0, "delta": {}, "finish_reason": "content_filter"}]})
    usage = {"prompt_tokens": 10, "completion_tokens": 5}
    final = sse({"choices": [], "usage": usage, "service_tier": "default"})
    async with gated(tmp_path) as (s, up):
        for n, (tail, cost) in enumerate([(final, 3500), (b"", None)]):
            before, _ = await s.totals()
            call = await open_call(s, {"model": "alpha", "max_tokens": 100, "stream": True,
                                       "messages": MSG})  # fmt: skip
            up.streams[n].put(filtered + tail)
            up.streams[n].end()
            await call.read_all()
            await call.finish()
            assert await s.totals() == (before + (cost or held(s)), 0)


# --- a charged throttle is not retried --------------------------------------------------------

BUSY = {"error": {"code": "rate_limit_exceeded", "message": "x"}}
THROTTLES: dict[str, tuple[str, str, Script]] = {
    "opted_out": ("alpha", "providers:\n  openai: {free_statuses: []}\n", reply(429, BUSY)),
    "with_usage": ("alpha", "", reply(429, BUSY | {"usage": {"prompt_tokens": 1}})),
    "list_with_usage": ("alpha", "", reply(429, [BUSY | {"usage": {"prompt_tokens": 1}}])),
    "bedrock_on_a_400": (
        "bedrock-haiku", "",
        reply(400, {}, headers={"x-amzn-errortype": "ThrottlingException"}),
    ),
    "quota_opted_out": (
        "alpha", "providers:\n  openai: {free_statuses: []}\n",
        openai_error(429, "insufficient_quota"),
    ),
}  # fmt: skip


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", THROTTLES)
@async_test
async def test_m28_a_charged_throttle_is_not_retried_and_cools_its_target(
    tmp_path: Path, case: str, stream: bool
) -> None:
    """The SDKs retry a 429 twice by default; each retry was sent to the same target and charged."""
    model, override, script = THROTTLES[case]
    async with stack(tmp_path, override) as s:
        s.fake.enqueue(script)
        r = await s.chat(model, stream=stream)
        assert r.headers["x-should-retry"] == "false"
        assert r.status_code == (502 if case == "quota_opted_out" else 429)
        assert await s.totals() == (held(s), 0)
        first = s.fake.requests[0].headers["host"]
        again = await s.chat(model)  # the next call meets another target, or waits for this one
        assert again.status_code in (200, 429, 502, 503)
        assert [q.headers["host"] for q in s.fake.requests[1:]] in ([], ["us.api.openai.com"])
        assert first not in [q.headers["host"] for q in s.fake.requests[1:]]


@async_test
async def test_m28_a_charged_throttle_cools_for_the_retry_after_it_carried(tmp_path: Path) -> None:
    override = "providers:\n  openai: {free_statuses: []}\n"
    async with stack(tmp_path, override) as s:
        s.fake.enqueue(Script(status=429, retry_after="7"))
        assert (await s.chat()).headers["retry-after"] == "7"
        for ms, host in ((0, "us"), (6_999, "us"), (1, "eu")):
            s.clock.advance(ms=ms)
            await s.chat()
            assert s.fake.requests[-1].headers["host"] == f"{host}.api.openai.com"


@async_test
async def test_a_free_429_is_still_retryable_and_fails_over(tmp_path: Path) -> None:
    async with stack(tmp_path) as s:
        s.fake.enqueue(Script(status=429), Script(status=429))
        r = await s.chat()
        assert r.status_code == 429 and "x-should-retry" not in r.headers
        assert s.fake.calls == 2 and await s.totals() == (0, 0)


@pytest.mark.parametrize(("model", "free"), [("haiku", True), ("haiku-elsewhere", False)])
@async_test
async def test_m28_a_529_is_free_only_from_anthropic_itself(
    tmp_path: Path, model: str, free: bool
) -> None:
    async with stack(tmp_path) as s:
        s.fake.enqueue(reply(529, {"error": {"type": "overloaded_error"}}))
        sent: dict[str, object] = {"model": model, "messages": MSG, "max_tokens": 100}
        r = await s.post(MESSAGES_PATH, sent)
        assert await s.totals() == (0 if free else held(s), 0)
        assert r.headers.get("x-should-retry") == (None if free else "false")


@async_test
async def test_m28_a_rejected_calls_usage_is_kept_on_its_row(tmp_path: Path) -> None:
    """So an operator sees what was reported, and an absurd figure is flagged for review (C-22)."""
    async with stack(tmp_path) as s:
        for tokens, flagged in ((10, False), (10**7, True)):
            usage = {"prompt_tokens": tokens, "completion_tokens": 1}
            s.fake.enqueue(reply(400, {"error": {"code": None}, "usage": usage}))
            await s.chat()
            (row,) = await s.ledger.get_calls(s.observer.settled[-1].request_id)
            assert (row.review_required_at is not None) is flagged
            assert s.observer.settled[-1].review_required is flagged
            assert row.usage_cost_nano


ENDINGS = {
    "named": b'event: error\ndata: {"message": "boom", "code": 500}\n\n',
    "object": b'data: {"object": "error", "message": "boom"}\n\n',
    "text": b"event: error\ndata: boom\n\n",
    "list": b'data: [{"error": {"code": 500}}]\n\n',
}


@pytest.mark.parametrize("ending", ENDINGS)
@async_test
async def test_m28_every_shape_of_an_error_event_costs_at_least_the_hold(
    tmp_path: Path, ending: str
) -> None:
    async with gated(tmp_path) as (s, up):
        call = await open_call(s, {"model": "alpha", "max_tokens": 100, "stream": True,
                                   "messages": MSG})  # fmt: skip
        usage = {"prompt_tokens": 10, "completion_tokens": 5}
        up.streams[0].put(sse({"choices": [], "usage": usage}) + ENDINGS[ending])
        up.streams[0].end()
        await call.read_all()
        await call.finish()
        assert await s.totals() == (held(s), 0)


@async_test
async def test_m28_a_throttle_on_a_400_cools_every_key_only_briefly(tmp_path: Path) -> None:
    """A cooldown is shared, so one key's 400 must not choose a long one for the others."""
    async with stack(tmp_path) as s:
        s.fake.enqueue(
            reply(400, {"message": "x"},
                  headers={"x-amzn-errortype": "ThrottlingException", "retry-after": "300"})
        )  # fmt: skip
        assert (await s.chat("bedrock-haiku")).status_code == 429
        s.clock.advance(ms=HealthConfig().throttle_max_ms)
        assert (await s.chat("bedrock-haiku")).status_code == 200


@async_test
async def test_m28_a_charged_quota_answer_keeps_its_cause(tmp_path: Path) -> None:
    """Out of quota is ours to fix: the next call is told 502, never to wait for a throttle."""
    override = "providers:\n  openai: {free_statuses: []}\n"
    async with stack(tmp_path, override) as s:
        s.fake.default = openai_error(429, "insufficient_quota")
        answers = [(await s.chat()).status_code for _ in range(3)]
        assert answers == [502, 502, 502] and s.fake.calls == 2  # both targets cooled


@async_test
async def test_m28_a_charged_529_is_left_to_the_breaker(tmp_path: Path) -> None:
    async with stack(tmp_path) as s:
        sent: dict[str, object] = {"model": "haiku-elsewhere", "messages": MSG, "max_tokens": 100}
        for _ in range(2):
            s.fake.enqueue(reply(529, {"error": {"type": "overloaded_error"}}))
            assert (await s.post(MESSAGES_PATH, sent)).status_code == 429
        assert s.fake.calls == 2  # a 5xx counts towards the breaker; it does not cool the target
