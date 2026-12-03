"""An operator's region-less OpenAI price is never silently ignored on a residency host (ADR-0051).

A route on `<label>.api.openai.com` is priced only by entries that list `<label>`, so a
region-less override in a `catalog.paths` file, which prices the global host, would not apply
there. When that override is at least as new as the regional entry it would compete with (the
price the operator means to be in force), start-up refuses the route instead of booking the
bundled regional price without a word; test_openai_residency_remedy.py follows the remedy.
"""

from pathlib import Path

import pytest

from spendgate.cli import serve
from spendgate.cli.client import EXIT_CONFIG
from spendgate.config import ConfigError, check_config, load
from spendgate.core.cost import actual_cost
from spendgate.core.money import Money
from tests.unit.test_config import ENV
from tests.unit.test_openai_residency import EXTRA, NOW_MS, USAGE, write

EU = 'base_url: "https://eu.api.openai.com/v1"'


def luna(day: str, regions: str = "") -> str:
    """gpt-6-luna at twice the bundled price (0.20 / 1.00 per 1M), from `day`."""
    scope = f", regions: [{regions}]" if regions else ""
    return (
        f'  - {{id: openai/gpt-6-luna, mode: responses, currency: USD, effective_from: "{day}"'
        f'{scope}, source_url: "https://example.com/p", verified: true,'
        " limits: {max_output_tokens: 128000},"
        ' meters: {input_per_mtok: "0.2", output_per_mtok: "1"}}\n'
    )


def with_override(tmp_path: Path, *entries: str, deployment: str = EU) -> Path:
    path = write(tmp_path, deployment)
    (tmp_path / "extra.yaml").write_text(EXTRA + "".join(entries), encoding="utf-8")
    return path


def test_m45_a_newer_region_less_override_is_refused_on_a_residency_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # T-CAT-07: the bundled regional entry is from 2026-11-13; the override from 2026-11-20.
    path = with_override(tmp_path, luna("2026-11-20"))
    for now in (NOW_MS, None):  # with a clock, and date-independent
        with pytest.raises(ConfigError) as info:
            load(path, env=ENV, now_ms=now)
        message = str(info.value)
        assert "models.m.catalog_id" in message
        assert "openai/gpt-6-luna@2026-11-20" in message and "region eu" in message
        assert "openai/gpt-6-luna@2026-11-13~eu" in message
        assert "--regions eu" in message
    assert not check_config(path, env=ENV, now_ms=NOW_MS).ok
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    assert serve.run_check_config(str(path)) == EXIT_CONFIG == 3
    assert "an entry that lists its region always wins" in capsys.readouterr().err


def test_m45_an_override_of_the_same_date_or_a_later_one_is_refused_too(tmp_path: Path) -> None:
    # The same date replaces the bundled region-less entry; a later one is in force from then.
    for day in ("2026-11-13", "2027-01-01"):
        with pytest.raises(ConfigError, match=f"openai/gpt-6-luna@{day}"):
            load(with_override(tmp_path, luna(day)), env=ENV, now_ms=NOW_MS)


def test_an_override_that_lists_the_region_prices_the_residency_host(tmp_path: Path) -> None:
    path = with_override(tmp_path, luna("2026-11-20"), luna("2026-11-20", regions="eu"))
    settings = load(path, env=ENV, now_ms=NOW_MS)
    entry = settings.routes["m"].price(settings.catalog, NOW_MS)
    assert entry.price_id_in("eu") == "openai/gpt-6-luna@2026-11-20~eu"
    assert actual_cost(entry, USAGE) == Money.from_amount("0.14", "USD")


def test_an_override_the_global_host_never_takes_either_is_not_refused(tmp_path: Path) -> None:
    # Older than the bundled region-less entry of 2026-11-13: in force on no date this checks.
    settings = load(with_override(tmp_path, luna("2026-11-01")), env=ENV, now_ms=NOW_MS)
    assert settings.routes["m"].price(settings.catalog, NOW_MS).price_id_in("eu").endswith("~eu")


def test_a_region_less_override_still_prices_the_global_host(tmp_path: Path) -> None:
    path = with_override(
        tmp_path, luna("2026-11-20"), deployment='base_url: "https://api.openai.com"'
    )
    settings = load(path, env=ENV, now_ms=NOW_MS)
    entry = settings.routes["m"].price(settings.catalog, NOW_MS)
    assert entry.price_id_in(None) == "openai/gpt-6-luna@2026-11-20"


def test_a_gemini_api_override_does_not_stop_a_vertex_route(tmp_path: Path) -> None:
    # A Vertex route skips region-less (Gemini API) entries on purpose (ADR-0034): an operator's
    # newer Gemini API price is not a price meant for it, so the OpenAI check leaves it alone.
    gemini = (
        '  - {id: google/gemini-4-carbon, mode: chat, currency: USD, effective_from: "2026-11-27",'
        ' source_url: "https://example.com/p", verified: true, limits: {max_output_tokens: 10},'
        ' meters: {input_per_mtok: "9", output_per_mtok: "9"}}\n'
    )
    (tmp_path / "extra.yaml").write_text(EXTRA + gemini, encoding="utf-8")
    path = tmp_path / "spendgate.yaml"
    path.write_text(
        'server: {listen: 127.0.0.1:8080, key_pepper: "env:SPENDGATE_KEY_PEPPER"}\n'
        "ledger: {currency: USD, backend: {kind: sqlite, path: ./l.db}}\n"
        "catalog: {paths: [extra.yaml]}\n"
        "models:\n  m: {catalog_id: google/gemini-4-carbon, deployments: [{provider: google,"
        ' base_url: "https://vertex.example.test", auth: bearer_token, credential: adc,'
        " region: us}]}\n",
        encoding="utf-8",
    )
    settings = load(path, env=ENV, now_ms=NOW_MS)
    entry = settings.routes["m"].price(settings.catalog, NOW_MS)
    assert entry.price_id_in("us") == "google/gemini-4-carbon@2026-11-26~us"
