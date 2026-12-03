"""OpenAI data residency and FedRAMP hosts are priced with their uplift (ADR-0051).

OpenAI's pricing page (read 2026-12-02): "Regional processing (data residency) endpoints are
charged a 10% uplift for models released on or after March 5, 2026" and "FedRAMP endpoints are
also charged a 10% uplift". The host names are on its data residency guide
(`<region>.api.openai.com`) and its FedRAMP help article (`gov.api.openai.com`).

An `openai` deployment whose `base_url` host is `<label>.api.openai.com` takes `<label>` as its
region, and its route is priced only by an entry that lists that region (as Vertex AI, ADR-0034):
a host the catalog does not price is refused at start, never booked at the global price (M-45).
"""

from pathlib import Path

import pytest

from spendgate.cli import serve
from spendgate.cli.client import EXIT_CONFIG
from spendgate.config import ConfigError, check_config, load
from spendgate.config.settings import residency_region
from spendgate.core.catalog import ModelNotPriced
from spendgate.core.cost import Usage, actual_cost
from spendgate.core.money import Money
from tests.unit.test_config import ENV

NOW_MS = 1_796_000_000_000  # 2026-11-30, after every bundled OpenAI entry
CONFIG = """\
server: {listen: 127.0.0.1:8080, key_pepper: "env:SPENDGATE_KEY_PEPPER"}
ledger: {currency: USD, backend: {kind: sqlite, path: ./l.db}}
providers: {openai: {credential: "env:OPENAI_API_KEY"}}
catalog: {paths: [extra.yaml]}
models:
  m:
    catalog_id: CATALOG_ID
    deployments:
"""
# An id an operator priced for the global host only.
EXTRA = """\
catalog_version: 1
models:
  - {id: openai/own-test, mode: chat, currency: USD, effective_from: "2026-11-01",
     source_url: "https://example.com/p", verified: true, limits: {max_output_tokens: 10},
     meters: {input_per_mtok: "1", output_per_mtok: "1"}}
"""
# Data residency hosts with regional processing, then the storage-only ones; FedRAMP last.
PROCESSING = ("us", "eu", "au", "jp", "in", "ae")
STORAGE_ONLY = ("ca", "gb", "kr", "sg")
RESIDENCY = PROCESSING + STORAGE_ONLY
USAGE = Usage(input_tokens=200_000, output_tokens=100_000)


def write(tmp_path: Path, *deployments: str, catalog_id: str = "openai/gpt-6-luna") -> Path:
    (tmp_path / "extra.yaml").write_text(EXTRA, encoding="utf-8")
    lines = "".join(f"      - {{provider: openai, {d}}}\n" for d in deployments)
    path = tmp_path / "spendgate.yaml"
    path.write_text(CONFIG.replace("CATALOG_ID", catalog_id) + lines, encoding="utf-8")
    return path


def cost(tmp_path: Path, base_url: str, catalog_id: str = "openai/gpt-6-luna") -> Money:
    settings = load(write(tmp_path, f'base_url: "{base_url}"', catalog_id=catalog_id), env=ENV)
    return actual_cost(settings.routes["m"].price(settings.catalog, NOW_MS), USAGE)


def test_m45_a_deployment_on_a_data_residency_host_is_charged_the_uplift(tmp_path: Path) -> None:
    # T-CAT-07: gpt-6-luna is 0.10 / 0.50 per 1M globally, so 0.07 USD; 10% more on every host.
    assert cost(tmp_path, "https://api.openai.com/v1") == Money.from_amount("0.07", "USD")
    for label in (*RESIDENCY, "gov"):
        assert cost(tmp_path, f"https://{label}.api.openai.com/v1") == Money.from_amount(
            "0.077", "USD"
        ), label


def test_m45_a_model_released_before_the_cut_off_is_charged_the_uplift_only_on_fedramp(
    tmp_path: Path,
) -> None:
    # gpt-4.1 is the 2025-04-14 snapshot: 2 / 8 per 1M, so 1.20 USD; FedRAMP has no cut-off.
    for label in RESIDENCY:
        assert cost(tmp_path, f"https://{label}.api.openai.com", "openai/gpt-4.1") == (
            Money.from_amount("1.2", "USD")
        ), label
    assert cost(tmp_path, "https://gov.api.openai.com", "openai/gpt-4.1") == Money.from_amount(
        "1.32", "USD"
    )


def test_m45_the_region_comes_from_the_host_however_the_url_is_written(tmp_path: Path) -> None:
    assert residency_region("openai", "https://EU.API.OpenAI.com.:443/v1/") == "eu"
    assert residency_region("openai", "https://jp.api.openai.com") == "jp"
    assert residency_region("openai", "https://gov.api.openai.com/v1") == "gov"
    assert residency_region("openai", "https://a.b.api.openai.com/v1") == "a.b"
    for plain in ("https://api.openai.com/v1", "https://eu.proxy.example/v1", "http://localhost"):
        assert residency_region("openai", plain) is None, plain
    assert residency_region("openai", "https://eu.api.openai.com.evil.example/v1") is None
    assert residency_region("azure_openai", "https://eu.api.openai.com") is None
    settings = load(write(tmp_path, 'base_url: "https://eu.api.openai.com/v1"'), env=ENV)
    route = settings.routes["m"]
    assert route.listed_only and [d.region for d in route.deployments] == ["eu"]
    assert route.price(settings.catalog, NOW_MS).price_id_in("eu").endswith("~eu")


def test_m45_a_host_the_catalog_does_not_price_is_refused_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A new region OpenAI adds, or any other label: refused, never the global price.
    for host in ("xx.api.openai.com", "a.b.api.openai.com"):
        path = write(tmp_path, f'base_url: "https://{host}/v1"')
        with pytest.raises(ConfigError) as info:
            load(path, env=ENV, now_ms=NOW_MS)
        message = str(info.value)
        assert "models.m.catalog_id" in message and "OpenAI data residency" in message
        assert "never by the global price" in message
        assert check_config(path, env=ENV, now_ms=NOW_MS).unpriced == ("openai/gpt-6-luna",)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    assert serve.run_check_config(str(path)) == EXIT_CONFIG == 3
    assert "region a.b" in capsys.readouterr().err


def test_m45_an_id_priced_only_for_the_global_host_is_refused_on_a_residency_host(
    tmp_path: Path,
) -> None:
    path = write(tmp_path, 'base_url: "https://eu.api.openai.com"', catalog_id="openai/own-test")
    with pytest.raises(ConfigError, match="no entry of it lists one"):
        load(path, env=ENV, now_ms=NOW_MS)
    path = write(tmp_path, 'base_url: "https://api.openai.com"', catalog_id="openai/own-test")
    assert load(path, env=ENV, now_ms=NOW_MS)


def test_m45_a_regional_price_not_yet_in_force_is_refused_at_call_time(tmp_path: Path) -> None:
    settings = load(write(tmp_path, 'base_url: "https://eu.api.openai.com"'), env=ENV)
    with pytest.raises(ModelNotPriced, match="lists the deployment's region"):
        settings.routes["m"].price(settings.catalog, 1_700_000_000_000)  # 2023, before any entry


def test_a_region_that_contradicts_the_host_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as info:
        load(write(tmp_path, 'base_url: "https://eu.api.openai.com", region: us'), env=ENV)
    assert "models.m.deployments.0.region" in str(info.value)
    assert "must be eu (the region of its base_url host) or unset" in str(info.value)
    agreed = load(write(tmp_path, 'base_url: "https://eu.api.openai.com", region: eu'), env=ENV)
    assert [d.region for d in agreed.routes["m"].deployments] == ["eu"]


def test_m45_a_route_mixing_the_global_and_a_residency_host_is_refused(tmp_path: Path) -> None:
    path = write(
        tmp_path, 'base_url: "https://api.openai.com"', 'base_url: "https://eu.api.openai.com"'
    )
    with pytest.raises(ConfigError, match="a deployment without a region"):
        load(path, env=ENV, now_ms=NOW_MS)


def test_an_env_base_url_is_resolved_before_its_host_is_read(tmp_path: Path) -> None:
    env = ENV | {"OPENAI_BASE": "https://au.api.openai.com/v1"}
    settings = load(write(tmp_path, 'base_url: "env:OPENAI_BASE"'), env=env)
    assert [d.region for d in settings.routes["m"].deployments] == ["au"]


def test_a_region_on_any_other_host_still_picks_its_entry_as_before(tmp_path: Path) -> None:
    # An egress proxy in front of eu.api.openai.com: the operator says where it goes.
    path = write(tmp_path, 'base_url: "https://proxy.example/v1", region: eu')
    settings = load(path, env=ENV)
    route = settings.routes["m"]
    assert not route.listed_only
    assert actual_cost(route.price(settings.catalog, NOW_MS), USAGE) == Money.from_amount(
        "0.077", "USD"
    )


def test_the_route_price_issue_comes_before_its_deployments_own_issues(tmp_path: Path) -> None:
    env = {k: v for k, v in ENV.items() if k != "OPENAI_API_KEY"}
    with pytest.raises(ConfigError) as info:
        load(write(tmp_path, 'base_url: "https://xx.api.openai.com"'), env=env, now_ms=NOW_MS)
    paths = [p for p, _ in info.value.issues]
    assert paths.index("models.m.catalog_id") < paths.index("providers.openai.credential")


def test_a_deployment_that_cannot_be_built_is_still_priced_as_configured(tmp_path: Path) -> None:
    # Its base_url is unknown, so its configured Region and auth place it: a Vertex one in a Region
    # no entry lists is still refused as Vertex (ADR-0034), next to the base_url issue.
    path = tmp_path / "spendgate.yaml"
    path.write_text(
        CONFIG.replace("CATALOG_ID", "google/gemini-4-carbon").replace(
            "catalog: {paths: [extra.yaml]}\n", ""
        )
        + '      - {provider: google, base_url: "env:NO_SUCH_BASE", auth: bearer_token,'
        + " credential: adc, region: us-central1}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as info:
        load(path, env=ENV, now_ms=NOW_MS)
    assert "has no Vertex AI price for region us-central1" in str(info.value)
    assert "models.m.deployments.0.base_url" in [p for p, _ in info.value.issues]


@pytest.mark.parametrize("dot", [chr(0x3002), chr(0xFF0E), chr(0xFF61)])
def test_m45_a_host_written_with_other_dots_is_read_as_the_http_client_sends_it(
    tmp_path: Path, dot: str
) -> None:
    # httpx turns these full stops into "." (IDNA), so the call goes to eu.api.openai.com.
    url = f"https://eu{dot}api{dot}openai{dot}com/v1"
    assert residency_region("openai", url) == "eu"
    assert cost(tmp_path, url) == Money.from_amount("0.077", "USD")
