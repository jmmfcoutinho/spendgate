"""`scripts/price_block.py`: a generated block must load to the whole entries built, and to nothing
else.
"""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import azure_prices as ap
import bedrock_prices as bp
import price_block
import pytest
import yaml

DATA = Path(__file__).resolve().parents[2] / "tests" / "data"
GOOD = """\
  # x
  - id: a/b
    mode: chat
    verified: true
    effective_from: "2026-11-01"
    regions: [r1]
    meters: { m: "1" }
    limits: { max_output_tokens: 1 }
"""
BUILT: list[dict[str, Any]] = [
    {
        "id": "a/b",
        "mode": "chat",
        "verified": True,
        "effective_from": "2026-11-01",
        "regions": ["r1"],
        "meters": {"m": "1"},
        "limits": {"max_output_tokens": 1},
    }
]
OTHER = {
    "two entries": GOOD + GOOD,
    "none": "  # only a comment\n",
    "another id": GOOD.replace("a/b", "a/c"),
    "another Region": GOOD.replace("r1", "r2"),
    "a Region that is a number": GOOD.replace("r1", "1"),
    "another date": GOOD.replace("11-01", "11-02"),
    "a bare date": GOOD.replace('"2026-11-01"', "2026-11-01"),
    "no date": GOOD.replace('"2026-11-01"', "2026-13-45"),
    "another price": GOOD.replace('"1"', '"2"'),
    "another mode": GOOD.replace("chat", "messages"),
    "unverified": GOOD.replace("true", "false"),
    "1 for true": GOOD.replace("true", "1"),
    "true for 1": GOOD.replace("tokens: 1", "tokens: true"),
    "another limit": GOOD.replace("tokens: 1", "tokens: 2"),
    "a multiplier": GOOD + '    price_multiplier: "0.001"\n',
    "a currency": GOOD + "    currency: JPY\n",
    "an end": GOOD + '    effective_to: "2026-11-02"\n',
    "a long context": GOOD + '    long_context: { input_multiplier: "0.1" }\n',
    "a field less": GOOD.replace("    mode: chat\n", ""),
    "a key twice": GOOD + '    meters: { m: "1" }\n',
    "a top-level key": GOOD + "other: 1\n",
    "a second list": "  - id: a/b\nmodels:\n" + GOOD,  # it would replace the catalog's models
    "no YAML": GOOD + "  - {\n",
    "text": GOOD + "  - text\n",
}


@pytest.mark.parametrize("kind", OTHER)
def test_a_block_that_says_anything_else_does_not_read_back(kind: str) -> None:
    assert price_block.reads_back(GOOD, BUILT)
    assert price_block.reads_back("  # an empty block\n", [])
    assert OTHER[kind] != GOOD
    assert not price_block.reads_back(OTHER[kind], BUILT)


def fields(block: str) -> list[set[str]]:
    return [
        set(e) | set(e.get("limits", ())) for e in yaml.safe_load("models:\n" + block)["models"]
    ]


OPTIONAL = {"regions", "deprecation_date", "long_context", "limits", "context_window"}


def changed(lines: list[str], start: str) -> list[str]:
    """`lines` with the first character of one field's value replaced."""
    (at,) = [i for i, line in enumerate(lines) if line.startswith(start)]
    return [*lines[:at], f"{start} {{ x: y }}", *lines[at + 1 :]]


def aws() -> tuple[list[bp.Entry], bp.Offer]:
    table = bp.load_table(DATA / "aws_pricelist" / "models.yaml")
    offer = bp.read_offers(DATA / "aws_pricelist", table)
    return bp.build_entries(table, bp.index_prices(offer.prices))[0], offer


def azure() -> ap.Built:
    return ap.build(ap.read_items(ap.load_items((DATA / "azure_retail/items.json").read_bytes())))


def test_every_field_of_a_bedrock_entry_is_compared(monkeypatch: pytest.MonkeyPatch) -> None:
    built, offer = aws()
    block = bp.render_block(built, offer, "2026-11-26")
    assert set().union(*fields(block)) >= OPTIONAL, "the recorded data has every kind of field"
    real, tried = bp.render_entry, 0
    for entry in built:
        for line in real(entry, "2026-11-26")[1:]:
            start = line.partition(":")[0] + ":"

            def bent(
                e: bp.Entry, day: str, entry: bp.Entry = entry, start: str = start
            ) -> list[str]:
                return changed(real(e, day), start) if e is entry else real(e, day)

            monkeypatch.setattr(bp, "render_entry", bent)
            with pytest.raises(bp.InputError, match="read back"):
                bp.render_block(built, offer, "2026-11-26")
            tried += 1
    assert tried > len(built) * 9


def test_every_field_of_an_azure_entry_is_compared(monkeypatch: pytest.MonkeyPatch) -> None:
    built, day = azure(), date(2026, 11, 26)
    assert set().union(*fields(ap.render(built, day))) >= OPTIONAL
    real, tried = ap.entry_lines, 0
    entries = list(
        {tuple(x.partition(":")[0] for x in real(e, day)): e for e in built.entries}.values()
    )
    for entry in entries:  # one entry per set of fields
        one = ap.Built([entry], [])
        for line in real(entry, day)[1:]:
            if not (start := line.partition(":")[0] + ":").startswith("    ") or line[4] == " ":
                continue  # the rest of a wrapped list of Regions
            monkeypatch.setattr(
                ap, "entry_lines", lambda e, d, start=start: changed(real(e, d), start)
            )
            with pytest.raises(ap.ImportFailure, match="read back"):
                ap.render(one, day)
            tried += 1
    assert tried > len(entries) * 9


UNEQUAL = {"input_multiplier": "2", "output_multiplier": "1.5"}


def long_rules(block: str) -> list[dict[str, Any]]:
    return [e["long_context"] for e in yaml.safe_load("models:\n" + block)["models"]]


def test_unequal_bedrock_long_multipliers_keep_their_side(monkeypatch: pytest.MonkeyPatch) -> None:
    built, offer = aws()
    rule = (100_000, Decimal(2), Decimal("1.5"))
    one = replace(built[0], price=replace(built[0].price, long=rule))
    block = bp.render_block([one], offer, "2026-11-26")
    assert long_rules(block) == [{"threshold_input_tokens": 100_000} | UNEQUAL]
    swapped = replace(one, price=replace(one.price, long=(rule[0], rule[2], rule[1])))
    real = bp.render_entry
    monkeypatch.setattr(bp, "render_entry", lambda _, day: real(swapped, day))
    with pytest.raises(bp.InputError, match="read back"):
        bp.render_block([one], offer, "2026-11-26")


def test_unequal_azure_long_multipliers_keep_their_side(monkeypatch: pytest.MonkeyPatch) -> None:
    entry, day = azure().entries[0], date(2026, 11, 26)
    one = replace(entry, body=(entry.body[0], ("2", "1.5")))
    threshold = {"threshold_input_tokens": ap.LONG_CONTEXT_INPUT_TOKENS}
    assert long_rules(ap.render(ap.Built([one], []), day)) == [threshold | UNEQUAL]
    swapped = replace(entry, body=(entry.body[0], ("1.5", "2")))
    real = ap.entry_lines
    monkeypatch.setattr(ap, "entry_lines", lambda _, d: real(swapped, d))
    with pytest.raises(ap.ImportFailure, match="read back"):
        ap.render(ap.Built([one], []), day)
