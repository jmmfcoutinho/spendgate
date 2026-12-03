"""The refusal of a skipped OpenAI override prints a remedy that books the right price (ADR-0051).

An `openai` deployment with a region (a data residency host, or `region:` on any other host)
takes the entry that lists that region before any region-less one, so an operator's region-less
override never prices it. The refusal says to keep that override for the global host and add a
regional copy with OpenAI's multiplier for the model on that host; doing exactly what it prints
gives a config that loads and books the override's price with the uplift.
"""

import re
import shlex
from datetime import date
from pathlib import Path

import pytest

from spendgate.cli import catalog as catalog_cli
from spendgate.cli.entry import build_parser
from spendgate.config import ConfigError, load
from spendgate.core.cost import actual_cost
from spendgate.core.money import Money
from tests.unit.test_config import ENV
from tests.unit.test_openai_residency import NOW_MS, USAGE
from tests.unit.test_openai_residency_overrides import EU, luna, with_override

TODAY = date(2026, 11, 30)  # the day of NOW_MS
COMMAND = re.compile(r"`(spendgate catalog draft [^`]+)`")


def refusal(path: Path) -> str:
    with pytest.raises(ConfigError) as info:
        load(path, env=ENV, now_ms=NOW_MS)
    return str(info.value)


def follow(message: str, path: Path, out: Path) -> None:
    """Run the printed command with `<file>` as `out`, then list `out` in catalog.paths."""
    (command,) = COMMAND.findall(message)
    argv = shlex.split(command.replace("<file>", shlex.quote(str(out))))[1:]  # no `spendgate`
    assert catalog_cli.run_draft(build_parser().parse_args(argv), today=TODAY) == 0
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("[extra.yaml]", f"[extra.yaml, {out.name}]"), encoding="utf-8")


def cost(path: Path) -> Money:
    settings = load(path, env=ENV, now_ms=NOW_MS)
    return actual_cost(settings.routes["m"].price(settings.catalog, NOW_MS), USAGE)


def test_m45_following_the_printed_remedy_books_the_override_with_the_uplift(
    tmp_path: Path,
) -> None:
    # The override is 0.20 / 1.00 per 1M: 0.14 USD globally, 0.154 with the 10% uplift.
    path = with_override(tmp_path, luna("2026-11-20"))
    message = refusal(path)
    assert "--multiplier 1.1" in message and f"--config {path}" in message
    follow(message, path, tmp_path / "eu.yaml")
    assert cost(path) == Money.from_amount("0.154", "USD")
    assert load(path, env=ENV)  # and without a clock
    plain = with_override(
        tmp_path, luna("2026-11-20"), deployment='base_url: "https://api.openai.com"'
    )
    plain.write_text(
        plain.read_text(encoding="utf-8").replace("[extra.yaml]", "[extra.yaml, eu.yaml]"),
        encoding="utf-8",
    )
    assert cost(plain) == Money.from_amount("0.14", "USD")  # the global host keeps the override


def test_m45_an_exempt_model_is_told_to_copy_at_1(tmp_path: Path) -> None:
    gpt41 = luna("2026-11-27").replace("gpt-6-luna", "gpt-4.1")
    path = with_override(tmp_path, gpt41)
    path.write_text(path.read_text().replace("gpt-6-luna", "gpt-4.1"), encoding="utf-8")
    message = refusal(path)
    assert "--multiplier 1 " in message and "--regions eu" in message
    follow(message, path, tmp_path / "eu.yaml")
    assert cost(path) == Money.from_amount("0.14", "USD")


@pytest.mark.parametrize(
    "deployment",
    [
        'base_url: "https://proxy.example/v1", region: eu',
        'base_url: "https://api.openai.com/v1", region: us',
    ],
)
def test_m45_a_skipped_override_is_refused_for_a_region_on_any_openai_host(
    tmp_path: Path, deployment: str
) -> None:
    path = with_override(tmp_path, luna("2026-11-20"), deployment=deployment)
    message = refusal(path)
    assert "openai/gpt-6-luna@2026-11-20" in message and "--multiplier 1.1" in message
    follow(message, path, tmp_path / "regional.yaml")
    assert cost(path) == Money.from_amount("0.154", "USD")


def test_a_region_no_entry_lists_still_takes_the_override(tmp_path: Path) -> None:
    deployment = 'base_url: "https://proxy.example/v1", region: eastus'
    assert cost(with_override(tmp_path, luna("2026-11-20"), deployment=deployment)) == (
        Money.from_amount("0.14", "USD")
    )


def test_the_refusal_is_unchanged_for_the_residency_host_itself(tmp_path: Path) -> None:
    assert "region eu" in refusal(with_override(tmp_path, luna("2026-11-20"), deployment=EU))
