"""scripts/price_dates.py: a regenerated entry keeps its bundled date only at an unchanged price,
and the bundled entry of a price that changed stays for history (#172).

The blocks are written as the importers render them. No network.
"""

import re
from dataclasses import dataclass
from datetime import date

import pytest
import yaml
from price_dates import history_keys, keep_unchanged_dates, without_checked_on

from spendgate.core.price_regions import pick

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


@dataclass(frozen=True)
class Priced:
    id: str
    effective_from: date
    regions: tuple[str, ...] | None
    input: str


def price(text: str, region: str | None, day: str) -> str | None:
    """The input price lookup takes for `region` on `day` (None: a Region no entry lists)."""
    loaded = [
        Priced(
            e["id"],
            date.fromisoformat(e["effective_from"]),
            tuple(e["regions"]) if "regions" in e else None,
            str(yaml.safe_load(e["meters"]) if isinstance(e["meters"], str) else e["meters"]),
        )
        for e in yaml.safe_load("models:\n" + text)["models"]
    ]
    newest = sorted(loaded, key=lambda e: e.effective_from, reverse=True)
    found = pick(newest, region, date.fromisoformat(day))
    return None if found is None else found.input


def prices(text: str, *where: tuple[str | None, str]) -> list[str | None]:
    return [price(text, region, day) for region, day in where]


A = "{'input_per_mtok': '1.25', 'output_per_mtok': '10'}"  # the price `entry` gives by default
B = "{'input_per_mtok': '1', 'output_per_mtok': '8'}"  # CHEAP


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
def test_a_changed_price_takes_the_providers_date_and_the_old_entry_stays(
    field: str, old: str, new: str
) -> None:
    def priced(value: str, day: str) -> list[str]:
        lines = entry(day=day)
        if field in ("currency", "mode"):
            return [ln.replace(f"{field}: {old}", f"{field}: {value}") for ln in lines]
        if field == "meters":
            return entry(day=day, meters=value)
        return [*lines, f"    {field}: {value}"]

    fresh, bundled = block(priced(new, NEW)), block(priced(old, OLD))
    merged = keep_unchanged_dates(fresh, bundled)
    assert dates(merged) == [OLD, NEW]
    assert merged == block(priced(old, OLD), priced(new, NEW))  # the old entry, unchanged


def test_a_new_meter_takes_the_providers_date() -> None:
    more = '{ input_per_mtok: "1.25", cached_input_per_mtok: "0.125", output_per_mtok: "10" }'
    fresh = block(entry(day=NEW, meters=more))
    assert dates(keep_unchanged_dates(fresh, block(entry()))) == [OLD, NEW]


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
    # the bundled entries stay for the Regions that need them; eastus keeps its date
    assert keep_unchanged_dates(fresh, before) == block(
        entry(regions="[westus]"),
        entry(regions="[swedencentral]", meters=cheap),
        entry(regions="[eastus]"),
        entry(day=NEW, regions="[swedencentral, westus]", meters=cheap),
    )


def test_one_price_replacing_regions_of_different_prices_takes_the_providers_date() -> None:
    cheap = '{ input_per_mtok: "1", output_per_mtok: "8" }'
    before = block(entry(regions="[eastus]"), entry(regions="[westus]", meters=cheap))
    merged = keep_unchanged_dates(block(entry(day=NEW)), before)
    assert dates(merged) == [OLD, OLD, NEW, NEW]  # the two kept, the new one and its copy
    where = [("eastus", "2026-07-01"), ("westus", "2026-07-01"), ("westus", "2026-12-02")]
    assert prices(merged, *where, (None, "2026-12-02")) == [A, B, A, A]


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
    merged = keep_unchanged_dates(block(entry(day=NEW, regions=wrapped)), before)
    assert dates(merged) == [OLD, OLD, NEW]


def test_a_regionless_bundled_entry_at_another_price_overlaps_every_region() -> None:
    before = block(entry(regions="[eastus]"), entry(meters=CHEAP))
    fresh = block(entry(day=NEW, regions="[eastus, westus]"))
    merged = keep_unchanged_dates(fresh, before)
    assert dates(merged) == [OLD, OLD, NEW]  # eastus kept, a westus copy of the other, the new
    where = [("eastus", "2026-07-01"), ("westus", "2026-07-01"), ("westus", "2026-12-02")]
    assert prices(merged, *where, (None, "2026-07-01")) == [A, B, A, None]


def test_regions_merged_from_two_bundled_dates_keep_the_later_one() -> None:
    before = block(entry(day="2026-03-01", regions="[eastus]"), entry(regions="[westus]"))
    fresh = block(entry(day=NEW, regions="[eastus, westus]"))
    # the earlier entry stays, so eastus keeps its price from 2026-03-01
    assert dates(keep_unchanged_dates(fresh, before)) == ["2026-03-01", OLD]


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


# --- a changed price keeps the bundled entry (#172) -----------------------------------------------


@pytest.mark.parametrize("provider_day", [OLD, "2026-05-01"])
def test_a_price_back_dated_to_or_before_the_bundled_one_starts_the_next_day(
    provider_day: str,
) -> None:
    merged = keep_unchanged_dates(block(entry(day=provider_day, meters=CHEAP)), block(entry()))
    assert merged == block(entry(), entry(day="2026-06-02", meters=CHEAP))


def test_a_price_that_comes_back_is_a_new_entry_after_the_one_it_replaced() -> None:
    before = block(entry(), entry(day=NEW, meters=CHEAP))
    merged = keep_unchanged_dates(block(entry(day="2027-01-01")), before)
    assert merged == block(entry(), entry(day=NEW, meters=CHEAP), entry(day="2027-01-01"))


def test_a_region_no_longer_sold_loses_its_bundled_price_and_the_others_keep_theirs() -> None:
    before = block(entry(regions="[eastus, westus]"))
    fresh = block(entry(day=NEW, regions="[eastus]", meters=CHEAP))
    # kept for westus, the entry would price it for ever: an entry has no end date
    assert keep_unchanged_dates(fresh, before) == block(entry(regions="[eastus]"), *fresh_of(fresh))


def test_scoped_prices_made_equal_keep_each_region_its_history() -> None:
    before = block(
        entry(regions="[eastus, westus]"), entry(regions="[swedencentral]", meters=CHEAP)
    )
    merged = keep_unchanged_dates(block(entry(day=NEW)), before)
    where: list[tuple[str | None, str]] = [
        ("eastus", "2026-07-01"),
        ("swedencentral", "2026-07-01"),
    ]
    where += [("swedencentral", "2026-12-02"), ("eastus", "2026-12-02"), (None, "2026-12-02")]
    assert prices(merged, *where) == [A, B, A, A, A]
    assert price(merged, None, "2026-07-01") is None  # no Region-less price before either


def test_a_regionless_price_split_by_region_keeps_each_region_its_history() -> None:
    fresh = block(
        entry(day=NEW, regions="[eastus, westus]"),
        entry(day=NEW, regions="[swedencentral]", meters=CHEAP),
    )
    merged = keep_unchanged_dates(fresh, block(entry()))
    where = [("swedencentral", "2026-07-01"), ("swedencentral", "2026-12-02")]
    where += [("eastus", "2026-07-01"), ("eastus", "2026-12-02")]
    assert prices(merged, *where) == [A, B, A, A]
    assert dates(merged).count(NEW) == 1  # eastus and westus keep the bundled date
    # a Region that is not listed any more is refused, before as after: no end date (point 4)
    assert prices(merged, (None, "2026-07-01"), ("brazilsouth", "2026-12-02")) == [None, None]


def test_regionless_and_scoped_entries_of_one_id_compare_like_with_like() -> None:
    before = block(entry(), entry(regions="[eastus]", meters=CHEAP))
    fresh = block(entry(day=NEW), entry(day=NEW, regions="[eastus]", meters=CHEAP))
    assert keep_unchanged_dates(fresh, before) == before


def test_an_unchanged_price_beside_a_changed_one_is_left_alone() -> None:
    other = "azure_openai/global.gpt-y"
    before = block(entry(), entry(other))
    fresh = block(entry(day=NEW, meters=CHEAP), entry(other, day=NEW))
    assert keep_unchanged_dates(fresh, before) == block(
        entry(), entry(day=NEW, meters=CHEAP), entry(other)
    )


def test_a_new_entry_after_its_kept_history_and_the_end_marker_stay_in_place() -> None:
    before = block(entry(regions="[eastus, westus]"))
    fresh = block(
        entry(day=NEW, regions="[westus]", meters=CHEAP),
        entry(day=NEW, regions="[centralus, eastus]"),  # centralus newly listed at eastus's price
    )
    merged = keep_unchanged_dates(fresh, before)
    assert merged == block(
        entry(regions="[westus]"),
        entry(day=NEW, regions="[westus]", meters=CHEAP),
        entry(regions="[centralus, eastus]"),
    )
    assert merged.endswith(END + "\n")


def test_a_regionless_copy_is_rendered_after_its_entry_and_before_the_end_marker() -> None:
    before = block(entry(regions="[eastus]", meters=CHEAP))
    merged = keep_unchanged_dates(block(entry(day=NEW)), before)
    copy = entry(day=NEW)
    copy.insert(4, "    regions: [eastus]")
    assert merged == block(entry(regions="[eastus]", meters=CHEAP), entry(day=NEW), copy)


def test_check_ignores_every_checked_on() -> None:
    text = block(entry(checked=OLD), entry(day=NEW, checked=NEW))
    assert without_checked_on(text) == block(entry(checked=""), entry(day=NEW, checked=""))


SCENARIOS = {
    "a price change": (block(entry()), block(entry(day=NEW, meters=CHEAP))),
    "a back-dated price": (block(entry()), block(entry(day="2026-05-01", meters=CHEAP))),
    "a Region regrouped": (
        block(entry(regions="[eastus, westus]"), entry(regions="[swedencentral]", meters=CHEAP)),
        block(
            entry(day=NEW, regions="[eastus]"),
            entry(day=NEW, regions="[swedencentral, westus]", meters=CHEAP),
        ),
    ),
    "a price that comes back": (
        block(entry(), entry(day=NEW, meters=CHEAP)),
        block(entry(day="2027-01-01")),
    ),
    "dates merged": (
        block(entry(day="2026-03-01", regions="[eastus]"), entry(regions="[westus]")),
        block(entry(day=NEW, regions="[eastus, westus]")),
    ),
    "a Region-less price split by Region": (
        block(entry()),
        block(entry(regions="[eastus]"), entry(day=NEW, regions="[westus]", meters=CHEAP)),
    ),
    "scoped prices made equal": (
        block(entry(regions="[eastus]"), entry(regions="[westus]", meters=CHEAP)),
        block(entry(day=NEW)),
    ),
    "Region-less and scoped, the Region-less price changed": (
        block(entry(), entry(regions="[eastus]", meters=CHEAP)),
        block(entry(day=NEW, meters=CHEAP), entry(day=NEW, regions="[eastus]", meters=CHEAP)),
    ),
    "Region-less and scoped, unchanged": (
        block(entry(), entry(regions="[eastus]", meters=CHEAP)),
        block(entry(day=NEW), entry(day=NEW, regions="[eastus]", meters=CHEAP)),
    ),
}


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_second_run_on_the_same_data_changes_nothing(scenario: str) -> None:
    before, fresh = SCENARIOS[scenario]
    once = keep_unchanged_dates(fresh, before)
    assert keep_unchanged_dates(fresh, once) == once
    assert keep_unchanged_dates(fresh, keep_unchanged_dates(fresh, once)) == once
    assert len(yaml.safe_load("models:\n" + once)["models"]) == once.count("  - id: ")


def fresh_of(text: str) -> list[list[str]]:
    """The entries of a block `block` built, as `entry` gave them."""
    body = text.splitlines()[2:-1]
    starts = [i for i, line in enumerate(body) if line.startswith("  - id: ")]
    return [body[a:b] for a, b in zip(starts, [*starts[1:], len(body)], strict=True)]


def test_history_keys_name_the_kept_older_entries_only() -> None:
    gpt_x = "azure_openai/global.gpt-x"
    both = block(
        entry(regions="[eastus, westus]"), entry(day=NEW, regions="[westus]", meters=CHEAP)
    )
    assert history_keys(both) == set()  # the older entry still prices eastus
    one = block(entry(regions="[westus]"), entry(day=NEW, regions="[westus]", meters=CHEAP))
    assert history_keys(one) == {(gpt_x, OLD, frozenset({"westus"}))}
    assert history_keys(block(entry(), entry(day=NEW, meters=CHEAP))) == {(gpt_x, OLD, None)}
    assert history_keys(None) == set()
