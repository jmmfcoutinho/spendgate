"""Service tiers: what a tier costs, where an OpenAI-shaped answer names it, and what is sent
(M-46, ADR-0053, T-PRV-02). The whole-proxy cases are in `tests/integration/test_service_tiers.py`.
"""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from importlib import resources

import pytest
from pydantic import ValidationError

from spendgate.config.yamlio import load_yaml_bytes
from spendgate.core.catalog import PriceEntry, parse
from spendgate.core.cost import Usage, actual_cost, tier_factor, unnamed_tier
from spendgate.core.money import Money
from spendgate.core.outcomes import Least
from spendgate.core.service_tiers import UNKNOWN, UNNAMED
from spendgate.pipeline.settle import Book, Pricing, Reading, at_tier, read_usage
from spendgate.providers import openai_shapes as shapes
from spendgate.providers.azure_openai import AzureOpenAIProvider
from spendgate.providers.billing import named_tier
from spendgate.providers.final_usage import most
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import (
    CleanRequest,
    Deployment,
    Json,
    Provider,
    SseEvent,
    UpstreamResponse,
)
from spendgate.providers.sse import serialise

LISTED = {"fast": "2", "priority": "2", "ultrafast": "6", "flex": "0.5"}


def entry(tiers: Mapping[str, str] | None = None, **more: object) -> PriceEntry:
    data: dict[str, object] = {
        "id": "openai/tiered-test",
        "mode": "responses",
        "currency": "USD",
        "effective_from": "2026-11-01",
        "source_url": "https://example.test/pricing",
        "verified": True,
        "meters": {"input_per_mtok": "1", "output_per_mtok": "4"},
        "limits": {"max_output_tokens": 1000},
        **more,
    }
    if tiers is not None:
        data["service_tiers"] = dict(tiers)
    return PriceEntry.model_validate(data)


# --- what a tier costs ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tier", "factor"),
    [(None, "1"), ("default", "1"), ("fast", "2"), ("priority", "2"), ("flex", "0.5"),
     ("ultrafast", "6")],
)  # fmt: skip
def test_m46_a_listed_tier_costs_its_multiplier(tier: str | None, factor: str) -> None:
    assert tier_factor(entry(LISTED), tier) == (Decimal(factor), True)


@pytest.mark.parametrize(
    ("tiers", "openai_host", "named"),
    [
        (None, True, "default"),  # an entry that says nothing of tiers: its own price
        (None, False, "default"),
        (LISTED, True, UNKNOWN),  # OpenAI's own host: every answer names it, so the dearest
        ({}, True, UNKNOWN),  # (of none but Standard: the meters)
        (LISTED, False, "default"),  # Azure and every other host: the standard tier
    ],
)
def test_m46_an_answer_that_names_no_tier_is_priced_by_one_rule(
    tiers: Mapping[str, str] | None, openai_host: bool, named: str
) -> None:
    """ADR-0053: the missing-tier rule lives in `unnamed_tier` only."""
    assert unnamed_tier(entry(tiers), openai_host) == named


@pytest.mark.parametrize(
    ("tiers", "openai_host", "nano"),
    [(None, True, 5_000_000), (LISTED, True, 30_000_000), (LISTED, False, 5_000_000),
     ({}, True, 5_000_000)],
)  # fmt: skip
def test_m46_settlement_prices_an_unnamed_tier_by_that_rule(
    tiers: Mapping[str, str] | None, openai_host: bool, nano: int
) -> None:
    priced = entry(tiers)
    catalog = parse(
        [{"catalog_version": 1, "models": [priced.model_dump(mode="json", exclude_none=True)]}],
        "0" * 64,
        ledger_currency="USD",
    )
    usage = Usage(1000, 1000, service_tier=UNNAMED)
    reading = read_usage(catalog, priced, usage, openai_host=openai_host)
    assert reading.cost is not None and reading.cost.nano == nano and not reading.unsure


@pytest.mark.parametrize("tier", [UNNAMED, UNKNOWN, "auto", "scale", "turbo"])
def test_m46_an_unlisted_or_unread_tier_costs_the_dearest_listed_one(tier: str) -> None:
    assert tier_factor(entry(LISTED), tier) == (Decimal(6), True)
    # A cheaper tier listed alone never takes the price below the meters.
    assert tier_factor(entry({"flex": "0.5"}), tier) == (Decimal(1), True)
    # {}: the model has only the standard tier.
    assert tier_factor(entry({}), tier) == (Decimal(1), True)


@pytest.mark.parametrize("tier", [UNNAMED, UNKNOWN, "fast", "auto"])
def test_m46_an_entry_without_tiers_cannot_price_one(tier: str) -> None:
    assert tier_factor(entry(), tier) == (Decimal(1), False)
    assert tier_factor(entry(), "default") == (Decimal(1), True)
    assert tier_factor(entry(), None) == (Decimal(1), True)


def test_m46_the_tier_multiplies_every_meter_with_the_entry_multiplier_and_long_context() -> None:
    long = {"threshold_input_tokens": 100, "input_multiplier": "2", "output_multiplier": "1.5"}
    priced = entry(LISTED, price_multiplier="1.1", long_context=long)
    usage = Usage(input_tokens=1_000, output_tokens=500)
    # (1,000 x 2 x 1 + 500 x 1.5 x 4) per million, times 1.1: 0.0055 USD
    assert actual_cost(priced, usage).nano == 5_500_000
    for tier, nano in (("fast", 11_000_000), ("ultrafast", 33_000_000), ("flex", 2_750_000),
                       ("x", 33_000_000)):  # fmt: skip
        tiered = Usage(input_tokens=1_000, output_tokens=500, service_tier=tier)
        assert actual_cost(priced, tiered).nano == nano


@pytest.mark.parametrize(
    "name", ["default", "Fast", "", "9fast", "fast-mode", "a" * 33, 7, None, True]
)
def test_m46_a_tier_name_the_catalog_cannot_mean_is_refused(name: object) -> None:
    with pytest.raises(ValidationError, match="service tier"):
        entry({name: "2"})  # type: ignore[dict-item]


@pytest.mark.parametrize("times", ["0", "-1", "two", "1e3"])
def test_m46_a_tier_multiplier_must_be_a_positive_decimal_string(times: str) -> None:
    with pytest.raises(ValidationError):
        entry({"fast": times})


def test_m46_an_entrys_tiers_are_read_only_and_the_entry_stays_hashable() -> None:
    priced = entry(LISTED)
    assert hash(priced) == hash(entry(dict(reversed(LISTED.items()))))
    assert priced.service_tiers is not None
    with pytest.raises(TypeError, match="read-only"):
        priced.service_tiers["fast"] = Decimal(1)
    with pytest.raises(TypeError, match="read-only"):
        priced.service_tiers.update(fast=Decimal(1))


def test_m46_usage_names_its_tier_as_a_string_or_not_at_all() -> None:
    with pytest.raises(TypeError, match="service_tier"):
        Usage(input_tokens=1, service_tier=2)  # type: ignore[arg-type]


def bundled_entry(model: str, day: str, region: str | None) -> PriceEntry:
    blob = (resources.files("spendgate.catalog") / "prices.yaml").read_bytes()
    doc = load_yaml_bytes(blob)
    assert isinstance(doc, dict)
    catalog = parse([doc], "0" * 64, ledger_currency="USD")
    at = int(datetime.fromisoformat(f"{day}T12:00:00").replace(tzinfo=UTC).timestamp() * 1000)
    return catalog.lookup("openai", model, at, region)


@pytest.mark.parametrize("region", [None, "eu", "gov"])
@pytest.mark.parametrize("model", ["gpt-6.2-astra", "gpt-6.2-sol"])
@pytest.mark.parametrize(("day", "factor"), [("2027-02-28", "3"), ("2027-03-01", "6")])
def test_m46_ultrafast_on_gpt_6_2_is_3_times_through_february_2027_then_6(
    model: str, region: str | None, day: str, factor: str
) -> None:
    """The pricing page (read 2026-12-02): 3x through 2027-02-28, 6x from 2027-03-01."""
    found = bundled_entry(model, day, region)
    assert tier_factor(found, "ultrafast") == (Decimal(factor), True)
    assert tier_factor(found, "fast") == (Decimal(2), True)


# --- where the answer names it -------------------------------------------------------------------

OPENAI_FAMILY: list[Provider] = [OpenAIProvider(), AzureOpenAIProvider()]
CHAT_USAGE = {"prompt_tokens": 12, "completion_tokens": 9}
RESP_USAGE = {"input_tokens": 12, "output_tokens": 9}


def read(provider: Provider, endpoint: str, body: Mapping[str, object]) -> Usage | None:
    answer = UpstreamResponse(200, {}, json.dumps(body).encode())
    return provider.usage(CleanRequest(endpoint, "m", {"input": "hi"}), answer)


def streamed(
    provider: Provider, endpoint: str, payloads: list[Mapping[str, object]]
) -> Usage | None:
    relay = provider.relay(CleanRequest(endpoint, "m", {}, stream=True))
    for payload in payloads:
        name = payload.get("type")
        event = SseEvent(name if isinstance(name, str) else None, json.dumps(payload))
        relay.feed(serialise(event))
    relay.feed(serialise(SseEvent(None, "[DONE]")))
    relay.close()
    return relay.usage()


def named_so_far(provider: Provider, payloads: list[Mapping[str, object]]) -> str | None:
    """`StreamRelay.tier()` of a chat stream cut after `payloads`."""
    relay = provider.relay(CleanRequest(shapes.CHAT, "m", {}, stream=True))
    for payload in payloads:
        relay.feed(serialise(SseEvent(None, json.dumps(payload))))
    return relay.tier()


@pytest.mark.parametrize("provider", OPENAI_FAMILY)
def test_m46_a_relay_says_what_a_cut_stream_named(provider: Provider) -> None:
    """The `StreamRelay.tier` contract: the tier named, `UNKNOWN` for two or a non-string, None
    for none."""
    assert named_so_far(provider, [chunk("priority"), chunk("priority")]) == "priority"
    assert named_so_far(provider, [chunk("default"), chunk("fast")]) == UNKNOWN
    assert named_so_far(provider, [chunk(None) | {"service_tier": 7}]) == UNKNOWN
    assert named_so_far(provider, [chunk(None)]) is None


@pytest.mark.parametrize(
    ("body", "named"),
    [(b'{"service_tier": "priority"}', "priority"), (b'{"service_tier": 7}', UNKNOWN),
     (b'{"service_tier": null}', None), (b'{"service_tier": ""}', None), (b"{}", None),
     (b"not json", None), (b'["service_tier"]', None)],
)  # fmt: skip
def test_m46_an_answer_without_usage_says_what_tier_it_names(
    body: bytes, named: str | None
) -> None:
    assert named_tier(UpstreamResponse(200, {}, body)) == named


def tier_of(usage: Usage | None) -> str | None:
    assert usage is not None
    return usage.service_tier


@pytest.mark.parametrize("provider", OPENAI_FAMILY)
def test_m46_a_plain_answer_names_its_tier(provider: Provider) -> None:
    for endpoint, usage in ((shapes.CHAT, CHAT_USAGE), (shapes.RESPONSES, RESP_USAGE)):
        assert tier_of(read(provider, endpoint, {"usage": usage, "service_tier": "fast"})) == "fast"
        # No field, null or "" names none (`unnamed_tier` prices it); a non-string is unknown.
        assert tier_of(read(provider, endpoint, {"usage": usage})) == UNNAMED
        for none in (None, ""):
            named = {"usage": usage, "service_tier": none}
            assert tier_of(read(provider, endpoint, named)) == UNNAMED
        assert tier_of(read(provider, endpoint, {"usage": usage, "service_tier": 2})) == UNKNOWN
    # Embeddings have no tier: their usage names none, and costs the meters.
    embedded = {"usage": {"prompt_tokens": 3, "total_tokens": 3}, "service_tier": "fast"}
    assert tier_of(read(provider, shapes.EMBEDDINGS, embedded)) is None


def chunk(tier: str | None, **more: object) -> dict[str, object]:
    body: dict[str, object] = {"id": "c", "choices": [{"index": 0, "delta": {"content": "x"}}]}
    return body | more | ({} if tier is None else {"service_tier": tier})


def usage_chunk(tier: str | None) -> dict[str, object]:
    body: dict[str, object] = {"id": "c", "choices": [], "usage": CHAT_USAGE}
    return body | ({} if tier is None else {"service_tier": tier})


@pytest.mark.parametrize("provider", OPENAI_FAMILY)
def test_m46_a_chat_stream_is_booked_at_the_tier_its_chunks_name(provider: Provider) -> None:
    assert tier_of(streamed(provider, shapes.CHAT, [chunk("flex"), usage_chunk("flex")])) == "flex"
    # Two chunks that disagree leave the tier unknown, whichever one the usage chunk names.
    for first, last in (("default", "fast"), ("fast", "default")):
        events: list[Mapping[str, object]] = [chunk(first), usage_chunk(last)]
        assert tier_of(streamed(provider, shapes.CHAT, events)) == UNKNOWN
    # A usage chunk that names none takes the tier the other chunks named; none at all, none.
    assert tier_of(streamed(provider, shapes.CHAT, [chunk("fast"), usage_chunk(None)])) == "fast"
    assert tier_of(streamed(provider, shapes.CHAT, [chunk(None), usage_chunk(None)])) == UNNAMED


@pytest.mark.parametrize("provider", OPENAI_FAMILY)
def test_m46_a_chat_chunk_that_names_no_tier_does_not_make_it_unknown(provider: Provider) -> None:
    """Azure can open a stream with a chunk of content-filter results; what it says of the tier
    is nothing, not a second tier."""
    filters = {"id": "", "choices": [], "prompt_filter_results": [{"prompt_index": 0}]}
    events: list[Mapping[str, object]] = [filters, chunk("priority"), usage_chunk("priority")]
    assert tier_of(streamed(provider, shapes.CHAT, events)) == "priority"


def response_event(kind: str, tier: str | None, usage: bool = False) -> dict[str, object]:
    response: dict[str, object] = {"id": "r", "status": "in_progress"}
    if tier is not None:
        response["service_tier"] = tier
    if usage:
        response |= {"status": "completed", "usage": RESP_USAGE}
    return {"type": kind, "response": response}


@pytest.mark.parametrize("provider", OPENAI_FAMILY)
@pytest.mark.parametrize("terminal", ["response.completed", "response.incomplete"])
def test_m46_a_responses_stream_is_booked_at_the_tier_its_last_event_names(
    provider: Provider, terminal: str
) -> None:
    """`response.created` and `in_progress` repeat the request (`auto`); only the terminal event
    says what served the call."""
    echo = [
        response_event("response.created", "auto"),
        response_event("response.in_progress", "auto"),
    ]
    done = response_event(terminal, "default", usage=True)
    assert tier_of(streamed(provider, shapes.RESPONSES, [*echo, done])) == "default"
    fast = response_event(terminal, "fast", usage=True)
    assert tier_of(streamed(provider, shapes.RESPONSES, [*echo, fast])) == "fast"
    silent = response_event(terminal, None, usage=True)
    assert tier_of(streamed(provider, shapes.RESPONSES, [*echo, silent])) == UNNAMED


@pytest.mark.parametrize("provider", OPENAI_FAMILY)
@pytest.mark.parametrize(("asked", "named"), [("priority", "priority"), ("default", UNNAMED)])
def test_m46_a_responses_stream_whose_last_event_names_none_takes_its_echo(
    provider: Provider, asked: str, named: str
) -> None:
    """The same tier as when the stream is cut (`StreamRelay.tier`): an echo of a dearer tier
    counts when the terminal event names none; `default`, which the gateway sends on OpenAI's
    hosts, leaves it unnamed (`unnamed_tier`). A terminal event that names one wins."""
    created = response_event("response.created", asked)
    silent = response_event("response.completed", None, usage=True)
    assert tier_of(streamed(provider, shapes.RESPONSES, [created, silent])) == named
    done = response_event("response.completed", "default", usage=True)
    assert tier_of(streamed(provider, shapes.RESPONSES, [created, done])) == "default"


def test_m46_the_most_of_two_usages_keeps_a_tier_only_if_both_name_it() -> None:
    one, other = Usage(1, 2, service_tier="fast"), Usage(2, 1, service_tier="fast")
    assert most(one, other).service_tier == "fast"
    assert most(one, Usage(2, 1, service_tier="default")).service_tier == UNKNOWN
    assert most(one, Usage(2, 1)).service_tier == UNKNOWN
    assert most(Usage(1, 2), Usage(2, 1)).service_tier is None


def test_m46_a_reading_whose_tier_the_entry_cannot_price_costs_at_least_the_hold() -> None:
    def least(reading: Reading) -> Least | None:
        book = Book(Pricing(entry(LISTED), 1, Money(1000, "USD")), "label")
        book.note(reading, Least.NOTHING)
        return book.least

    assert least(Reading(Usage(1, 1), unsure=True)) is Least.HOLD
    assert least(Reading(Usage(1, 1))) is Least.NOTHING


@pytest.mark.parametrize(
    ("tier", "factor"),
    [(None, "1"), ("default", "1"), ("fast", "2"), ("ultrafast", "6"), ("flex", "1"),
     ("", "6"), ("turbo", "6")],
)  # fmt: skip
def test_m46_a_stream_without_usage_is_charged_its_hold_at_the_tier_it_named(
    tier: str | None, factor: str
) -> None:
    """M-13 charges the hold; at the tier the stream named, never below the hold."""
    book = Book(Pricing(entry(LISTED), 1, Money(1001, "USD")), "label")
    book.note(Reading(), Least.NOTHING, tier)
    assert book.unread == Decimal(factor)
    assert at_tier(Money(1001, "USD"), Decimal("2.5")) == Money(2503, "USD")  # rounded up


# --- what is sent --------------------------------------------------------------------------------

BODIES: dict[str, Mapping[str, Json]] = {
    shapes.CHAT: {"model": "m", "messages": [{"role": "user", "content": "hi"}]},
    shapes.RESPONSES: {"model": "m", "input": "hi"},
    shapes.EMBEDDINGS: {"model": "m", "input": "hi"},
}


def sent(base_url: str, endpoint: str) -> dict[str, object]:
    provider = OpenAIProvider()
    req = CleanRequest(endpoint, "m", BODIES[endpoint], output_ceiling=100)
    deployment = Deployment("openai", base_url, "m", credential="sk-test")
    body: dict[str, object] = json.loads(provider.translate(req, deployment).body)
    return body


@pytest.mark.parametrize("endpoint", [shapes.CHAT, shapes.RESPONSES])
@pytest.mark.parametrize(
    "base_url",
    ["https://api.openai.com/v1", "https://eu.api.openai.com/v1", "https://API.OpenAI.com./v1"],
)
def test_m46_openai_hosts_are_asked_for_the_standard_tier(base_url: str, endpoint: str) -> None:
    assert sent(base_url, endpoint)["service_tier"] == "default"


@pytest.mark.parametrize(
    ("base_url", "endpoint"),
    [
        ("https://api.openai.com/v1", shapes.EMBEDDINGS),
        ("https://litellm.upstream.test", shapes.CHAT),
        ("https://api.openai.com.upstream.test/v1", shapes.RESPONSES),
        ("https://notapi.openai.com/v1", shapes.CHAT),
    ],
)
def test_m46_other_hosts_and_endpoints_are_sent_no_tier(base_url: str, endpoint: str) -> None:
    assert "service_tier" not in sent(base_url, endpoint)
