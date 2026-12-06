"""scripts/bedrock_prices.py: the Bedrock importer, on a recorded subset of the AWS Price List.

No network: tests/data/aws_pricelist/ holds a trimmed copy of both offers (a few products and
their on-demand terms, as AWS published them) and a small model table; downloads use a fake.
"""
# ruff: noqa: ANN401  (the script is loaded dynamically, so its types are Any here)

import importlib.util
import json
import shutil
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from spendgate.core.catalog import ModelNotPriced, parse

REPO = Path(__file__).resolve().parents[2]
DATA = REPO / "tests" / "data" / "aws_pricelist"
FM, AB = "AmazonBedrockFoundationModels", "AmazonBedrock"
TODAY = "2026-11-26"
P = "USE1-MP:USE1_"  # a Region prefix of the FoundationModels usage types
S, G = "standard", "global"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "bedrock_prices", REPO / "scripts/bedrock_prices.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["bedrock_prices"] = module
    spec.loader.exec_module(module)
    return module


bp = load_script()


def table() -> Any:
    return bp.load_table(DATA / "models.yaml")


def entries(directory: Path = DATA) -> dict[str, list[dict[str, Any]]]:
    block, _ = bp.generate(directory, table(), TODAY)
    doc = yaml.safe_load("models:\n" + block)
    out: dict[str, list[dict[str, Any]]] = {}
    for e in doc["models"]:
        out.setdefault(e["id"], []).append(e)
    return out


def meters(entry: dict[str, Any]) -> dict[str, Decimal]:
    return {k: Decimal(v) for k, v in entry["meters"].items()}


def copy_data(tmp_path: Path) -> Path:
    shutil.copytree(DATA, tmp_path / "pl")
    return tmp_path / "pl"


def add_product(  # noqa: PLR0913, PLR0917
    directory: Path,
    offer: str,
    region: str,
    attrs: dict[str, str],
    usd: str,
    feature: str | None = "On-demand Inference",  # AWS gives bedrock-mantle rows none
) -> None:
    """One more product with one on-demand price in a copied Region file."""
    path = directory / offer / f"{region}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    sku = "TESTSKU" + str(len(data["products"]))
    attrs = {"regionCode": region} | ({"feature": feature} if feature else {}) | attrs
    data["products"][sku] = {"sku": sku, "attributes": attrs}
    unit = "1M tokens" if offer == FM else "1K tokens"
    data["terms"]["OnDemand"][sku] = {
        f"{sku}.T": {
            "effectiveDate": "2026-11-01T00:00:00Z",
            "priceDimensions": {f"{sku}.T.D": {"unit": unit, "pricePerUnit": {"USD": usd}}},
        }
    }
    path.write_text(json.dumps(data), encoding="utf-8")


# --- usage types -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("offer", "usagetype", "meter", "scope", "long"),
    [
        (FM, P + "input_tokens_standard-Units", "input", S, False),
        (FM, P + "output_tokens_global_standard-Units", "output", G, False),
        (FM, P + "cache_read_tokens_long_ctx_standard-Units", "cached_input", S, True),
        (FM, P + "cached_input_tokens_standard-Units", "cached_input", S, False),
        (FM, P + "cache_write_tokens_standard-Units", "cache_write_5m", S, False),
        (FM, P + "cache_write_tokens_30m_global_standard-Units", "cache_write_30m", G, False),
        (FM, P + "cache_write_tokens_1h_long_ctx_global_standard-Units", "cache_write_1h", G, True),
        (FM, P + "InputTokenCount-Units", "input", S, False),
        (FM, P + "OutputTokenCount_Global-Units", "output", G, False),
        (FM, P + "CacheReadInputTokenCount-Units", "cached_input", S, False),
        (FM, P + "CacheWrite1hInputTokenCount_Global-Units", "cache_write_1h", G, False),
        (AB, "USE1-Llama3-3-70B-input-tokens", "input", S, False),
        (AB, "USE1-Nova2.0Pro-text-output-tokens", "output", S, False),
        (AB, "EUW2-NovaPro-cache-read-input-token-count", "cached_input", S, False),
        (AB, "APE2-Nova2.0Lite-input-tokens-cross-region-global", "input", G, False),
        (AB, "USE1-zai.glm-4.7-output-tokens", "output", S, False),
    ],
)  # fmt: skip
def test_every_usage_type_family_maps_to_its_meter(
    offer: str, usagetype: str, meter: str, scope: str, long: bool
) -> None:
    assert bp.classify(offer, usagetype) == bp.Meter(meter, scope, long)


@pytest.mark.parametrize(
    ("offer", "usagetype", "reason"),
    [
        (FM, P + "input_tokens_ultrafast-Units", "Ultrafast"),
        (FM, P + "InputTokenCount_LatencyOptimized-Units", "latency-optimized"),
        (AB, "USE1-NovaPro-input-tokens-flex", "Flex"),
        (AB, "APE2-Nova2.0Lite-input-tokens-cross-region-global-batch", "batch"),
        (AB, "APE2-NovaPro-cache-write-input-token-count-priority-cross-region-global", "Prio"),
        (AB, "USE1-deepseek.v3.2-mantle-input-tokens-standard", "bedrock-mantle"),
        (AB, "USE1-Nova2.0Omni-input-audio-token-count", "audio"),
        (AB, "USE1-Nova2.0Lite-nova-grounding", "grounding"),
        (AB, "USE1-Llama3-3-70B-input-tokens-custom-model", "custom"),
    ],
)  # fmt: skip
def test_tiers_and_endpoints_the_adapter_never_uses_are_skipped_with_a_reason(
    offer: str, usagetype: str, reason: str
) -> None:
    what = bp.classify(offer, usagetype)
    assert isinstance(what, bp.Skip) and reason in what.reason


MANTLE = "USE1-amazon.ergo-1.0-mantle-"


@pytest.mark.parametrize(
    ("usagetype", "meter", "scope"),
    [
        (MANTLE + "input-tokens-standard", "input", S),
        (MANTLE + "output-tokens-global-standard", "output", G),
        (MANTLE + "cache-read-tokens-standard", "cached_input", S),
        (MANTLE + "cache-write-tokens-30m-global-standard", "cache_write_30m", G),
        (MANTLE + "cache-write-tokens-1h-standard", "cache_write_1h", S),
        (MANTLE + "cache-write-tokens-standard", "cache_write_5m", S),
    ],
)
def test_a_model_billed_at_its_mantle_rows_maps_them_to_its_meters(
    usagetype: str, meter: str, scope: str
) -> None:
    assert bp.classify(AB, usagetype, mantle=True) == bp.Meter(meter, scope, long=False)
    assert isinstance(bp.classify(AB, usagetype), bp.Skip)  # any other model: skipped


@pytest.mark.parametrize(
    ("usagetype", "reason"),
    [
        (MANTLE + "input-tokens-flex", "Flex"),
        (MANTLE + "output-tokens-global-priority", "Priority"),
        (MANTLE + "cache-read-tokens-global-batch", "batch"),
    ],
)
def test_the_mantle_tiers_the_adapter_never_uses_stay_skipped(usagetype: str, reason: str) -> None:
    what = bp.classify(AB, usagetype, mantle=True)
    assert isinstance(what, bp.Skip) and reason in what.reason


@pytest.mark.parametrize(
    "usagetype",
    [MANTLE + "input-tokens-ultrafast", MANTLE + "reasoning-tokens-standard", MANTLE + "x"],
)
def test_an_unknown_mantle_usage_type_is_not_guessed(usagetype: str) -> None:
    assert bp.classify(AB, usagetype, mantle=True) is None


@pytest.mark.parametrize(
    ("offer", "usagetype"),
    [
        (FM, P + "input_tokens_premium-Units"),
        (FM, P + "ReasoningTokenCount-Units"),
        (AB, "USE1-NovaPro-reasoning-tokens"),
    ],
)
def test_an_unknown_usage_type_is_not_guessed(offer: str, usagetype: str) -> None:
    assert bp.classify(offer, usagetype) is None


# --- building entries from the recording ---------------------------------------------------


def test_each_route_gets_its_own_id_and_deployment_type() -> None:
    got = entries()
    assert sorted(got) == [
        "bedrock/amazon.nova-pro-v1:0",
        "bedrock/anthropic.claude-haiku-5-5",
        "bedrock/deepseek.v3.2",
        "bedrock/eu.anthropic.claude-haiku-5-5",
        "bedrock/global.anthropic.claude-haiku-5-5",
        "bedrock/global.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "bedrock/us.anthropic.claude-haiku-5-5",
        "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    ]
    kinds = {i: {e["deployment_type"] for e in es} for i, es in got.items()}
    assert kinds["bedrock/global.anthropic.claude-haiku-5-5"] == {"global"}
    assert kinds["bedrock/eu.anthropic.claude-haiku-5-5"] == {"data_zone"}
    assert kinds["bedrock/deepseek.v3.2"] == {"regional"}
    for es in got.values():
        assert all(e["verified"] is True and e["checked_on"] == TODAY for e in es)
        assert all(e["source_url"] == "https://aws.amazon.com/bedrock/pricing/" for e in es)
        assert all(e["effective_from"] == "2026-11-01" for e in es)  # the terms' effectiveDate


def test_geographic_and_global_profiles_carry_the_standard_and_global_prices() -> None:
    got = entries()
    (world,) = got["bedrock/global.anthropic.claude-haiku-5-5"]
    (eu,) = got["bedrock/eu.anthropic.claude-haiku-5-5"]
    assert "regions" not in world and "regions" not in eu  # one price in all source Regions
    assert meters(world) == {
        "input_per_mtok": Decimal("0.1"),
        "cached_input_per_mtok": Decimal("0.01"),
        "cache_write_per_mtok": Decimal("0.2"),  # the 1h price, not the 5m one (0.125)
        "output_per_mtok": Decimal("0.5"),
    }
    assert {k: v / Decimal("1.1") for k, v in meters(eu).items()} == meters(world)


def test_older_camel_case_usage_types_price_the_same_routes() -> None:
    got = entries()
    (us,) = got["bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0"]
    assert meters(us) == {
        "input_per_mtok": Decimal("3.3"),
        "cached_input_per_mtok": Decimal("0.33"),
        "cache_write_per_mtok": Decimal("6.6"),
        "output_per_mtok": Decimal("16.5"),
    }
    assert us["deprecation_date"] == "2027-04-08"


def test_long_context_rows_become_the_entry_rule_with_the_documented_threshold() -> None:
    for entry_id in (
        "bedrock/us.anthropic.claude-haiku-5-5",
        "bedrock/global.anthropic.claude-haiku-5-5",
    ):
        (entry,) = entries()[entry_id]
        assert entry["long_context"] == {
            "threshold_input_tokens": 100000,
            "input_multiplier": "5",
            "output_multiplier": "5",
        }
    (sonnet,) = entries()["bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0"]
    assert "long_context" not in sonnet  # no long-context rows, no rule


def test_long_context_rows_without_a_documented_threshold_are_refused(tmp_path: Path) -> None:
    models = yaml.safe_load((DATA / "models.yaml").read_text(encoding="utf-8"))
    del models["models"][0]["long_context"]
    (tmp_path / "m.yaml").write_text(yaml.safe_dump(models), encoding="utf-8")
    with pytest.raises(bp.InputError, match="no documented threshold"):
        bp.generate(DATA, bp.load_table(tmp_path / "m.yaml"), TODAY)


def test_prices_that_differ_by_region_get_one_region_scoped_entry_each() -> None:
    deepseek = entries()["bedrock/deepseek.v3.2"]
    by_regions = {tuple(e["regions"]): meters(e) for e in deepseek}
    assert by_regions == {
        ("eu-west-2",): {"input_per_mtok": Decimal("0.961"), "output_per_mtok": Decimal("2.8675")},
        ("us-east-1",): {"input_per_mtok": Decimal("0.62"), "output_per_mtok": Decimal("1.85")},
    }
    # eu-west-1 is in the table but has no price: no entry covers it, the note says so.
    assert all("eu-west-1: refused there" in e["note"] for e in deepseek)


def test_the_generated_block_loads_and_resolves_per_region() -> None:
    block, _ = bp.generate(DATA, table(), TODAY)
    doc = {"catalog_version": 1, "models": yaml.safe_load("models:\n" + block)["models"]}
    catalog = parse([doc], "0" * 64, ledger_currency="USD")
    now = 1_795_651_200_000  # 2026-11-26
    us = catalog.lookup("bedrock", "deepseek.v3.2", now, "us-east-1")
    assert us.meters.input_per_mtok == Decimal("0.62")
    assert catalog.lookup("bedrock", "deepseek.v3.2", now, "eu-west-2").meters.input_per_mtok == (
        Decimal("0.961")
    )
    with pytest.raises(ModelNotPriced):
        catalog.lookup("bedrock", "deepseek.v3.2", now, "eu-west-1")


def test_a_free_cache_write_gets_no_meter_so_it_bills_at_the_input_price() -> None:
    nova = {tuple(e.get("regions", [])): e for e in entries()["bedrock/amazon.nova-pro-v1:0"]}
    us_east = nova[("us-east-1",)]
    assert "cache_write_per_mtok" not in us_east["meters"]
    assert "cache writes at 0" in us_east["note"]
    assert meters(us_east)["input_per_mtok"] == Decimal("0.8")  # per 1K tokens x 1000


def test_a_zero_price_on_any_other_meter_is_refused(tmp_path: Path) -> None:
    pl = copy_data(tmp_path)
    attrs = {"provider": "", "model": "Nova Pro", "usagetype": "USE1-NovaPro-output-tokens"}
    add_product(pl, AB, "us-east-1", attrs, "0")
    with pytest.raises(bp.InputError, match=r"not positive|two different"):
        bp.generate(pl, table(), TODAY)


ERGO_ROWS = {  # usage-type suffix -> price per 1K tokens, as AWS lists them (2026-12-01)
    "input-tokens-standard": "0.0011",
    "output-tokens-standard": "0.0033",
    "cache-read-tokens-standard": "0.000033",
    "cache-write-tokens-30m-standard": "0.001375",
    "input-tokens-global-standard": "0.001",
    "output-tokens-global-standard": "0.003",
    "cache-read-tokens-global-standard": "0.00003",
    "cache-write-tokens-30m-global-standard": "0.00125",
    "input-tokens-flex": "0.0011",
    "output-tokens-global-batch": "0.003",
}


def with_ergo(tmp_path: Path, mantle_prices: str | None) -> tuple[Path, Any]:
    """The recording plus Ergo's bedrock-mantle rows, and a table that maps Ergo."""
    pl = copy_data(tmp_path)
    for suffix, usd in ERGO_ROWS.items():
        usagetype = f"USE1-amazon.ergo-1.0-mantle-{suffix}"
        attrs = {"provider": "Amazon", "model": "Amazon Ergo 1.0", "usagetype": usagetype}
        add_product(pl, AB, "us-east-1", attrs, usd, feature=None)
    models = yaml.safe_load((DATA / "models.yaml").read_text(encoding="utf-8"))
    spec: dict[str, Any] = {
        "id": "amazon.ergo-1.0",
        "price": [AB, "Amazon", "Amazon Ergo 1.0"],
        "card": "amazon-ergo-1-0",
        "geo": {"us": ["us-east-1"]},
        "global": ["us-east-1"],
        "limits": {"max_output_tokens": 131072, "context_window": 1000000},
    }
    if mantle_prices is not None:
        spec["mantle_prices"] = mantle_prices
    models["models"].append(spec)
    (tmp_path / "m.yaml").write_text(yaml.safe_dump(models), encoding="utf-8")
    return pl, bp.load_table(tmp_path / "m.yaml")


def test_a_model_the_card_bills_at_its_mantle_rows_gets_those_prices(tmp_path: Path) -> None:
    pl, mapped = with_ergo(tmp_path, "The card bills bedrock-runtime at these rates.")
    block, _ = bp.generate(pl, mapped, TODAY)
    written = yaml.safe_load("models:\n" + block)["models"]
    got = {e["id"]: e for e in written if "ergo" in e["id"]}
    assert sorted(got) == ["bedrock/global.amazon.ergo-1.0", "bedrock/us.amazon.ergo-1.0"]
    world, us = got["bedrock/global.amazon.ergo-1.0"], got["bedrock/us.amazon.ergo-1.0"]
    assert meters(world) == {
        "input_per_mtok": Decimal("1"),
        "cached_input_per_mtok": Decimal("0.03"),
        "cache_write_per_mtok": Decimal("1.25"),
        "output_per_mtok": Decimal("3"),
    }
    assert meters(us) == {
        "input_per_mtok": Decimal("1.1"),
        "cached_input_per_mtok": Decimal("0.033"),
        "cache_write_per_mtok": Decimal("1.375"),
        "output_per_mtok": Decimal("3.3"),
    }
    for entry in (world, us):
        assert entry["effective_from"] == "2026-11-01"  # the terms' effectiveDate
        assert "bedrock-mantle" in entry["note"]
        assert "The card bills bedrock-runtime at these rates." in entry["note"]
    # Every other model still reads only its bedrock-runtime rows: the same entries as before.
    plain = yaml.safe_load("models:\n" + bp.generate(DATA, table(), TODAY)[0])["models"]
    assert [e for e in written if "ergo" not in e["id"]] == plain


def test_mantle_rows_of_a_model_without_the_marker_are_not_read(tmp_path: Path) -> None:
    pl, mapped = with_ergo(tmp_path, None)
    with pytest.raises(bp.InputError, match="has no price"):
        bp.generate(pl, mapped, TODAY)


def test_a_bedrock_runtime_price_that_disagrees_with_the_mantle_row_is_refused(
    tmp_path: Path,
) -> None:
    pl, mapped = with_ergo(tmp_path, "The card bills bedrock-runtime at these rates.")
    attrs = {"provider": "Amazon", "model": "Amazon Ergo 1.0"}
    add_product(pl, AB, "us-east-1", attrs | {"usagetype": "USE1-ergo-input-tokens"}, "0.0012")
    with pytest.raises(bp.InputError, match="two different input prices"):
        bp.generate(pl, mapped, TODAY)


def test_the_mantle_marker_must_give_its_reason(tmp_path: Path) -> None:
    with pytest.raises(bp.InputError, match="mantle_prices"):
        with_ergo(tmp_path, "")


# --- failing loudly --------------------------------------------------------------------------


def test_an_unknown_usage_type_of_a_mapped_model_is_refused(tmp_path: Path) -> None:
    pl = copy_data(tmp_path)
    attrs = {
        "provider": "DeepSeek",
        "model": "DeepSeek v3.2",
        "usagetype": "USE1-deepseek.v3.2-thinking-tokens",
    }
    add_product(pl, AB, "us-east-1", attrs, "0.001")
    with pytest.raises(bp.InputError, match="cannot map usage type"):
        bp.generate(pl, table(), TODAY)


@pytest.mark.parametrize("products", [None, {}, []])
def test_a_region_file_without_products_is_refused_not_read_as_no_prices(
    tmp_path: Path, products: Any
) -> None:
    """A cut-short download would otherwise drop every price of that Region from the block."""
    pl = copy_data(tmp_path)
    path = pl / AB / "eu-west-2.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if products is None:
        del data["products"]
    else:
        data["products"] = products
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(bp.InputError, match=r"AmazonBedrock/eu-west-2\.json.*no products"):
        bp.generate(pl, table(), TODAY)
    catalog = tmp_path / "prices.yaml"
    shutil.copy(DATA / "catalog.yaml", catalog)
    assert run("--write", "--today", TODAY, catalog=catalog) == 0
    before = catalog.read_bytes()
    args = ["--from-dir", str(pl), "--models", str(DATA / "models.yaml")]
    args += ["--catalog", str(catalog)]
    assert bp.main([*args, "--check"]) == bp.EXIT_INPUT
    assert bp.main([*args, "--write"]) == bp.EXIT_INPUT
    assert catalog.read_bytes() == before


def test_a_model_in_neither_list_of_the_table_is_refused(tmp_path: Path) -> None:
    pl = copy_data(tmp_path)
    attrs = {"provider": "Acme", "model": "Acme 1", "usagetype": "USE1-Acme1-input-tokens"}
    add_product(pl, AB, "us-east-1", attrs, "0.001")
    with pytest.raises(bp.InputError, match="unmapped model"):
        bp.generate(pl, table(), TODAY)


def test_skipped_models_and_non_model_rows_are_counted_not_priced(tmp_path: Path) -> None:
    pl = copy_data(tmp_path)
    add_product(
        pl, AB, "us-east-1", {"provider": "Cohere", "model": "Embed v4", "usagetype": "USE1-x"}, "1"
    )
    add_product(pl, AB, "us-east-1", {"usagetype": "USE1-Guardrail-TopicPolicyUnitsConsumed"}, "1")
    block, report = bp.generate(pl, table(), TODAY)
    assert "Embeddings, not chat" in report and "Guardrails" in report
    assert block == bp.generate(DATA, table(), TODAY)[0]
    add_product(pl, AB, "us-east-1", {"usagetype": "USE1-SomethingNew-Units"}, "1")
    with pytest.raises(bp.InputError, match="names no model"):
        bp.generate(pl, table(), TODAY)


def test_a_model_of_the_table_without_any_price_is_refused(tmp_path: Path) -> None:
    models = yaml.safe_load((DATA / "models.yaml").read_text(encoding="utf-8"))
    models["models"][2]["price"] = [AB, "DeepSeek", "DeepSeek v9"]
    models["skip"].append({"price": [AB, "DeepSeek", "DeepSeek v3.2"], "reason": "test"})
    (tmp_path / "m.yaml").write_text(yaml.safe_dump(models), encoding="utf-8")
    with pytest.raises(bp.InputError, match="has no price"):
        bp.generate(DATA, bp.load_table(tmp_path / "m.yaml"), TODAY)


def test_a_model_without_a_documented_output_limit_is_refused(tmp_path: Path) -> None:
    models = yaml.safe_load((DATA / "models.yaml").read_text(encoding="utf-8"))
    del models["models"][2]["limits"]["max_output_tokens"]
    (tmp_path / "m.yaml").write_text(yaml.safe_dump(models), encoding="utf-8")
    with pytest.raises(bp.InputError, match="max_output_tokens is required"):
        bp.load_table(tmp_path / "m.yaml")


# --- determinism, --write and --check ------------------------------------------------------


def test_the_output_is_deterministic_whatever_the_order_of_the_files(tmp_path: Path) -> None:
    pl = copy_data(tmp_path)
    for path in pl.glob("*/*-*-*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        data["products"] = dict(reversed(list(data["products"].items())))
        path.write_text(json.dumps(data), encoding="utf-8")
    assert bp.generate(pl, table(), TODAY)[0] == bp.generate(DATA, table(), TODAY)[0]


def run(*args: str, catalog: Path) -> int:
    common = ["--from-dir", str(DATA), "--models", str(DATA / "models.yaml")]
    return int(bp.main([*common, "--catalog", str(catalog), *args]))


def test_write_fills_the_block_and_check_detects_drift(tmp_path: Path) -> None:
    catalog = tmp_path / "prices.yaml"
    shutil.copy(DATA / "catalog.yaml", catalog)
    assert run("--check", catalog=catalog) == bp.EXIT_DRIFT  # the block is empty
    assert run("--write", "--today", TODAY, catalog=catalog) == 0
    text = catalog.read_text(encoding="utf-8")
    assert text.startswith((DATA / "catalog.yaml").read_text(encoding="utf-8").split(bp.BEGIN)[0])
    assert "# Hand-written comments above the block stay." in text
    parse([yaml.safe_load(text)], "0" * 64, ledger_currency="USD")
    assert run("--check", catalog=catalog) == 0
    assert run("--check", "--today", "2027-01-01", catalog=catalog) == 0  # the day is not drift
    catalog.write_text(text.replace('"0.961"', '"0.96"'), encoding="utf-8")
    assert run("--check", catalog=catalog) == bp.EXIT_DRIFT


def generated_dates(catalog: Path) -> dict[tuple[str, str], str]:
    _, block, _ = bp.split_catalog(catalog.read_text(encoding="utf-8"))
    return {
        (e["id"], str(e.get("regions"))): e["effective_from"]
        for e in yaml.safe_load("models:\n" + block)["models"]
    }


def test_prices_aws_redates_unchanged_keep_their_bundled_dates(tmp_path: Path) -> None:
    catalog = tmp_path / "prices.yaml"
    shutil.copy(DATA / "catalog.yaml", catalog)
    assert run("--write", "--today", TODAY, catalog=catalog) == 0
    bundled = generated_dates(catalog)
    pl = copy_data(tmp_path)
    for path in pl.glob("*/*-*-*.json"):
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z"), "utf-8")
    redated = ["--from-dir", str(pl), "--models", str(DATA / "models.yaml")]
    redated += ["--catalog", str(catalog)]
    assert bp.main([*redated, "--check"]) == 0  # nothing to propose
    region = pl / AB / "eu-west-2.json"
    region.write_text(region.read_text("utf-8").replace('"0.0009610000"', '"0.00099"'), "utf-8")
    assert bp.main([*redated, "--write"]) == 0
    changed = {k: v for k, v in generated_dates(catalog).items() if bundled.get(k) != v}
    assert changed and set(changed.values()) == {"2026-12-01"}
    assert all("deepseek" in i for i, _ in changed)  # the new price only


NOV_1, DEC_2 = 1_793_491_200_000, 1_796_169_600_000  # ms, 2026-11-01 and 2026-12-02


@pytest.mark.parametrize(
    ("aws_day", "new_day"),
    [("2026-12-01", "2026-12-01"), ("2026-11-01", "2026-11-02")],  # dated as the old one: next day
)
def test_a_price_change_keeps_the_old_entry_and_adds_a_dated_one(
    tmp_path: Path, aws_day: str, new_day: str
) -> None:
    catalog = tmp_path / "prices.yaml"
    shutil.copy(DATA / "catalog.yaml", catalog)
    assert run("--write", "--today", TODAY, catalog=catalog) == 0
    _, bundled, _ = bp.split_catalog(catalog.read_text(encoding="utf-8"))
    pl = copy_data(tmp_path)
    for path in pl.glob("*/*-*-*.json"):
        text = path.read_text(encoding="utf-8").replace("2026-11-01T", f"{aws_day}T")
        path.write_text(text.replace('"0.0009610000"', '"0.00099"'), "utf-8")
    again = [
        "--from-dir",
        str(pl),
        "--models",
        str(DATA / "models.yaml"),
        "--catalog",
        str(catalog),
    ]
    assert bp.main([*again, "--write", "--today", "2026-12-02"]) == 0
    written = catalog.read_text(encoding="utf-8")
    _, block, _ = bp.split_catalog(written)
    old = [e for e in bundled.split("  - id: ") if "eu-west-2" in e and "0.961" in e]
    assert len(old) == 1 and old[0] in block  # the old entry, unchanged (checked_on too)
    deepseek = [e for e in yaml.safe_load("models:\n" + block)["models"] if "deepseek" in e["id"]]
    assert sorted((e["effective_from"], e["meters"]["input_per_mtok"]) for e in deepseek) == [
        ("2026-11-01", "0.62"),
        ("2026-11-01", "0.961"),
        (new_day, "0.99"),
    ]
    prices = parse([yaml.safe_load(written)], "0" * 64, ledger_currency="USD")
    in_eu = [prices.lookup("bedrock", "deepseek.v3.2", t, "eu-west-2") for t in (NOV_1, DEC_2)]
    assert [e.meters.input_per_mtok for e in in_eu] == [Decimal("0.961"), Decimal("0.99")]
    assert in_eu[0].price_id == "bedrock/deepseek.v3.2@2026-11-01"
    assert prices.lookup(
        "bedrock", "deepseek.v3.2", DEC_2, "us-east-1"
    ).effective_from.isoformat() == (
        "2026-11-01"  # an unchanged price keeps its date
    )
    assert bp.main([*again, "--check"]) == 0  # a second run proposes nothing
    assert bp.main([*again, "--write", "--today", "2026-12-02"]) == 0
    assert catalog.read_text(encoding="utf-8") == written


@pytest.mark.parametrize("change", ["made equal", "split"])
def test_a_price_moving_between_one_and_several_entries_keeps_each_region_its_history(
    tmp_path: Path, change: str
) -> None:
    """One entry without `regions` while every Region has one price, one per price otherwise."""
    pl, models, catalog = copy_data(tmp_path), tmp_path / "models.yaml", tmp_path / "prices.yaml"
    shutil.copy(DATA / "catalog.yaml", catalog)
    table = (DATA / "models.yaml").read_text(encoding="utf-8")
    models.write_text(table.replace("[eu-west-1, eu-west-2, us-east-1]", "[eu-west-2, us-east-1]"))
    args = ["--from-dir", str(pl), "--models", str(models), "--catalog", str(catalog)]
    london = pl / AB / "eu-west-2.json"
    own = london.read_text("utf-8")
    equal = own.replace('"0.0009610000"', '"0.0006200000"')
    equal = equal.replace('"0.0028675000"', '"0.0018500000"')  # us-east-1's prices
    first, then = (equal, own) if change == "split" else (own, equal)
    london.write_text(first, "utf-8")
    assert bp.main([*args, "--write", "--today", TODAY]) == 0
    block = yaml.safe_load("models:\n" + bp.split_catalog(catalog.read_text("utf-8"))[1])
    shapes = [e.get("regions") for e in block["models"] if e["id"] == "bedrock/deepseek.v3.2"]
    assert shapes == ([None] if change == "split" else [["eu-west-2"], ["us-east-1"]])
    london.write_text(then, "utf-8")
    for path in pl.glob("*/*-*-*.json"):
        text = path.read_text(encoding="utf-8").replace("2026-11-01T", "2026-12-01T")
        path.write_text(text, "utf-8")
    assert bp.main([*args, "--write", "--today", "2026-12-02"]) == 0
    written = catalog.read_text(encoding="utf-8")
    prices = parse([yaml.safe_load(written)], "0" * 64, ledger_currency="USD")

    def deepseek(when: int, region: str) -> Decimal | None:
        return prices.lookup("bedrock", "deepseek.v3.2", when, region).meters.input_per_mtok

    before = "0.62" if change == "split" else "0.961"
    after = "0.961" if change == "split" else "0.62"
    assert [deepseek(NOV_1, r) for r in ("us-east-1", "eu-west-2")] == [
        Decimal("0.62"),
        Decimal(before),
    ]
    assert [deepseek(DEC_2, r) for r in ("us-east-1", "eu-west-2")] == [
        Decimal("0.62"),
        Decimal(after),
    ]
    assert bp.main([*args, "--check"]) == 0  # a second run proposes nothing
    assert bp.main([*args, "--write", "--today", "2026-12-02"]) == 0
    assert catalog.read_text(encoding="utf-8") == written


def test_a_catalog_without_exactly_one_block_is_refused(tmp_path: Path) -> None:
    catalog = tmp_path / "prices.yaml"
    catalog.write_text("models: []\n", encoding="utf-8")
    assert run("--write", catalog=catalog) == bp.EXIT_INPUT


def test_the_bundled_model_table_loads_and_every_model_has_an_output_limit() -> None:
    loaded = bp.load_table(bp.MODELS)
    assert len(loaded.models) > 50
    for spec in loaded.models.values():
        assert spec.limits["max_output_tokens"] > 0
        assert spec.geo or spec.global_sources or spec.in_region or spec.keep_bare, spec.model_id


def test_the_bundled_bedrock_entries_are_all_inside_the_generated_block() -> None:
    text = bp.CATALOG.read_text(encoding="utf-8")
    before, block, after = bp.split_catalog(text)
    assert "id: bedrock/" in block
    assert "id: bedrock/" not in before + after


# --- downloading -----------------------------------------------------------------------------


def fake_get(files: dict[str, bytes]) -> Any:
    def get(url: str) -> bytes:
        return files[url]

    return get


def index(offer: str, version: str = "20261123095841") -> bytes:
    url = f"/offers/v1.0/aws/{offer}/{version}/us-east-1/index.json"
    return json.dumps({"regions": {"us-east-1": {"currentVersionUrl": url}}}).encode()


def test_download_writes_each_offer_index_and_region_file(tmp_path: Path) -> None:
    base = f"https://{bp.HOST}/offers/v1.0/aws"
    files = {}
    for offer in bp.OFFERS:
        files[f"{base}/{offer}/current/region_index.json"] = index(offer)
        files[f"{base}/{offer}/20261123095841/us-east-1/index.json"] = b'{"offerCode": "x"}'
    assert bp.download(tmp_path / "dl", fake_get(files)) == 2
    for offer in bp.OFFERS:
        assert (tmp_path / "dl" / offer / "region_index.json").read_bytes() == index(offer)
        assert (tmp_path / "dl" / offer / "us-east-1.json").exists()


def test_download_refuses_an_unexpected_file_path_and_a_used_directory(tmp_path: Path) -> None:
    base = f"https://{bp.HOST}/offers/v1.0/aws"
    evil = json.dumps({"regions": {"us-east-1": {"currentVersionUrl": "//evil.example/x"}}})
    files = {f"{base}/{bp.OFFERS[0]}/current/region_index.json": evil.encode()}
    with pytest.raises(bp.DownloadError, match="unexpected file path"):
        bp.download(tmp_path / "a", fake_get(files))
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "old.json").write_text("{}", encoding="utf-8")
    with pytest.raises(bp.InputError, match="not empty"):
        bp.download(tmp_path / "b", fake_get(files))


@pytest.mark.parametrize(
    "url",
    [
        "http://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonBedrock/current/region_index.json",
        "https://example.com/offers/v1.0/aws/AmazonBedrock/current/region_index.json",
    ],
)
def test_fetch_refuses_anything_but_https_to_the_price_list_host(url: str) -> None:
    with pytest.raises(bp.DownloadError, match="refusing"):
        bp.fetch(url)


def test_a_redirect_is_refused() -> None:
    handler = bp._NoRedirect()
    with pytest.raises(bp.DownloadError, match="redirect"):
        handler.redirect_request(None, None, 302, "Found", None, "https://example.com/")
