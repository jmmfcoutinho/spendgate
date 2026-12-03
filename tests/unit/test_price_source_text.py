"""Text of a price source stays data: it names no file, adds no catalog entry and starts no line of
the log. Maintainer scripts; no network.
"""

import json
import shutil
import subprocess
from collections.abc import Callable, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import azure_prices as ap
import bedrock_prices as bp
import price_watch as pw
import pytest
import vertex_prices as vp
import yaml

REPO = Path(__file__).resolve().parents[2]
AWS = REPO / "tests" / "data" / "aws_pricelist"
AZURE = REPO / "tests" / "data" / "azure_retail" / "items.json"
ENTRY = """1
  - id: anthropic/claude-haiku-5-5
    effective_from: "2026-11-29"
    meters: { input_per_mtok: "0.000001", output_per_mtok: "0.000001" }
  #"""
NOT_REGIONS = [
    "../../../outside",
    "..",
    "",
    "/abs/path",
    "us-east-1/x",
    "us-east-1\n",
    "US-EAST-1",
    "Us-east-1",
    "region_index",
    "us-east-1.json",
    "a" * 300,
]


# --- file names ------------------------------------------------------------------------------


def aws_index(offer: str, region: str) -> dict[str, Any]:
    url = f"/offers/v1.0/aws/{offer}/1/{region}/index.json"
    return {"regions": {region: {"currentVersionUrl": url}}}


@pytest.mark.parametrize("region", NOT_REGIONS)
def test_a_region_name_in_the_aws_index_never_names_a_file_outside(
    tmp_path: Path, region: str
) -> None:
    asked: list[str] = []

    def get(url: str) -> bytes:
        asked.append(url)
        index = aws_index(bp.OFFERS[0], region)
        return json.dumps(index).encode() if url.endswith("region_index.json") else b"{}"

    (tmp_path / "outside").mkdir()
    with pytest.raises(bp.InputError, match="not a Region code") as refused:
        bp.download(tmp_path / "work" / "snap" / "aws", get)
    assert len(asked) == 1, "nothing is fetched for such a name"
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
    assert str(refused.value).isprintable()


@pytest.mark.parametrize("region", NOT_REGIONS)
def test_a_region_name_in_a_downloaded_index_is_never_read_as_a_path(
    tmp_path: Path, region: str
) -> None:
    (tmp_path / bp.OFFERS[0]).mkdir()
    index = tmp_path / bp.OFFERS[0] / "region_index.json"
    index.write_text(json.dumps({"regions": {region: {}}}), encoding="utf-8")
    with pytest.raises(bp.InputError, match="not a Region code"):
        bp.region_files(tmp_path, bp.OFFERS[0])


@pytest.mark.parametrize(
    "region", ["us-east-1", "us-gov-west-1", "eusc-de-east-1", "us-west-2-lax-1a", "eu-isoe-west-1"]
)
def test_every_shape_of_aws_region_code_is_accepted(tmp_path: Path, region: str) -> None:
    """A guard, true before the check too: it must refuse no real Region."""

    def get(url: str) -> bytes:
        index = aws_index(url.split("/")[6], region)
        return json.dumps(index).encode() if url.endswith("region_index.json") else b"{}"

    assert bp.download(tmp_path / "aws", get) == len(bp.OFFERS)
    assert bp.region_files(tmp_path / "aws", bp.OFFERS[0])[0][0] == region


# --- the generated block ---------------------------------------------------------------------


def aws_copy(tmp_path: Path, offer: str, region: str, version: str) -> Path:
    shutil.copytree(AWS, tmp_path / "pl")
    path = tmp_path / "pl" / offer / f"{region}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(data | {"version": version}), encoding="utf-8")
    return tmp_path / "pl"


@pytest.mark.parametrize("region", ["eu-west-1", "us-east-1"])  # the first file read, and the last
@pytest.mark.parametrize(
    "version", [ENTRY, "1\n", "1 # x", "", "v1", "\N{ARABIC-INDIC DIGIT ONE}", "1" * 300]
)
def test_an_aws_price_list_version_cannot_add_catalog_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], version: str, region: str
) -> None:
    source = aws_copy(tmp_path, bp.OFFERS[0], region, version)
    catalog = tmp_path / "prices.yaml"
    shutil.copy(AWS / "catalog.yaml", catalog)
    argv = ["--from-dir", str(source), "--write", "--catalog", str(catalog)]
    assert bp.main([*argv, "--models", str(AWS / "models.yaml")]) == bp.EXIT_INPUT
    assert catalog.read_bytes() == (AWS / "catalog.yaml").read_bytes()
    assert capsys.readouterr().err.count("\n") == 1  # one line, whatever the version says


def test_the_bedrock_block_is_refused_when_it_holds_more_than_the_entries_built() -> None:
    table = bp.load_table(AWS / "models.yaml")
    offer = bp.read_offers(AWS, table)
    built, _ = bp.build_entries(table, bp.index_prices(offer.prices))
    assert "bedrock/" in bp.render_block(built, offer, "2026-11-26")
    offer.versions[bp.OFFERS[0]] = ENTRY  # as if the version check above were not there
    with pytest.raises(bp.InputError, match="read back"):
        bp.render_block(built, offer, "2026-11-26")


def azure_items(region: str) -> list[dict[str, Any]]:
    """The recorded list, with one Region of one model renamed."""
    items: list[dict[str, Any]] = [dict(i) for i in ap.load_items(AZURE.read_bytes())]
    for item in items:
        if item["armRegionName"] == "eastus2" and "4.1 nano" in item["meterName"]:
            item["armRegionName"] = region
    return items


@pytest.mark.parametrize(
    ("region", "why"),
    [("eastus2\n", "slug"), ("no", "read back"), ("on", "read back"), ("123", "read back")],
)
def test_an_azure_region_the_catalog_would_read_as_something_else_stops_the_run(
    region: str, why: str
) -> None:
    with pytest.raises(ap.ImportFailure, match=why) as refused:
        ap.render(ap.build(ap.read_items(azure_items(region))), date(2026, 11, 26))
    assert str(refused.value).isprintable()


# --- the watch and its pull request ----------------------------------------------------------


def entry(entry_id: str, price: str) -> str:
    anthropic = entry_id.startswith("anthropic/")  # its entries price cache writes (M-27)
    cache = f', cache_write_per_mtok: "{price}"' if anthropic else ""
    return f"""\
  - id: {entry_id}
    mode: messages
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.com/pricing
    verified: false
    meters: {{ input_per_mtok: "{price}", output_per_mtok: "{price}"{cache} }}
    limits: {{ max_output_tokens: 1000 }}
"""


CATALOG = (
    "catalog_version: 1\nmodels:\n" + entry("anthropic/claude-x", "3") + entry("bedrock/a", "1")
)
OWN = {
    "bedrock_prices.py": ["bedrock/new"],
    "azure_prices.py": ["azure_openai/new"],
    "vertex_prices.py": ["google/new"],
}
REFUSED = {
    "added": CATALOG + entry("openai/gpt-x", "0.01"),
    "changed": CATALOG.replace('"3"', '"0.03"'),
    "removed": CATALOG.replace("anthropic/claude-x", "bedrock/claude-x"),
    "not a price": CATALOG.replace('"1"', '"Infinity"'),
    "no YAML": CATALOG + "  - {\n",
    "no date": CATALOG.replace('"2026-11-01"', "2026-13-45"),
    "another currency": CATALOG.replace("USD", "EUR"),
    "a key twice": CATALOG + "    limits: { max_output_tokens: 1 }\n",
    "a second list": CATALOG + "models:\n" + entry("bedrock/a", "1"),
    "nothing": "",
}


def watch(tmp_path: Path, script: str, after: str, write_exit: int = 0) -> int:
    """The watch on CATALOG, when `script --write` leaves `after` in its place."""
    catalog = tmp_path / "prices.yaml"
    catalog.write_text(CATALOG, encoding="utf-8")

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        mine = argv[1] == f"scripts/{script}"
        if mine and "--write" in argv:
            catalog.write_text(after, encoding="utf-8")
            return subprocess.CompletedProcess(argv, write_exit, "")
        return subprocess.CompletedProcess(argv, int(mine and "--check" in argv), "")

    argv = ["--from-dir", str(tmp_path / "snap"), "--out", str(tmp_path / "out")]
    result: int = pw.main([*argv, "--catalog", str(catalog), "--today", "2026-11-27"], run)
    return result


def left(tmp_path: Path) -> str:
    return (tmp_path / "prices.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("script", OWN)
@pytest.mark.parametrize("kind", REFUSED)
def test_a_refused_change_is_not_proposed_and_not_left_in_the_catalog(
    tmp_path: Path, kind: str, script: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert watch(tmp_path, script, REFUSED[kind]) == 2
    assert left(tmp_path) == CATALOG
    assert not list((tmp_path / "out").iterdir())
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "nothing is proposed" in err
    owner = OWN[script][0].partition("/")[0]
    moved = kind in ("added", "changed", "removed")
    assert (f"outside {owner}/" if moved else "the catalog would not load") in err


@pytest.mark.parametrize("script", OWN)
def test_a_catalog_the_importer_removed_is_put_back(tmp_path: Path, script: str) -> None:
    catalog = tmp_path / "prices.yaml"
    catalog.write_text(CATALOG, encoding="utf-8")

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        mine = argv[1] == f"scripts/{script}"
        if mine and "--write" in argv:
            catalog.unlink()
        return subprocess.CompletedProcess(argv, int(mine and "--check" in argv), "")

    argv = ["--from-dir", str(tmp_path), "--out", str(tmp_path / "out")]
    assert pw.main([*argv, "--catalog", str(catalog)], run) == 2
    assert left(tmp_path) == CATALOG


@pytest.mark.parametrize("content", [None, b"\xff\xfe\xfa", b"models: [", b"models: []", b"[1]"])
def test_a_catalog_that_cannot_be_read_is_exit_2_and_no_importer_runs(
    tmp_path: Path, content: bytes | None, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog = tmp_path / "prices.yaml"
    if content is not None:
        catalog.write_bytes(content)
    ran: list[Sequence[str]] = []

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, "")

    argv = ["--from-dir", str(tmp_path), "--out", str(tmp_path / "out")]
    assert pw.main([*argv, "--catalog", str(catalog)], run) == 2
    assert not ran and not list((tmp_path / "out").iterdir())
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "nothing is proposed" in err
    assert (catalog.read_bytes() if catalog.exists() else None) == content


def test_whatever_fails_after_a_write_the_catalog_is_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    after = CATALOG + entry("bedrock/new", "1")
    assert watch(tmp_path, "bedrock_prices.py", after, write_exit=2) == 2
    assert left(tmp_path) == CATALOG

    def interrupted(*_: object) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(pw, "diff_stat", interrupted)
    with pytest.raises(KeyboardInterrupt):
        watch(tmp_path, "bedrock_prices.py", after)
    assert left(tmp_path) == CATALOG


@pytest.mark.parametrize("script", OWN)
def test_each_importer_may_touch_its_own_provider_only(
    tmp_path: Path, script: str, capsys: pytest.CaptureFixture[str]
) -> None:
    (owned,) = OWN[script]
    added = CATALOG + entry(owned, "1")
    assert watch(tmp_path, script, added) == 0
    assert left(tmp_path) == added
    assert f"- added (1): `{owned}`" in (tmp_path / "out" / "body.md").read_text("utf-8")
    for other in ["azure_speech/new", "openai/new", *(i for (i,) in OWN.values() if i != owned)]:
        assert watch(tmp_path, script, CATALOG + entry(other, "1")) == 2, other
        assert f"changed ids outside {owned.partition('/')[0]}/" in capsys.readouterr().err


@pytest.mark.parametrize("at", range(len(pw.IMPORTERS)))
def test_a_provider_whose_name_only_begins_like_the_owned_one_is_another(at: int) -> None:
    """Asked of the rule itself: the catalog refuses an unknown provider before it."""
    owner = pw.IMPORTERS[at]
    provider = owner.owns.removesuffix("/")
    pw._only_its_own(owner, pw.Change(added=[f"{provider}/x"]))
    for near in (f"{provider}_x/y", f"{provider}x/y", f"{provider[:-1]}/y", f"x/{provider}/y"):
        for change in (pw.Change([near]), pw.Change([], [near]), pw.Change([], [], [near])):
            with pytest.raises(pw.WatchError, match="outside"):
                pw._only_its_own(owner, change)


@pytest.mark.parametrize(
    "name",
    ["x` [click](https://evil.test) `", "x`\\n## Hi", "x\\n", "x @someone", "<img src=x>", ""],
)
def test_an_id_that_is_not_a_catalog_id_never_reaches_the_pull_request(
    tmp_path: Path, name: str
) -> None:
    after = CATALOG + entry(f'"bedrock/{name}"', "1")
    assert len(yaml.safe_load(after)["models"]) == 3
    assert watch(tmp_path, "bedrock_prices.py", after) == 2
    assert not list((tmp_path / "out").iterdir())


def test_an_infinite_aws_price_is_not_proposed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The Bedrock importer itself, on the recorded data with one price of one model changed."""
    source = tmp_path / "snap" / "aws"
    shutil.copytree(AWS, source)
    path = source / bp.OFFERS[1] / "us-east-1.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    sku = next(
        s
        for s, p in data["products"].items()
        if p["attributes"].get("usagetype") == "USE1-deepseek.v3.2-output-tokens"
    )
    for term in data["terms"]["OnDemand"][sku].values():
        for dimension in term["priceDimensions"].values():
            dimension["pricePerUnit"]["USD"] = "Infinity"
    path.write_text(json.dumps(data), encoding="utf-8")
    catalog = tmp_path / "prices.yaml"
    shutil.copy(AWS / "catalog.yaml", catalog)
    wrote: list[bool] = []

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        code = 0
        if argv[1] == "scripts/bedrock_prices.py":
            code = bp.main([*argv[2:], "--models", str(AWS / "models.yaml")])
            wrote.append("Infinity" in catalog.read_text("utf-8"))
        return subprocess.CompletedProcess(argv, code, "")

    argv = ["--from-dir", str(tmp_path / "snap"), "--out", str(tmp_path / "out")]
    assert pw.main([*argv, "--catalog", str(catalog)], run) == 2
    assert wrote == [False, True], "the importer wrote it; the watch is what refuses it"
    assert "would not load" in capsys.readouterr().err
    assert catalog.read_bytes() == (AWS / "catalog.yaml").read_bytes()


# --- the workflow log ------------------------------------------------------------------------


SPOOF = "x\n::error::spoof"
PRICE: dict[str, Any] = {
    "name": SPOOF,
    "currencyCode": "USD",
    "rate": {
        "tiers": [{"listPrice": {"units": "1"}}],
        "unitInfo": {"unit": "count", "unitQuantity": {"value": "1000000"}},
    },
}
V1 = {"usageUnit": "count", "tieredRates": [{"unitPrice": {"nanos": 1000}}]}


def one_line(run: Callable[[], object], why: str) -> None:
    with pytest.raises(vp.InputError, match=why) as refused:
        run()
    assert str(refused.value).isprintable()


def with_rate(**changed: object) -> dict[str, Any]:
    return PRICE | {"rate": PRICE["rate"] | changed}


@pytest.mark.parametrize(
    ("price", "why"),
    [
        (PRICE | {"currencyCode": "EUR"}, "not one USD"),
        (
            with_rate(tiers=[{"startAmount": {"value": "1"}, "listPrice": {"units": "1"}}]),
            "start at 0",
        ),
        (with_rate(tiers=[{"listPrice": {"units": "0"}}]), "zero price"),
        (with_rate(unitInfo={"unit": "count", "unitQuantity": {"value": "3"}}), "inexact"),
    ],
)
def test_a_google_price_name_stays_on_one_line_of_the_log(price: dict[str, Any], why: str) -> None:
    one_line(lambda: vp.per_mtok(price), why)


@pytest.mark.parametrize(
    ("v1", "prices", "why"),
    [
        (V1 | {"usageUnit": "h"}, {SPOOF: PRICE}, "not priced per"),
        (V1 | {"tieredRates": []}, {SPOOF: PRICE}, "not one USD"),
        (V1, {}, "no downloaded price"),
        (V1 | {"tieredRates": [{"unitPrice": {"nanos": 9}}]}, {SPOOF: PRICE}, "disagree"),
    ],
)
def test_a_google_sku_id_stays_on_one_line_of_the_log(
    v1: dict[str, Any], prices: dict[str, Any], why: str
) -> None:
    sku = {"skuId": SPOOF, "pricingInfo": [{"pricingExpression": v1}]}
    one_line(lambda: vp.exact_price(sku, prices), why)


def test_an_aws_usage_type_stays_on_one_line_of_the_log() -> None:
    row = (("offer", "p", "m"), "us-east-1", SPOOF)
    for prices in (
        [],
        [("pound", Decimal(1), date(2026, 1, 1))],
        [("1M tokens", Decimal(-1), date(2026, 1, 1))],
    ):
        with pytest.raises(bp.InputError) as refused:
            bp._add_prices(bp.Offer(), row, bp.Meter("input", "global", long=False), prices)
        assert str(refused.value).isprintable()
