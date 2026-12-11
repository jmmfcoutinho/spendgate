"""Cache writes priced by lifetime (M-54, ADR-0064): the catalog meters, the cost and the hold.

Anthropic bills a 5-minute write at 1.25 times the input price and a 1-hour write at twice it (its
pricing page, as the bundled entries' notes record it). An entry may price each lifetime; writes an
answer does not split are priced at `cache_write_per_mtok`, which must be at least either.
"""

from dataclasses import replace
from decimal import Decimal
from importlib import resources

import pytest
import yaml

from spendgate.core.catalog import Catalog, CatalogError, PriceEntry, parse
from spendgate.core.cost import Estimate, Usage, actual_cost, worst_case
from spendgate.pipeline.steps import _one_hour_writes
from spendgate.providers.final_usage import FinalUsage, most

NOW = 1_794_000_000_000  # 2026-11-07
MTOK = 1_000_000
# Test prices in the shape of an Anthropic model: input 2, 5-minute write 2.5, 1-hour write 4.
SPLIT = {
    "input_per_mtok": "2",
    "cached_input_per_mtok": "0.2",
    "cache_write_per_mtok": "4",
    "cache_write_5m_per_mtok": "2.5",
    "cache_write_1h_per_mtok": "4",
    "output_per_mtok": "10",
}
# The same entry as a catalog before M-54 writes it: one write price, the 1-hour one.
OLD = {
    k: v
    for k, v in SPLIT.items()
    if k not in {"cache_write_5m_per_mtok", "cache_write_1h_per_mtok"}
}


def entry(meters: dict[str, str], **over: object) -> dict[str, object]:
    return {
        "id": "anthropic/test-model",
        "mode": "messages",
        "currency": "USD",
        "effective_from": "2026-01-01",
        "source_url": "https://example.test/pricing",
        "verified": False,
        "meters": meters,
        "limits": {"max_output_tokens": 1000},
    } | over


def catalog(*entries: dict[str, object]) -> Catalog:
    return parse([{"catalog_version": 1, "models": list(entries)}], "0" * 64, ledger_currency="USD")


def priced(meters: dict[str, str], **over: object) -> PriceEntry:
    return catalog(entry(meters, **over)).lookup("anthropic", "test-model", NOW)


def nano(usd: str) -> int:
    return int(Decimal(usd) * 10**9)


# Every call below writes 1M tokens and reads nothing else: its cost is the write's price.
def writes(five: int = 0, hour: int = 0, total: int = MTOK) -> Usage:
    return Usage(
        input_tokens=total,
        cache_write_tokens=total,
        cache_write_5m_tokens=five,
        cache_write_1h_tokens=hour,
    )


def test_m54_a_5_minute_write_is_charged_at_the_5_minute_price() -> None:
    assert actual_cost(priced(SPLIT), writes(five=MTOK)).nano == nano("2.5")  # 1.25x input


def test_m54_a_1_hour_write_is_charged_at_the_1_hour_price() -> None:
    assert actual_cost(priced(SPLIT), writes(hour=MTOK)).nano == nano("4")  # 2x input


def test_m54_mixed_writes_are_charged_per_part_and_the_rest_at_the_fallback() -> None:
    usage = writes(five=MTOK // 2, hour=MTOK // 4)  # a quarter the answer does not split
    want = Decimal("2.5") / 2 + Decimal(4) / 4 + Decimal(4) / 4
    assert actual_cost(priced(SPLIT), usage).nano == nano(str(want))


def test_m54_writes_the_answer_does_not_split_are_charged_at_cache_write_per_mtok() -> None:
    assert actual_cost(priced(SPLIT), writes()).nano == nano("4")


@pytest.mark.parametrize("split", [(MTOK, 0), (0, MTOK), (MTOK // 2, MTOK // 2), (0, 0)])
def test_m54_an_entry_with_only_cache_write_per_mtok_charges_every_write_as_before(
    split: tuple[int, int],
) -> None:
    old = priced(OLD)
    assert actual_cost(old, writes(*split)) == actual_cost(old, writes())
    assert actual_cost(old, writes()).nano == nano("4")


def test_m54_a_split_meter_falls_back_to_cache_write_per_mtok_alone() -> None:
    only_5m = {k: v for k, v in SPLIT.items() if k != "cache_write_1h_per_mtok"}
    assert actual_cost(priced(only_5m), writes(five=MTOK // 2, hour=MTOK // 2)).nano == nano("3.25")


def test_m54_long_context_and_service_tiers_apply_to_the_split_meters() -> None:
    lc = {"threshold_input_tokens": 100, "input_multiplier": "5", "output_multiplier": "5"}
    long = priced(SPLIT, long_context=lc, service_tiers={"priority": "2"})
    assert actual_cost(long, writes(five=MTOK)).nano == nano("12.5")
    tiered = replace(writes(five=MTOK), service_tier="priority")
    assert actual_cost(long, tiered).nano == nano("25")


@pytest.mark.parametrize(
    ("meters", "found"),
    [
        ({"cache_write_5m_per_mtok": "2.5"}, "cache_write_5m_per_mtok needs cache_write_per_mtok"),
        ({"cache_write_1h_per_mtok": "4"}, "cache_write_1h_per_mtok needs cache_write_per_mtok"),
        (
            {"cache_write_per_mtok": "2.5", "cache_write_1h_per_mtok": "4"},
            "cache_write_1h_per_mtok needs cache_write_per_mtok at least as high",
        ),
        (
            {"cache_write_per_mtok": "2", "cache_write_5m_per_mtok": "2.5"},
            "cache_write_5m_per_mtok needs cache_write_per_mtok at least as high",
        ),
        ({"cache_write_per_mtok": "4", "cache_write_1h_per_mtok": 4}, "quoted decimal string"),
        ({"cache_write_per_mtok": "4", "cache_write_5m_per_mtok": "-1"}, "quoted decimal string"),
    ],
)
def test_m54_the_catalog_refuses_a_split_price_above_its_fallback(
    meters: dict[str, object], found: str
) -> None:
    base = {"input_per_mtok": "2", "output_per_mtok": "10"}
    raw = entry(base | meters, id="openai/test-model", mode="chat")  # type: ignore[arg-type]
    with pytest.raises(CatalogError, match=found):
        catalog(raw)


def test_m54_an_override_with_a_split_price_above_its_fallback_is_refused() -> None:
    bad = entry(SPLIT | {"cache_write_per_mtok": "3"})
    docs = [{"catalog_version": 1, "models": [m]} for m in (entry(SPLIT), bad)]
    with pytest.raises(CatalogError, match="at least as high"):
        parse(docs, "0" * 64, ledger_currency="USD")


def test_m54_a_split_above_the_writes_is_not_a_usage() -> None:
    with pytest.raises(ValueError, match="part of cache_write_tokens"):
        writes(five=MTOK, hour=1)


def test_m54_the_hold_prices_writes_at_the_dearest_price_the_settle_could_apply() -> None:
    """The hold is unchanged: the whole prompt at the dearest input meter, which is the fallback
    (an answer that does not split is charged at it), so a prompt written in full is covered."""
    est = Estimate(input_tokens=MTOK, max_output_tokens=0)
    assert worst_case(priced(SPLIT), est) == worst_case(priced(OLD), est)
    assert worst_case(priced(SPLIT), est).nano == nano("4")
    for split in ((MTOK, 0), (0, MTOK), (0, 0)):
        assert actual_cost(priced(SPLIT), writes(*split)).nano <= nano("4")


def test_m54_a_1_hour_mark_is_priced_by_a_1_hour_meter_or_a_fallback_twice_the_input() -> None:
    own_price = SPLIT | {"cache_write_per_mtok": "3", "cache_write_1h_per_mtok": "3"}
    assert _one_hour_writes(priced(own_price))  # an operator's own 1-hour price, below 2x
    assert _one_hour_writes(priced(OLD))  # an old catalog: 2x input, as M-51
    five_only = {k: v for k, v in own_price.items() if k != "cache_write_1h_per_mtok"}
    assert not _one_hour_writes(priced(five_only))  # no 1-hour price at all


def test_m54_a_stream_whose_split_moves_costs_the_most_of_each_part() -> None:
    first, then = writes(five=MTOK), writes(hour=MTOK)
    both = most(first, then)
    assert both.cache_write_tokens == 2 * MTOK and both.input_tokens == 2 * MTOK
    assert actual_cost(priced(SPLIT), both).nano == nano("6.5")
    stream = FinalUsage()
    stream.take(writes(hour=MTOK))
    stream.take(writes(five=MTOK))  # the same writes, now said to be the cheaper lifetime
    assert stream.doubtful
    result = stream.result()
    assert result is not None and actual_cost(priced(SPLIT), result).nano >= nano("4")


def test_m54_bundled_anthropic_entries_price_5m_at_1_25x_and_1h_at_2x_input() -> None:
    text = (resources.files("spendgate.catalog") / "prices.yaml").read_text(encoding="utf-8")
    anthropic = [m for m in yaml.safe_load(text)["models"] if m["id"].startswith("anthropic/")]
    assert anthropic
    for m in anthropic:
        meters = {k: Decimal(v) for k, v in m["meters"].items()}
        assert meters["cache_write_5m_per_mtok"] == meters["input_per_mtok"] * Decimal("1.25")
        assert meters["cache_write_1h_per_mtok"] == meters["input_per_mtok"] * 2
        assert meters["cache_write_per_mtok"] == meters["cache_write_1h_per_mtok"], m["id"]
