"""A bundled Region-scoped entry that prices a Region a deployment uses instead of a region-less
override is named in check-config, at `serve` start and in library mode (T-CAT-06).

A Region-scoped entry wins its Regions over every region-less one whatever the dates, so a
region-less override never prices a Region a bundled entry of its id lists. Named while both
windows meet on the check's date or later, for Regions a routed deployment of the id has;
Regions the operator's own files list are left out.
"""

import logging
from pathlib import Path

import pytest

from spendgate.cli import serve
from spendgate.config import check_config, load
from spendgate.config.settings import shadowed_summary
from spendgate.core.catalog import Catalog
from spendgate.core.money import Money
from spendgate.local.runtime import Runtime
from tests.integration.harness import async_test
from tests.unit.test_catalog import build, doc, entry, ms
from tests.unit.test_config import ENV, write

ID = "openai/example"
LIST = {"input_per_mtok": "2", "output_per_mtok": "8"}
OURS = {"input_per_mtok": "5", "output_per_mtok": "20"}
TODAY = ms("2026-12-02")
EU = ["westeurope", "swedencentral"]


def bundled(*scoped: tuple[str, list[str]]) -> dict[str, object]:
    """A region-less bundled entry of 2026-01-01 and Region-scoped ones (date, Regions)."""
    return doc(
        entry(ID, effective_from="2026-01-01", meters=LIST),
        *(entry(ID, effective_from=day, meters=LIST, regions=r) for day, r in scoped),
    )


def ours(*entries: dict[str, object]) -> dict[str, object]:
    return doc(*entries)


def plain(day: str = "2026-10-01") -> dict[str, object]:
    return entry(ID, effective_from=day, meters=OURS)


def scoped(regions: list[str], day: str = "2026-10-01") -> dict[str, object]:
    return entry(ID, effective_from=day, meters=OURS, regions=regions)


def shadowed(catalog: Catalog, now: int | None = TODAY) -> tuple[tuple[str, str, str], ...]:
    return catalog.bundled_regions_over_override(now)


def test_t_cat_06_a_bundled_regional_entry_over_a_region_less_override_is_named() -> None:
    catalog = build(bundled(("2026-01-01", EU)), ours(plain()))
    # The override is newer, but westeurope and swedencentral still take the bundled price.
    assert catalog.lookup("openai", "example", TODAY, "westeurope").meters.input_per_mtok == 2
    assert catalog.lookup("openai", "example", TODAY).meters.input_per_mtok == 5
    assert catalog.bundled_over_override(TODAY) == ()  # not the same Region tier
    assert shadowed(catalog) == (
        (f"{ID}@2026-10-01", f"{ID}@2026-01-01", "swedencentral"),
        (f"{ID}@2026-10-01", f"{ID}@2026-01-01", "westeurope"),
    )
    assert shadowed(catalog, None) == shadowed(catalog)


def test_t_cat_06_regions_the_override_files_also_list_are_not_named() -> None:
    same = build(bundled(("2026-01-01", EU)), ours(plain(), scoped(EU)))
    assert shadowed(same) == ()
    assert same.lookup("openai", "example", TODAY, "westeurope").meters.input_per_mtok == 5
    partly = build(bundled(("2026-01-01", EU)), ours(plain(), scoped(["westeurope"])))
    assert shadowed(partly) == ((f"{ID}@2026-10-01", f"{ID}@2026-01-01", "swedencentral"),)


def test_t_cat_06_a_bundled_regional_entry_whose_window_has_ended_is_not_named() -> None:
    catalog = build(
        bundled(("2026-01-01", ["westeurope"]), ("2026-06-01", ["westeurope"])),
        ours(plain("2026-03-01")),
    )
    assert shadowed(catalog) == ((f"{ID}@2026-03-01", f"{ID}@2026-06-01", "westeurope"),)
    assert shadowed(catalog, ms("2026-05-31")) == (
        (f"{ID}@2026-03-01", f"{ID}@2026-01-01", "westeurope"),
        (f"{ID}@2026-03-01", f"{ID}@2026-06-01", "westeurope"),
    )
    assert shadowed(catalog, None) == shadowed(catalog, ms("2026-05-31"))  # every window


def test_t_cat_06_a_region_less_override_whose_window_has_ended_is_not_named() -> None:
    catalog = build(bundled(("2026-01-01", ["westeurope"])), ours(plain(), plain("2026-11-01")))
    assert shadowed(catalog) == ((f"{ID}@2026-11-01", f"{ID}@2026-01-01", "westeurope"),)
    # A bundled regional entry that ends before the override starts never meets it.
    early = build(
        bundled(("2026-01-01", ["westeurope"]), ("2026-06-01", ["westeurope"])),
        ours(plain("2027-01-01")),
    )
    assert shadowed(early, None) == ((f"{ID}@2027-01-01", f"{ID}@2026-06-01", "westeurope"),)


def test_t_cat_06_ids_without_a_region_less_override_are_not_named() -> None:
    assert shadowed(build(bundled(("2026-01-01", EU)))) == ()
    other = entry("openai/other", meters=OURS)
    assert shadowed(build(bundled(("2026-01-01", EU)), ours(other))) == ()
    assert shadowed(build(bundled(("2026-01-01", EU)), ours(scoped(["eastus"])))) == ()


ROUTED = {ID: {"westeurope", "swedencentral"}}


def test_t_cat_06_the_shadow_warning_names_both_entries_the_regions_and_the_remedy() -> None:
    catalog = build(bundled(("2026-01-01", EU)), ours(plain()))
    line = shadowed_summary(catalog, TODAY, ROUTED)
    assert line == (
        "1 region-less catalog override is not used in Regions your deployments use: a bundled "
        "entry of the same id scoped to them prices them instead, whatever the dates: "
        f"{ID}@2026-10-01 by {ID}@2026-01-01 in swedencentral, westeurope; to keep an override's "
        "price in those Regions, add a copy of it with the same `regions`"
    )
    same = build(bundled(("2026-01-01", EU)), ours(plain(), scoped(EU)))
    assert shadowed_summary(same, TODAY, ROUTED) is None


def test_t_cat_06_only_regions_a_deployment_of_the_id_uses_are_named() -> None:
    catalog = build(bundled(("2026-01-01", EU)), ours(plain()))
    line = shadowed_summary(catalog, TODAY, {ID: {"westeurope", "eastus"}})
    assert line is not None and line.endswith(
        f"{ID}@2026-10-01 by {ID}@2026-01-01 in westeurope; to keep an override's price in "
        "those Regions, add a copy of it with the same `regions`"
    )
    # No route, a route of another id, or deployments without a Region: nothing to warn about.
    assert shadowed_summary(catalog, TODAY, {}) is None
    assert shadowed_summary(catalog, TODAY, {"openai/other": {"westeurope"}}) is None
    assert shadowed_summary(catalog, TODAY, {ID: set()}) is None


def test_t_cat_06_the_shadow_warning_names_five_overrides_and_counts_the_rest() -> None:
    ids = [f"openai/m{n}" for n in range(6)]
    theirs = doc(*(entry(i, regions=["eu"]) for i in ids), *(entry(i) for i in ids))
    catalog = build(theirs, doc(*(entry(i, effective_from="2026-10-01") for i in ids)))
    line = shadowed_summary(catalog, TODAY, {i: {"eu"} for i in ids})
    assert line is not None and line.startswith("6 region-less catalog overrides are not used")
    assert line.count("@2026-10-01 by ") == 5 and " and 1 more; to keep" in line


# A bundled Azure data zone id: its 2026-11-01 entries are scoped to Regions, eastus among them.
AZURE = "azure_openai/datazone.gpt-6.2-astra"
CONFIG = """\
server: {{listen: 127.0.0.1:8080, key_pepper: "env:SPENDGATE_KEY_PEPPER"}}
ledger: {{currency: USD, backend: {{kind: sqlite, path: ./l.db}}}}
providers:
  azure_openai: {{base_url: "https://r.example.openai.azure.com",
                  credential: "env:AZURE_OPENAI_API_KEY"}}
catalog: {{paths: [o.yaml]}}
models:
  m: {{catalog_id: {id}, deployments: [{{provider: azure_openai, model: prod{region}}}]}}
"""
AZURE_OVERRIDE = f"""\
catalog_version: 1
models:
  - {{id: {AZURE}, mode: responses, currency: USD, effective_from: "2026-11-15",
     source_url: "https://x.example/p", verified: true,
     meters: {{input_per_mtok: "90", output_per_mtok: "90"}}, limits: {{max_output_tokens: 10}}}}
"""


def configured(tmp_path: Path, region: str | None) -> Path:
    (tmp_path / "o.yaml").write_text(AZURE_OVERRIDE, encoding="utf-8")
    where = f", region: {region}" if region else ""
    return write(tmp_path, CONFIG.format(id=AZURE, region=where))


def test_t_cat_06_the_shadow_warning_reaches_check_config_and_serve(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    path = configured(tmp_path, "eastus")
    report = check_config(path, env=ENV, now_ms=TODAY)
    line = report.shadowed_overrides
    assert report.ok and report.outdated_overrides is None and line is not None
    assert line.startswith("1 region-less catalog override is not used")
    assert f"{AZURE}@2026-11-15 by {AZURE}@2026-11-01 in eastus; to keep" in line
    assert serve.run_check_config(str(path)) == 0
    assert "warning: 1 region-less catalog override is not used" in capsys.readouterr().err
    serve.print_start_warnings(load(path, env=ENV), TODAY)
    assert "warning: 1 region-less catalog override is not used" in capsys.readouterr().err


def test_t_cat_06_a_deployment_without_a_region_gets_no_shadow_warning(tmp_path: Path) -> None:
    report = check_config(configured(tmp_path, None), env=ENV, now_ms=TODAY)
    assert report.ok and report.shadowed_overrides is None


@async_test
async def test_t_cat_06_library_mode_logs_the_shadow_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = load(configured(tmp_path, "eastus"), env=ENV)
    runtime = Runtime(settings, tmp_path / "local.db", Money.from_amount("10", "USD"))
    with caplog.at_level(logging.WARNING, logger="spendgate.local"):
        await runtime.start()
    await runtime.aclose()
    lines = [r.getMessage() for r in caplog.records if "region-less catalog" in r.getMessage()]
    assert len(lines) == 1


def test_t_cat_06_no_shadow_warning_without_an_override(tmp_path: Path) -> None:
    assert check_config(write(tmp_path), env=ENV).shadowed_overrides is None
