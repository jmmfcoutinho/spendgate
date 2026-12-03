"""A bundled entry that supersedes an override entry of the same id is named (T-CAT-06).

Lookup takes the newest `effective_from` in force, whichever file it came from, so a bundled
entry dated after an operator's override prices the id from its own date until a later entry
of the same Region tier takes over. Named when that window is open on the check's date or later.
"""

import pytest

from spendgate.core.catalog import Catalog
from tests.unit.test_catalog import build, doc, entry, ms

ID = "openai/example"
LIST = {"input_per_mtok": "2", "output_per_mtok": "8"}
OURS = {"input_per_mtok": "5", "output_per_mtok": "20"}  # the operator's price, above list
TODAY = ms("2026-12-02")


def redated() -> dict[str, object]:
    """A bundled catalog whose provider re-dated the meter: same price, a later date."""
    return doc(entry(ID, effective_from="2026-12-01", meters=LIST, verified=True))


def overridden(*overrides: dict[str, object], bundled: dict[str, object] | None = None) -> Catalog:
    return build(bundled or redated(), doc(*overrides))


def test_t_cat_06_a_bundled_entry_dated_after_an_override_is_named() -> None:
    catalog = overridden(entry(ID, effective_from="2026-10-01", meters=OURS))
    assert catalog.bundled_over_override(TODAY) == ((f"{ID}@2026-10-01", f"{ID}@2026-12-01"),)


def test_t_cat_06_a_scheduled_bundled_entry_is_named_before_its_date() -> None:
    bundled = doc(
        entry(ID, effective_from="2026-01-01", meters=LIST),
        entry(ID, effective_from="2027-03-01", meters=LIST),
    )
    catalog = overridden(entry(ID, effective_from="2026-01-01", meters=OURS), bundled=bundled)
    assert catalog.bundled_over_override(TODAY) == ((f"{ID}@2026-01-01", f"{ID}@2027-03-01"),)


def test_t_cat_06_a_bundled_entry_dated_tomorrow_is_named_today() -> None:
    bundled = doc(entry(ID, effective_from="2026-12-03", meters=LIST))
    catalog = overridden(entry(ID, effective_from="2026-10-01", meters=OURS), bundled=bundled)
    assert catalog.bundled_over_override(TODAY) == ((f"{ID}@2026-10-01", f"{ID}@2026-12-03"),)


def test_t_cat_06_the_override_entry_it_displaces_is_named() -> None:
    catalog = overridden(
        entry(ID, effective_from="2026-06-01", meters=OURS),
        entry(ID, effective_from="2026-11-01", meters=OURS),
    )
    assert catalog.bundled_over_override(TODAY) == ((f"{ID}@2026-11-01", f"{ID}@2026-12-01"),)


def test_t_cat_06_a_bundled_entry_between_two_override_entries_is_named_until_the_second() -> None:
    catalog = overridden(
        entry(ID, effective_from="2026-01-01", meters=OURS),
        entry(ID, effective_from="2027-01-01", meters=OURS),
    )
    named = ((f"{ID}@2026-01-01", f"{ID}@2026-12-01"),)
    assert catalog.lookup("openai", "example", TODAY).meters.input_per_mtok == 2
    assert catalog.bundled_over_override(TODAY) == named
    assert catalog.bundled_over_override(ms("2026-12-31")) == named
    assert catalog.bundled_over_override(None) == named  # no date: every window counts
    # The window has ended: the operator's 2027 entry is in force again.
    assert catalog.bundled_over_override(ms("2027-01-01")) == ()


def test_t_cat_06_a_window_closed_by_a_later_bundled_entry_is_not_named_once_ended() -> None:
    bundled = doc(
        entry(ID, effective_from="2026-03-01", meters=LIST),
        entry(ID, effective_from="2026-12-01", meters=LIST),
    )
    catalog = overridden(entry(ID, effective_from="2026-01-01", meters=OURS), bundled=bundled)
    assert catalog.bundled_over_override(TODAY) == ((f"{ID}@2026-01-01", f"{ID}@2026-12-01"),)
    assert catalog.bundled_over_override(ms("2026-11-30")) == (
        (f"{ID}@2026-01-01", f"{ID}@2026-03-01"),
        (f"{ID}@2026-01-01", f"{ID}@2026-12-01"),
    )


@pytest.mark.parametrize("day", ["2026-12-01", "2026-12-02"])
def test_t_cat_06_an_override_dated_on_or_after_the_bundled_entry_is_not_named(day: str) -> None:
    catalog = overridden(entry(ID, effective_from=day, meters=OURS))
    assert catalog.bundled_over_override(TODAY) == ()
    assert catalog.bundled_over_override(None) == ()
    assert catalog.lookup("openai", "example", TODAY).meters.input_per_mtok == 5


def test_t_cat_06_ids_without_an_override_and_overrides_of_new_ids_are_not_named() -> None:
    assert build(redated()).bundled_over_override(TODAY) == ()
    assert overridden(entry("openai/other", meters=OURS)).bundled_over_override(TODAY) == ()


def test_t_cat_06_entries_of_two_override_files_are_both_the_operators() -> None:
    first = doc(entry(ID, effective_from="2026-12-05", meters=OURS))
    second = doc(entry(ID, effective_from="2026-10-01", meters=OURS))
    catalog = build(redated(), first, second)
    # The bundled entry wins from 2026-12-01 until the first file's entry of 2026-12-05.
    assert catalog.bundled_over_override(TODAY) == ((f"{ID}@2026-10-01", f"{ID}@2026-12-01"),)
    assert catalog.bundled_over_override(ms("2026-12-05")) == ()
    # Two override files alone never name each other.
    alone = build(doc(entry("openai/other")), first, second)
    assert alone.bundled_over_override(None) == ()


def test_t_cat_06_region_sets_are_compared_as_lookup_counts_them() -> None:
    eu = {"regions": ["westeurope", "swedencentral"]}
    bundled = doc(
        entry(ID, effective_from="2026-12-01", meters=LIST),
        entry(ID, effective_from="2026-12-01", meters=LIST, **eu),
    )
    # A Region-scoped override is outdated only by a Region-scoped entry listing one of its Regions.
    scoped = entry(ID, effective_from="2026-10-01", meters=OURS, regions=["westeurope"])
    elsewhere = entry(ID, effective_from="2026-10-01", meters=OURS, regions=["eastus"])
    catalog = overridden(scoped, elsewhere, bundled=bundled)
    assert catalog.bundled_over_override(TODAY) == (
        (f"{ID}@2026-10-01~westeurope", f"{ID}@2026-12-01~westeurope,swedencentral"),
    )
    # Each Region is compared on its own: westeurope's override is current, swedencentral's is not.
    current = entry(ID, effective_from="2026-11-05", meters=OURS, regions=["westeurope"])
    newer = entry(ID, effective_from="2026-12-05", meters=OURS, regions=["westeurope"])
    old = entry(ID, effective_from="2026-10-01", meters=OURS, regions=["swedencentral"])
    catalog = overridden(current, newer, old, bundled=bundled)
    assert catalog.bundled_over_override(ms("2026-12-05")) == (
        (f"{ID}@2026-10-01~swedencentral", f"{ID}@2026-12-01~westeurope,swedencentral"),
    )
    # A region-less override is outdated only by a region-less entry.
    catalog = overridden(entry(ID, effective_from="2026-10-01", meters=OURS), bundled=bundled)
    assert catalog.bundled_over_override(TODAY) == ((f"{ID}@2026-10-01", f"{ID}@2026-12-01"),)


def test_t_cat_06_each_window_ends_at_the_next_entry_of_the_tier() -> None:
    bundled = doc(
        entry(ID, effective_from="2026-03-01", meters=LIST),
        entry(ID, effective_from="2026-12-01", meters=LIST),
    )
    catalog = overridden(
        entry(ID, effective_from="2026-01-01", meters=OURS),
        entry(ID, effective_from="2026-06-01", meters=OURS),
        bundled=bundled,
    )
    # 2026-03-01 priced until the override of 2026-06-01: on 2026-07-01 only the next one is named.
    assert catalog.bundled_over_override(ms("2026-07-01")) == (
        (f"{ID}@2026-06-01", f"{ID}@2026-12-01"),
    )
