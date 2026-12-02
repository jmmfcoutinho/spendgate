"""scripts/price_dates.py: a regenerated entry keeps its bundled date only at an unchanged price.

The blocks are written as the importers render them. No network.
"""

import re

import pytest
import yaml
from price_dates import keep_unchanged_dates

BEGIN = "  # >>> generated: do not edit by hand"
END = "  # <<< end generated"
OLD, NEW = "2026-06-01", "2026-12-01"


def entry(  # noqa: PLR0913 - one catalog entry, field by field
    id_: str = "azure_openai/global.gpt-x",
    *,
    day: str = OLD,
    regions: str | None = None,
    meters: str = '{ input_per_mtok: "1.25", output_per_mtok: "10" }',
    checked: str = OLD,
    note: str = "Azure Retail Prices API: the same price in all 25 Regions.",
    extra: tuple[str, ...] = (),
) -> list[str]:
    lines = [
        f"  - id: {id_}",
        "    mode: chat",
        "    currency: USD",
        f'    effective_from: "{day}"',
        "    verified: true",
        f'    checked_on: "{checked}"',
        f'    note: "{note}"',
    ]
    if regions is not None:
        lines.append(f"    regions: {regions}")
    return [*lines, f"    meters: {meters}", *extra]


def block(*entries: list[str]) -> str:
    lines = [line for e in entries for line in e]
    return "\n".join([BEGIN, "  # Source: a header line.", *lines, END]) + "\n"


def dates(text: str) -> list[str]:
    return re.findall(r'^    effective_from: "([0-9-]+)"$', text, re.MULTILINE)


def test_the_blocks_these_tests_build_load_as_catalog_yaml() -> None:
    text = block(entry(regions="[eastus,\n              westus]"), entry("azure_openai/global.y"))
    loaded = yaml.safe_load("models:\n" + text)["models"]
    assert [e["effective_from"] for e in loaded] == dates(text) == [OLD, OLD]
    assert loaded[0]["regions"] == ["eastus", "westus"]


def test_a_redated_entry_with_an_unchanged_price_keeps_the_bundled_date() -> None:
    fresh = block(entry(day=NEW, checked=NEW, note="Azure: the same price in all 29 Regions."))
    kept = keep_unchanged_dates(fresh, block(entry()))
    assert dates(kept) == [OLD]
    assert kept == fresh.replace(f'effective_from: "{NEW}"', f'effective_from: "{OLD}"')


@pytest.mark.parametrize(
    ("field", "old", "new"),
    [
        ("meters", '{ input_per_mtok: "1.25" }', '{ input_per_mtok: "1.5" }'),
        ("currency", "USD", "EUR"),
        ("mode", "chat", "responses"),
        ("limits", "{ max_output_tokens: 128000 }", "{ max_output_tokens: 64000 }"),
        ("long_context", '{ input_multiplier: "2" }', '{ input_multiplier: "2.5" }'),
        ("deprecation_date", '"2027-06-01"', '"2027-03-01"'),
    ],
)
def test_a_changed_price_takes_the_providers_date(field: str, old: str, new: str) -> None:
    def priced(value: str, day: str) -> list[str]:
        lines = entry(day=day)
        if field in ("currency", "mode"):
            return [ln.replace(f"{field}: {old}", f"{field}: {value}") for ln in lines]
        if field == "meters":
            return entry(day=day, meters=value)
        return [*lines, f"    {field}: {value}"]

    fresh = block(priced(new, NEW))
    assert dates(keep_unchanged_dates(fresh, block(priced(old, OLD)))) == [NEW]


def test_a_new_meter_takes_the_providers_date() -> None:
    more = '{ input_per_mtok: "1.25", cached_input_per_mtok: "0.125", output_per_mtok: "10" }'
    fresh = block(entry(day=NEW, meters=more))
    assert dates(keep_unchanged_dates(fresh, block(entry()))) == [NEW]


def test_a_new_id_takes_the_providers_date() -> None:
    fresh = block(entry(day=NEW), entry("azure_openai/global.gpt-y", day=NEW))
    assert dates(keep_unchanged_dates(fresh, block(entry()))) == [OLD, NEW]


def test_a_region_whose_price_changed_takes_the_providers_date() -> None:
    cheap = '{ input_per_mtok: "1", output_per_mtok: "8" }'
    before = block(
        entry(regions="[eastus, westus]"), entry(regions="[swedencentral]", meters=cheap)
    )
    # westus moves to the cheaper price: an unchanged price for swedencentral, a change for westus
    fresh = block(
        entry(day=NEW, regions="[eastus]"),
        entry(day=NEW, regions="[swedencentral, westus]", meters=cheap),
    )
    assert dates(keep_unchanged_dates(fresh, before)) == [OLD, NEW]


def test_one_price_replacing_regions_of_different_prices_takes_the_providers_date() -> None:
    cheap = '{ input_per_mtok: "1", output_per_mtok: "8" }'
    before = block(entry(regions="[eastus]"), entry(regions="[westus]", meters=cheap))
    assert dates(keep_unchanged_dates(block(entry(day=NEW)), before)) == [NEW]


def test_a_newly_listed_region_joins_its_price_with_the_bundled_date() -> None:
    wrapped = "[centralus, eastus, eastus2,\n              westus, westus2, westus3]"
    before = block(entry(regions="[centralus, eastus, eastus2, westus, westus3]"))
    assert dates(keep_unchanged_dates(block(entry(day=NEW, regions=wrapped)), before)) == [OLD]


def test_regions_a_bundled_entry_never_priced_do_not_keep_its_date() -> None:
    before = block(entry(regions="[eastus]"))
    assert dates(keep_unchanged_dates(block(entry(day=NEW, regions="[westus]")), before)) == [NEW]


CHEAP = '{ input_per_mtok: "1", output_per_mtok: "8" }'


def test_a_region_on_a_wrapped_line_priced_differently_before_takes_the_providers_date() -> None:
    before = block(entry(regions="[eastus, westus]"), entry(regions="[westus2]", meters=CHEAP))
    wrapped = "[eastus, westus,\n              westus2]"
    assert dates(keep_unchanged_dates(block(entry(day=NEW, regions=wrapped)), before)) == [NEW]


def test_a_regionless_bundled_entry_at_another_price_overlaps_every_region() -> None:
    before = block(entry(regions="[eastus]"), entry(meters=CHEAP))
    fresh = block(entry(day=NEW, regions="[eastus, westus]"))
    assert dates(keep_unchanged_dates(fresh, before)) == [NEW]


def test_regions_merged_from_two_bundled_dates_keep_the_later_one() -> None:
    before = block(entry(day="2026-03-01", regions="[eastus]"), entry(regions="[westus]"))
    fresh = block(entry(day=NEW, regions="[eastus, westus]"))
    assert dates(keep_unchanged_dates(fresh, before)) == [OLD]


@pytest.mark.parametrize(
    "line",
    [
        "    maxOutputTokens: 5",  # a field name the importers never write
        "   meters: { }",  # neither a field nor a continuation
        "  # a comment inside the entry",
        "",
    ],
)
def test_an_entry_with_a_line_the_reader_does_not_know_takes_the_providers_date(line: str) -> None:
    def odd(day: str) -> list[str]:
        lines = entry(day=day)
        return [*lines[:2], line, *lines[2:]]

    assert dates(keep_unchanged_dates(block(odd(NEW)), block(entry()))) == [NEW]  # in the fresh
    assert dates(keep_unchanged_dates(block(entry(day=NEW)), block(odd(OLD)))) == [NEW]  # bundled


@pytest.mark.parametrize(
    "comment",
    ["  # westus2 is listed below", "              # westus2"],
)
def test_a_comment_inside_a_wrapped_region_list_takes_the_providers_date(comment: str) -> None:
    before = block(entry(regions="[eastus, westus]"))
    wrapped = f"[eastus,\n{comment}\n              westus]"
    assert dates(keep_unchanged_dates(block(entry(day=NEW, regions=wrapped)), before)) == [NEW]


def test_without_a_bundled_block_every_entry_takes_the_providers_date() -> None:
    fresh = block(entry(day=NEW))
    assert keep_unchanged_dates(fresh, None) == fresh
    assert keep_unchanged_dates(fresh, block()) == fresh
