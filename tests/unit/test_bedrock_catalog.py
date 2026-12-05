"""The bundled Bedrock Claude 5.x entries (issues #100, #105): one per inference profile AWS offers.

AWS's Price List (read 2026-11-26) has one global price per Claude 5.x model and a standard price,
for the geographic profiles and in-Region use, of exactly 1.1x it in every commercial Region. These
tests hold the generated catalog to that structure, so a mapping slip in the importer shows up as a
broken ratio, and to the profile ids AWS's model cards list, so a geography is neither dropped nor
invented. Every Bedrock entry must also resolve from its date, and its id today, in a Region it
prices.
"""

import re
from datetime import datetime
from decimal import Decimal
from functools import cache
from importlib import resources
from typing import Any

import bedrock_prices
import pytest
import yaml
from price_dates import keep_unchanged_dates

from spendgate.core.catalog import Catalog, parse

GEOGRAPHIC = ("us", "ca", "eu", "au", "jp", "in")
# Inference profiles on bedrock-runtime per AWS's model cards (2026-11-26); "" = bare id.
PROFILES = {
    "claude-fable-5": {"us", "global"},
    "claude-fable-5-1": {"us", "global"},
    "claude-fable-5-2": {"us", "global"},
    "claude-haiku-5-5": {"us", "ca", "eu", "au", "jp", "global", ""},  # "" kept (see the note)
    "claude-mythos-5-1": {"us", "global"},
    "claude-mythos-5-2": {"us", "global"},
    "claude-opus-5": {"us", "eu", "au", "in", "global"},
    "claude-opus-5-5": {"us", "eu", "au", "jp", "global", ""},
    "claude-sonnet-5": {"us", "eu", "au", "in", "global"},
    "claude-sonnet-5-5": {"us", "ca", "eu", "au", "global"},
}
CLAUDE_5 = re.compile(r"claude-(fable|haiku|mythos|opus|sonnet)-5(-\d+)?")
STANDARD = Decimal("1.1")  # geographic or in-Region over global, in every commercial Region
NOW_MS = 1_795_651_200_000  # 2026-11-26


def shipped() -> str:
    return (resources.files("spendgate.catalog") / "prices.yaml").read_text(encoding="utf-8")


def bundled(text: str | None = None) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = yaml.safe_load(text or shipped())["models"]
    return [e for e in models if e["id"].startswith("bedrock/")]


def split(model_id: str) -> tuple[str, str]:
    """(`us`, `claude-haiku-5-5`) from `bedrock/us.anthropic.claude-haiku-5-5`; "" in-Region."""
    prefix, _, name = model_id.removeprefix("bedrock/").rpartition("anthropic.")
    return prefix.removesuffix("."), name


def claude_5(text: str | None = None) -> list[dict[str, Any]]:
    return [e for e in bundled(text) if CLAUDE_5.fullmatch(split(e["id"])[1])]


def ms(day: str) -> int:
    return int(datetime.fromisoformat(f"{day}T00:00:00+00:00").timestamp()) * 1000


@cache
def catalog(text: str | None = None) -> Catalog:
    return parse([yaml.safe_load(text or shipped())], "0" * 64, ledger_currency="USD")


def current(entries: list[dict[str, Any]], text: str | None = None) -> list[dict[str, Any]]:
    """The entries lookup takes once every bundled entry is in force: no older price kept (#172)."""
    last = ms(max(e["effective_from"] for e in bundled(text)))
    out = []
    for e in entries:
        model = e["id"].removeprefix("bedrock/")
        found = [
            catalog(text).lookup("bedrock", model, last, r) for r in e.get("regions") or [None]
        ]
        if any(f.price_id == f"{e['id']}@{e['effective_from']}" for f in found):
            out.append(e)
    return out


def check_standard_is_1_1x_global(name: str, text: str | None = None) -> None:
    entries = [e for e in current(claude_5(text), text) if split(e["id"])[1] == name]
    (world,) = [e for e in entries if split(e["id"])[0] == "global"]
    assert world["deployment_type"] == "global"
    for entry in entries:
        prefix = split(entry["id"])[0]
        if prefix == "global":
            continue
        assert entry["deployment_type"] == ("data_zone" if prefix in GEOGRAPHIC else "regional")
        assert not any(r.startswith("us-gov-") for r in entry.get("regions", [])), entry["id"]
        assert set(entry["meters"]) == set(world["meters"])
        for meter, value in entry["meters"].items():
            expected = Decimal(world["meters"][meter]) * STANDARD
            assert Decimal(value) == expected, (prefix, name, meter)
        assert entry.get("long_context") == world.get("long_context")
        assert entry["limits"] == world["limits"]


def check_every_entry_resolves(text: str | None = None) -> None:
    """Each entry from its own date; and its id from then on, today included once begun."""
    for raw in bundled(text):
        region = raw["regions"][0] if raw.get("regions") else None
        model = raw["id"].removeprefix("bedrock/")
        since = ms(raw["effective_from"])
        entry = catalog(text).lookup("bedrock", model, since, region)
        assert entry.price_id == f"{raw['id']}@{raw['effective_from']}"
        assert entry.limits is not None
        assert entry.limits.max_output_tokens == raw["limits"]["max_output_tokens"]
        assert entry.meters.input_per_mtok == Decimal(raw["meters"]["input_per_mtok"])
        assert catalog(text).lookup("bedrock", model, max(NOW_MS, since), region).id == raw["id"]


def test_bedrock_claude_5_profiles_are_the_ones_aws_offers_per_model() -> None:
    found: dict[str, set[str]] = {}
    for entry in claude_5():
        prefix, name = split(entry["id"])
        found.setdefault(name, set()).add(prefix)
    assert found == PROFILES


@pytest.mark.parametrize("name", sorted(PROFILES))
def test_every_standard_bedrock_price_is_1_1x_the_global_price_meter_by_meter(name: str) -> None:
    check_standard_is_1_1x_global(name)


def test_only_haiku_5_5_has_the_long_context_surcharge_among_bedrock_claude_models() -> None:
    for entry in bundled():
        name = split(entry["id"])[1]
        if not name.startswith("claude-"):
            continue
        has_rule = "long_context" in entry
        assert has_rule == (name == "claude-haiku-5-5"), entry["id"]
        if has_rule:
            assert entry["long_context"] == {
                "threshold_input_tokens": 100000,
                "input_multiplier": "5",
                "output_multiplier": "5",
            }


def test_every_bedrock_entry_resolves_from_its_date_and_its_id_today_in_a_region_it_prices() -> (
    None
):
    check_every_entry_resolves()


def repriced(day: str) -> str:
    """The shipped catalog as the importer would write it after AWS doubles Claude Opus 5's
    prices from `day` and adds a model priced from that day (#172): older entries kept."""
    text = shipped()
    before, block, after = bedrock_prices.split_catalog(text)
    head, *entries = block.split("  - id: ")
    fresh = [head]
    for body in entries:
        new = body
        if body.split("\n", 1)[0].endswith("anthropic.claude-opus-5"):
            new = re.sub(r'effective_from: "[0-9-]+"', f'effective_from: "{day}"', new)
            new = re.sub(
                r'(_per_mtok): "([0-9.]+)"', lambda m: f'{m[1]}: "{Decimal(m[2]) * 2}"', new
            )
            if new.startswith("bedrock/global."):
                added = new.replace("anthropic.claude-opus-5\n", "zz.added-model\n", 1)
                fresh.append(added.split(bedrock_prices.END)[0])
        fresh.append(new)
    return before + keep_unchanged_dates("  - id: ".join(fresh), block) + after


def test_the_checks_hold_after_a_claude_5_price_change_and_a_model_added_later() -> None:
    text = repriced("2026-12-10")
    opus = [e for e in claude_5(text) if split(e["id"])[1] == "claude-opus-5"]
    assert len(opus) == 2 * len(PROFILES["claude-opus-5"])  # the old prices kept
    check_standard_is_1_1x_global("claude-opus-5", text)
    check_every_entry_resolves(text)


def test_claude_5_limits_on_bedrock_are_the_model_cards() -> None:
    for entry in claude_5():
        assert entry["limits"] == {
            "max_output_tokens": 128000,
            "context_window": 1000000,
            "max_image_tokens": 6000,
        }, entry["id"]


def test_amazon_ergo_1_0_has_its_model_card_prices_on_the_profiles_aws_offers() -> None:
    """AWS lists Ergo 1.0 only under bedrock-mantle usage types; its model card (read 2026-12-05)
    bills the bedrock-runtime profiles at those rates: global 1.00/3.00, US 1.10/3.30 per 1M
    input/output tokens, cache read 0.03/0.033 and cache write (30 min) 1.25/1.375."""
    day = ms("2026-12-02")
    world = catalog().lookup("bedrock", "global.amazon.ergo-1.0", day, "eu-west-1").meters
    assert (world.input_per_mtok, world.output_per_mtok) == (Decimal(1), Decimal(3))
    assert (world.cached_input_per_mtok, world.cache_write_per_mtok) == (
        Decimal("0.03"),
        Decimal("1.25"),
    )
    for region in ("us-east-1", "us-east-2", "us-west-1", "us-west-2"):
        us = catalog().lookup("bedrock", "us.amazon.ergo-1.0", day, region).meters
        assert (us.input_per_mtok, us.output_per_mtok) == (Decimal("1.1"), Decimal("3.3"))
        assert (us.cached_input_per_mtok, us.cache_write_per_mtok) == (
            Decimal("0.033"),
            Decimal("1.375"),
        )
    ergo = [e for e in bundled() if "ergo" in e["id"]]
    assert sorted(e["id"] for e in ergo) == [
        "bedrock/global.amazon.ergo-1.0",
        "bedrock/us.amazon.ergo-1.0",  # no in-Region id: the card lists no in-Region use
    ]
    assert all(e["effective_from"] == "2026-12-01" for e in ergo)  # its launch day
    assert all(e["limits"]["max_output_tokens"] == 131072 for e in ergo)
