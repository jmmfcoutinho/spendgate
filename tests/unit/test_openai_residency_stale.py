"""An operator's own regional OpenAI price left behind by a newer region-less one (ADR-0051).

A region may be priced differently on purpose, so start-up does not refuse it; it warns, naming
both entries and the command that adds a regional copy of the newer price. The remedy the
refusal prints, today or for a scheduled price, leaves nothing to warn about. Library mode loads
its config with its clock, as `serve` does, so it refuses what `serve` refuses.
"""

import logging
from pathlib import Path

import pytest

from spendgate.cli import serve
from spendgate.cli.client import EXIT_OK
from spendgate.config import ConfigError, check_config, load
from spendgate.core.cost import actual_cost
from spendgate.core.money import Money
from spendgate.local.factory import make_runtime
from spendgate.local.guard import guard
from spendgate.local.runtime import Runtime
from tests.integration.harness import async_test
from tests.unit.test_config import ENV
from tests.unit.test_openai_residency import EXTRA, NOW_MS, USAGE, write
from tests.unit.test_openai_residency_overrides import luna, with_override
from tests.unit.test_openai_residency_remedy import follow, refusal

RAISED = luna("2026-11-25").replace('"0.2"', '"0.4"').replace('"1"}', '"2"}')


def warnings(path: Path) -> tuple[str, ...]:
    return check_config(path, env=ENV, now_ms=NOW_MS).override_warnings


def stale(tmp_path: Path) -> Path:
    """The remedy was followed on 2026-11-20, then only the region-less price was raised."""
    own_eu = luna("2026-11-20", regions="eu").replace(
        "verified: true,", 'verified: true, price_multiplier: "1.1",'
    )
    return with_override(tmp_path, luna("2026-11-20"), own_eu, RAISED)


def test_m45_an_own_regional_price_older_than_a_raised_global_one_is_warned_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = stale(tmp_path)
    settings = load(path, env=ENV, now_ms=NOW_MS)  # not refused: a region may differ on purpose
    entry = settings.routes["m"].price(settings.catalog, NOW_MS)
    assert actual_cost(entry, USAGE) == Money.from_amount("0.154", "USD")
    (line,) = settings.override_warnings
    assert line.startswith("models.m: ")
    assert "openai/gpt-6-luna@2026-11-25" in line and "openai/gpt-6-luna@2026-11-20~eu" in line
    assert "--regions eu --multiplier 1.1" in line and f"--config {path}" in line
    assert warnings(path) == (line,)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    assert serve.run_check_config(str(path)) == EXIT_OK
    assert f"warning: {line}" in capsys.readouterr().err
    serve.print_start_warnings(settings)
    assert f"warning: {line}" in capsys.readouterr().err


def test_the_warning_prints_openais_multiplier_not_the_own_one(tmp_path: Path) -> None:
    # An own regional copy at x1 (priced so on purpose, or by mistake): the command says x1.1.
    path = with_override(tmp_path, luna("2026-11-20"), luna("2026-11-20", regions="eu"), RAISED)
    (line,) = warnings(path)
    assert "--regions eu --multiplier 1.1 " in line


def test_the_warning_names_the_first_date_the_region_falls_behind(tmp_path: Path) -> None:
    # Stale from 2026-11-25 (today's raise) and again from 2027-01-01: today's is the one to fix.
    later = RAISED.replace("2026-11-25", "2027-01-01").replace('"0.4"', '"0.8"')
    path = with_override(tmp_path, luna("2026-11-20", regions="eu"), RAISED, later)
    (line,) = warnings(path)
    assert "your region-less openai/gpt-6-luna@2026-11-25 is newer" in line


@async_test
async def test_library_mode_logs_the_warning_at_start(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = load(stale(tmp_path), env=ENV, now_ms=NOW_MS)
    runtime = Runtime(settings, tmp_path / "l.db", Money.from_amount("5", "USD"))
    with caplog.at_level(logging.WARNING, logger="spendgate.local"):
        await runtime.start()
    await runtime.aclose()
    assert settings.override_warnings[0] in [r.getMessage() for r in caplog.records]


def test_the_printed_remedy_leaves_nothing_to_warn_about(tmp_path: Path) -> None:
    path = with_override(tmp_path, luna("2026-11-20"))
    follow(refusal(path), path, tmp_path / "eu.yaml")
    assert warnings(path) == ()


def test_the_remedy_for_a_scheduled_override_leaves_nothing_to_warn_about(tmp_path: Path) -> None:
    # The draft follows the scheduled price: one regional copy today, one from 2027-01-01.
    path = with_override(tmp_path, luna("2027-01-01"))
    follow(refusal(path), path, tmp_path / "eu.yaml")
    assert check_config(path, env=ENV, now_ms=NOW_MS).ok and warnings(path) == ()
    assert "2027-01-01" in (tmp_path / "eu.yaml").read_text(encoding="utf-8")


def test_library_mode_loads_its_config_with_its_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A scheduled override from 2027-01-01 and an own regional copy only from 2027-02-01: in
    # January the eu route would skip the override. Without a clock that went unseen.
    later_eu = luna("2027-02-01", regions="eu")
    path = with_override(tmp_path, luna("2027-01-01"), later_eu)
    assert load(path, env=ENV)  # the no-clock rule: from the operator's newest entry on
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError, match="openai/gpt-6-luna@2027-01-01"):
        make_runtime(path, tmp_path / "l.db", "5 USD", None, lambda: NOW_MS)
    with pytest.raises(ConfigError, match="openai/gpt-6-luna@2027-01-01"):
        guard("5 USD", config=path, ledger_path=tmp_path / "g.db", now_ms=lambda: NOW_MS)


def test_the_remedy_quotes_a_config_path_with_a_space(tmp_path: Path) -> None:
    home = tmp_path / "my configs"
    home.mkdir()
    path = write(home, 'base_url: "https://eu.api.openai.com/v1"')
    (home / "extra.yaml").write_text(EXTRA + luna("2026-11-20"), encoding="utf-8")
    message = refusal(path)
    assert f"--config '{path}'" in message
    follow(message, path, home / "eu.yaml")
    settings = load(path, env=ENV, now_ms=NOW_MS)
    entry = settings.routes["m"].price(settings.catalog, NOW_MS)
    assert actual_cost(entry, USAGE) == Money.from_amount("0.154", "USD")
