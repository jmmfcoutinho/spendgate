"""An OpenAI or Azure OpenAI answer is booked at the service tier it reports (M-46, ADR-0053).

A project or deployment can make Fast (formerly Priority) processing its default: a request that
names no tier then runs, and is billed, at that tier, up to 2.5 times the standard price. The
answer says which tier served it: `service_tier` on a plain answer and on every chat chunk, and on
the terminal Responses event (the earlier events repeat what the request asked for). OpenAI
reports Fast as `fast` or `priority`, Azure as `priority`.
"""

import json
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from decimal import Decimal
from pathlib import Path

import pytest

from spendgate.core.cost import Usage, actual_cost
from spendgate.core.outcomes import Outcome
from tests.fakes import Script
from tests.integration.harness import CHAT, NOW_MS, Stack, async_test, open_stack
from tests.integration.stream_rig import AsgiCall, sse
from tests.integration.test_gateway_streaming import gated, settled_once

RESPONSES = "/v1/responses"
MODELS = """\
models:
  luna:
    catalog_id: openai/gpt-6-luna
    deployments: [{provider: openai, base_url: "https://api.openai.com/v1"}]
  luna-eu:
    catalog_id: openai/gpt-6-luna
    deployments: [{provider: openai, base_url: "https://eu.api.openai.com/v1"}]
  luna-elsewhere:
    catalog_id: openai/gpt-6-luna
    deployments: [{provider: openai, base_url: "https://litellm.upstream.test"}]
  plain-elsewhere:
    catalog_id: openai/plain-test
    deployments: [{provider: openai, base_url: "https://litellm.upstream.test"}]
  plain:
    catalog_id: openai/plain-test
    deployments: [{provider: openai, base_url: "https://api.openai.com/v1"}]
  az:
    catalog_id: azure_openai/global.gpt-5.5
    deployments:
      - {provider: azure_openai, base_url: "https://a.openai.azure.com",
         credential: "env:OPENAI_KEY", model: prod}
"""
# An entry that says nothing of service tiers, as an operator's own may.
PLAIN = """\
  - id: openai/plain-test
    mode: responses
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    meters: {input_per_mtok: "0.1", output_per_mtok: "0.5"}
    limits: {max_output_tokens: 1000}
"""
IN, OUT = 2_000, 1_000
MSG = [{"role": "user", "content": "hi"}]


def stack(tmp_path: Path) -> AbstractAsyncContextManager[Stack]:
    return open_stack(tmp_path, models=MODELS, catalog_override=PLAIN)


def standard(s: Stack, alias: str, inp: int = IN, out: int = OUT) -> int:
    """What the usage costs at the entry's own (standard) prices."""
    entry = s.settings.routes[alias].price(s.settings.catalog, NOW_MS)
    usage = Usage(input_tokens=inp, output_tokens=out)
    return s.settings.catalog.in_ledger(actual_cost(entry, usage)).nano


def tiered(tier: str | None) -> dict[str, object]:
    return {} if tier is None else {"service_tier": tier}


def chat_answer(tier: str | None, inp: int = IN, out: int = OUT) -> bytes:
    usage = {"prompt_tokens": inp, "completion_tokens": out, "total_tokens": inp + out}
    choice = {"index": 0, "message": {"role": "assistant", "content": "Hi"}}
    body = {"id": "c", "object": "chat.completion", "choices": [choice], "usage": usage}
    return json.dumps(body | tiered(tier)).encode()


def chat_stream(tier: str | None, inp: int = IN, out: int = OUT) -> bytes:
    usage = {"prompt_tokens": inp, "completion_tokens": out, "total_tokens": inp + out}
    delta = {"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}
    stop = {"index": 0, "delta": {}, "finish_reason": "stop"}
    chunks: list[Mapping[str, object]] = [
        {"id": "c", "object": "chat.completion.chunk", "choices": [delta]},
        {"id": "c", "object": "chat.completion.chunk", "choices": [stop]},
        {"id": "c", "object": "chat.completion.chunk", "choices": [], "usage": usage},
    ]
    events = b"".join(sse(dict(chunk) | tiered(tier)) for chunk in chunks)
    return events + b"data: [DONE]\n\n"


def responses_object(tier: str | None, inp: int = IN, out: int = OUT) -> dict[str, object]:
    usage = {"input_tokens": inp, "output_tokens": out, "total_tokens": inp + out}
    return {"id": "r", "object": "response", "status": "completed", "usage": usage} | tiered(tier)


def responses_answer(tier: str | None, inp: int = IN, out: int = OUT) -> bytes:
    return json.dumps(responses_object(tier, inp, out)).encode()


def responses_stream(tier: str | None, inp: int = IN, out: int = OUT) -> bytes:
    """The first events repeat the request (`auto`); only the terminal one says what served it."""
    asked = {"id": "r", "object": "response", "status": "in_progress", "service_tier": "auto"}
    return b"".join(
        (
            sse({"type": "response.created", "response": asked}, "response.created"),
            sse({"type": "response.in_progress", "response": asked}, "response.in_progress"),
            sse(
                {"type": "response.output_text.delta", "delta": "Hi"}, "response.output_text.delta"
            ),
            sse(
                {"type": "response.completed", "response": responses_object(tier, inp, out)},
                "response.completed",
            ),
        )
    )


SSE = (("content-type", "text/event-stream"),)
SHAPES = {
    "chat": (CHAT, False, chat_answer),
    "chat-stream": (CHAT, True, chat_stream),
    "responses": (RESPONSES, False, responses_answer),
    "responses-stream": (RESPONSES, True, responses_stream),
}


async def call(s: Stack, alias: str, shape: str, body: bytes) -> int:
    """One call answered with `body`; what the ledger charged for it."""
    path, stream, _ = SHAPES[shape]
    before = (await s.totals())[0]
    s.fake.enqueue(Script(status=200, body=body, headers=SSE if stream else ()))
    if path == CHAT:
        sent: dict[str, object] = {"model": alias, "messages": MSG, "max_tokens": 1000}
    else:
        sent = {"model": alias, "input": "hi", "max_output_tokens": 1000}
    answer = await s.post(path, sent | ({"stream": True} if stream else {}))
    assert answer.status_code == 200, answer.text
    (row,) = await s.ledger.get_calls(s.observer.settled[-1].request_id)
    assert row.charged_nano == (await s.totals())[0] - before
    return row.charged_nano


def held(s: Stack) -> int:
    return s.observer.held[-1].hold.nano


@pytest.mark.parametrize("shape", list(SHAPES))
@pytest.mark.parametrize(
    ("tier", "times"),
    [("default", "1"), ("fast", "2"), ("priority", "2"), ("flex", "0.5")],
)
@async_test
async def test_m46_an_openai_answer_is_booked_at_the_tier_it_reports(
    tmp_path: Path, shape: str, tier: str, times: str
) -> None:
    """`priority` is how OpenAI reports Fast for GPT-5.6 and earlier, `fast` after; Flex is half."""
    async with stack(tmp_path) as s:
        charged = await call(s, "luna", shape, SHAPES[shape][2](tier))
        assert charged == standard(s, "luna") * Decimal(times)


@pytest.mark.parametrize("shape", list(SHAPES))
@async_test
async def test_m46_an_azure_answer_is_booked_at_the_tier_it_reports(
    tmp_path: Path, shape: str
) -> None:
    """A deployment set to priority processing: gpt-5.5's priority meters are 2.5 times standard."""
    async with stack(tmp_path) as s:
        charged = await call(s, "az", shape, SHAPES[shape][2]("priority"))
        assert charged == standard(s, "az") * Decimal("2.5")
        assert charged > held(s)  # above the hold, booked as reported (M-03)
        assert await call(s, "az", shape, SHAPES[shape][2]("default")) == standard(s, "az")


@pytest.mark.parametrize("shape", list(SHAPES))
@pytest.mark.parametrize("tier", ["turbo", 7, "auto"])
@async_test
async def test_m46_a_tier_the_entry_does_not_price_costs_its_dearest_tier(
    tmp_path: Path, shape: str, tier: object
) -> None:
    """A tier the catalog does not list for the model, or one that is not a string, is priced at
    the dearest tier the entry lists (Fast, 2 times, for gpt-6-luna), on any host."""
    raw = SHAPES[shape][2]
    async with stack(tmp_path) as s:
        body = raw("TIER").replace(b'"TIER"', json.dumps(tier).encode())
        for alias in ("luna", "luna-elsewhere"):
            assert await call(s, alias, shape, body) == standard(s, alias) * 2


@pytest.mark.parametrize("shape", list(SHAPES))
@pytest.mark.parametrize("none", [None, "null", '""'])
@pytest.mark.parametrize(
    ("alias", "factor"),
    [
        ("luna", 2),  # OpenAI's own host: the request named `default`, so the dearest tier
        ("luna-eu", 2),
        ("luna-elsewhere", 1),  # a compatible server: the standard tier
        ("az", 1),  # Azure: the standard tier
        ("plain", 1),  # an entry without `service_tiers`: its own price, on any host
        ("plain-elsewhere", 1),
    ],
)
@async_test
async def test_m46_an_answer_that_names_no_tier_is_priced_by_its_host_and_entry(
    tmp_path: Path, shape: str, none: str | None, alias: str, factor: int
) -> None:
    """ADR-0053: no `service_tier` (or null, or "") costs the dearest tier on OpenAI's own hosts
    and the standard tier elsewhere; an entry that lists no tiers costs its own price."""
    raw = SHAPES[shape][2]
    body = raw(None) if none is None else raw("TIER").replace(b'"TIER"', none.encode())
    async with stack(tmp_path) as s:
        assert await call(s, alias, shape, body) == standard(s, alias) * factor


@pytest.mark.parametrize("shape", list(SHAPES))
@async_test
async def test_m46_an_entry_without_tiers_charges_an_unknown_tier_at_least_the_hold(
    tmp_path: Path, shape: str
) -> None:
    """An entry that lists no tier cannot say what another tier costs: such a call costs at least
    its hold, and its usage still counts above it (the larger of the two, as M-39)."""
    raw = SHAPES[shape][2]
    async with stack(tmp_path) as s:
        small = await call(s, "plain-elsewhere", shape, raw("fast", 10, 5))
        assert small == held(s) > standard(s, "plain-elsewhere", 10, 5)
        missing = await call(s, "plain-elsewhere", shape, raw(None, 10, 5))
        assert missing == standard(s, "plain-elsewhere", 10, 5)  # names none: its own price
        large = await call(s, "plain-elsewhere", shape, raw("fast", IN, 900))
        assert large == standard(s, "plain-elsewhere", IN, 900) > held(s)
        known = await call(s, "plain-elsewhere", shape, raw("default", 10, 5))
        assert known == standard(s, "plain-elsewhere", 10, 5) < held(s)


@async_test
async def test_m46_a_chat_stream_whose_chunks_disagree_costs_the_dearest_tier(
    tmp_path: Path,
) -> None:
    """Every chat chunk names the tier; one that differs from the usage chunk's leaves the tier
    unknown."""
    body = chat_stream("default").replace(b'"default"', b'"flex"', 1)
    async with stack(tmp_path) as s:
        assert await call(s, "luna", "chat-stream", body) == standard(s, "luna") * 2


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
@pytest.mark.parametrize("tier", ["priority", "fast", "flex", "default", "auto", "scale"])
@async_test
async def test_m46_a_request_that_names_a_tier_is_refused_before_any_hold(
    tmp_path: Path, path: str, tier: str
) -> None:
    """The hold is sized at the standard price, so a request may not ask for a dearer tier: the
    field is refused before routing, nothing is held and nothing is sent."""
    async with stack(tmp_path) as s:
        if path == CHAT:
            sent: dict[str, object] = {"model": "luna", "messages": MSG, "max_tokens": 1000}
        else:
            sent = {"model": "luna", "input": "hi", "max_output_tokens": 1000}
        answer = await s.post(path, sent | {"service_tier": tier})
        assert answer.status_code == 400
        assert answer.json()["error"]["param"] == "service_tier"
        assert s.observer.held == []
        s.assert_no_contact()


@pytest.mark.parametrize("shape", list(SHAPES))
@pytest.mark.parametrize(
    ("alias", "pinned"),
    [("luna", True), ("luna-eu", True), ("luna-elsewhere", False), ("az", False)],
)
@async_test
async def test_m46_openai_hosts_are_asked_for_the_standard_tier(
    tmp_path: Path, shape: str, alias: str, pinned: bool
) -> None:
    """On OpenAI's own hosts the request names `default`, which overrides a project default of
    Fast. Azure and other hosts get no field: the answer's tier prices the call there."""
    async with stack(tmp_path) as s:
        await call(s, alias, shape, SHAPES[shape][2]("default"))
        (sent,) = s.fake.requests
        body = sent.json()
        assert body.get("service_tier") == ("default" if pinned else None)
        assert ("service_tier" in body) is pinned


# --- a stream that ends without its usage ------------------------------------------------------


def opening(path: str, tier: str | None) -> bytes:
    """The first event of a stream: a chat chunk names the tier that serves it; a Responses
    stream's first event only echoes the request's (`auto` when it named none)."""
    if path == CHAT:
        delta = {"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}
        return sse(
            {"id": "c", "object": "chat.completion.chunk", "choices": [delta]} | tiered(tier)
        )
    echo = {"id": "r", "object": "response", "status": "in_progress"} | tiered(tier)
    return sse({"type": "response.created", "response": echo}, "response.created")


def at(hold: int, factor: str) -> int:
    return int((hold * Decimal(factor)).to_integral_value(rounding="ROUND_CEILING"))


@pytest.mark.parametrize("ending", ["cut", "client-gone"])
@pytest.mark.parametrize("path", [CHAT, RESPONSES])
@pytest.mark.parametrize(
    "case",
    [
        ("az", "priority", "2.5"),  # Azure bills a cut priority stream at 2.5 times
        ("luna-elsewhere", "fast", "2"),
        ("luna-elsewhere", "turbo", "2"),  # a tier the entry does not list: its dearest
        ("luna", "default", "1"),
        ("luna-elsewhere", "flex", "1"),  # never below the hold
        ("luna-elsewhere", None, "1"),  # named none: the hold, as before
    ],
)
@async_test
async def test_m46_a_stream_ended_before_its_usage_is_charged_the_hold_at_the_tier_it_named(
    tmp_path: Path, ending: str, path: str, case: tuple[str, str | None, str]
) -> None:
    """A stream cut, or left by its client, before its usage report is charged the hold (M-13);
    the provider bills what it generated at the tier the stream already named, so the hold is
    charged at that tier, never below the hold."""
    await ended_early(tmp_path, ending, path, *case)


@pytest.mark.parametrize("ending", ["cut", "client-gone"])
@async_test
async def test_m46_a_responses_stream_that_echoes_auto_named_no_tier(
    tmp_path: Path, ending: str
) -> None:
    """`auto` in a Responses stream's first event repeats a request that named no tier."""
    await ended_early(tmp_path, ending, RESPONSES, "luna-elsewhere", "auto", "1")


async def ended_early(  # noqa: PLR0913, PLR0917 - one ending of one stream
    tmp_path: Path, ending: str, path: str, alias: str, tier: str | None, factor: str
) -> None:
    if path == CHAT:
        body: dict[str, object] = {"model": alias, "messages": MSG, "max_tokens": 1000}
    else:
        body = {"model": alias, "input": "hi", "max_output_tokens": 1000}
    async with gated(tmp_path, models=MODELS, catalog_override=PLAIN) as (s, up):
        call = await AsgiCall(s.app, path, body | {"stream": True}, s.secret).start()
        up.streams[0].put(opening(path, tier))
        assert await call.chunk() is not None
        if ending == "cut":
            up.streams[0].cut()
            await call.read_all()
            await call.finish()
        else:
            await call.disconnect()
        hold = s.observer.held[0].hold.nano
        outcome = Outcome.STREAM_BROKEN if ending == "cut" else Outcome.CANCELLED
        await settled_once(s, outcome, at(hold, factor))


@async_test
async def test_m46_a_cut_chat_stream_whose_chunks_disagree_is_charged_its_dearest_tier(
    tmp_path: Path,
) -> None:
    body = {"model": "luna-elsewhere", "messages": MSG, "max_tokens": 1000, "stream": True}
    async with gated(tmp_path, models=MODELS, catalog_override=PLAIN) as (s, up):
        call = await AsgiCall(s.app, CHAT, body, s.secret).start()
        up.streams[0].put(opening(CHAT, "default") + opening(CHAT, "flex"))
        assert await call.chunk() is not None
        up.streams[0].cut()
        await call.read_all()
        await call.finish()
        await settled_once(s, Outcome.STREAM_BROKEN, at(s.observer.held[0].hold.nano, "2"))


@pytest.mark.parametrize(
    ("alias", "asked", "factor"), [("az", "priority", "2.5"), ("luna", "default", "2")]
)
@async_test
async def test_m46_a_responses_stream_whose_last_event_names_none_is_booked_at_its_echo(
    tmp_path: Path, alias: str, asked: str, factor: str
) -> None:
    """Booked as it would be charged if cut: the tier its first events echo when the terminal
    event names none. `default` (sent on OpenAI's hosts) names none: the dearest tier there."""
    body = responses_stream(None).replace(
        b'"service_tier": "auto"', f'"service_tier": "{asked}"'.encode()
    )
    async with stack(tmp_path) as s:
        charged = await call(s, alias, "responses-stream", body)
        assert charged == at(standard(s, alias), factor)


def no_usage(path: str, tier: str | None) -> bytes:
    """A complete answer without usage that may name its tier."""
    if path == CHAT:
        choice = {"index": 0, "message": {"role": "assistant", "content": "Hi"}}
        body: dict[str, object] = {"id": "c", "object": "chat.completion", "choices": [choice]}
    else:
        body = {"id": "r", "object": "response", "status": "completed"}
    return json.dumps(body | tiered(tier)).encode()


@pytest.mark.parametrize("shape", ["chat", "responses"])
@pytest.mark.parametrize(
    "case",
    [
        ("az", "priority", "2.5"),
        ("luna-elsewhere", "fast", "2"),
        ("luna-elsewhere", "turbo", "2"),  # a tier the entry does not list: its dearest
        ("luna", "default", "1"),
        ("luna-elsewhere", "flex", "1"),  # never below the hold
        ("luna-elsewhere", None, "1"),
        ("plain-elsewhere", "fast", "1"),  # an entry without tiers prices none
    ],
)
@async_test
async def test_m46_an_answer_without_usage_is_charged_the_hold_at_the_tier_it_names(
    tmp_path: Path, shape: str, case: tuple[str, str | None, str]
) -> None:
    """As a stream that ends before its usage: the hold (M-13) times the tier the answer names,
    never below the hold."""
    alias, tier, factor = case
    async with stack(tmp_path) as s:
        charged = await call(s, alias, shape, no_usage(SHAPES[shape][0], tier))
        assert charged == at(held(s), factor)


@async_test
async def test_m46_an_error_answer_without_usage_is_charged_the_hold_at_the_tier_it_names(
    tmp_path: Path,
) -> None:
    """A 5xx after the call was sent is charged the hold (S-06); at the tier it names."""
    error = {"error": {"message": "boom", "type": "server_error"}, "service_tier": "priority"}
    async with stack(tmp_path) as s:
        before = (await s.totals())[0]
        s.fake.enqueue(Script(status=500, body=json.dumps(error).encode()))
        sent = {"model": "az", "messages": MSG, "max_tokens": 1000}
        answer = await s.post(CHAT, sent)
        assert answer.status_code >= 500
        assert (await s.totals())[0] - before == at(held(s), "2.5")
