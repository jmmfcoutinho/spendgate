"""An override that a later-dated bundled entry supersedes is a warning in check-config, at `serve`
start and in library mode (T-CAT-06)."""

import logging
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from spendgate.cli import serve
from spendgate.config import check_config, load
from spendgate.config.settings import Settings, outdated_summary
from spendgate.core.money import Money
from spendgate.local.runtime import Runtime
from tests.integration.harness import async_test
from tests.unit.test_catalog import build, doc, entry, ms
from tests.unit.test_config import BASE, ENV, write

# The routed model of BASE, dated before its bundled entry and priced above it.
OVERRIDE = """\
catalog_version: 1
models:
  - {{id: openai/gpt-6-luna, mode: responses, currency: USD, effective_from: "{day}",
     source_url: "https://x.example/p", verified: true,
     meters: {{input_per_mtok: "90", output_per_mtok: "90"}}, limits: {{max_output_tokens: 10}}}}
"""


def overridden(tmp_path: Path, day: str = "2026-01-01") -> Path:
    (tmp_path / "o.yaml").write_text(OVERRIDE.format(day=day), encoding="utf-8")
    return write(tmp_path, BASE + "catalog: {paths: [o.yaml]}\n")


def bundled_day(tmp_path: Path) -> str:
    (tmp_path / "bundled").mkdir()
    entries = load(write(tmp_path / "bundled"), env=ENV).catalog.entries()
    return max(e.effective_from for e in entries if e.id == "openai/gpt-6-luna").isoformat()


def test_t_cat_06_check_config_warns_and_stays_ok(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    path = overridden(tmp_path)
    report = check_config(path, env=ENV)
    line = report.outdated_overrides
    assert report.ok and line is not None
    assert line.startswith(
        "1 catalog override entry is superseded by a bundled entry of the same id dated after "
        "it, from that entry's date: openai/gpt-6-luna@2026-01-01 by "
    )
    assert line.endswith(f"openai/gpt-6-luna@{bundled_day(tmp_path)}")
    assert serve.run_check_config(str(path)) == 0
    captured = capsys.readouterr()
    assert "warning: 1 catalog override entry is superseded" in captured.err
    assert "configuration ok" in captured.out


def test_t_cat_06_serve_prints_it_at_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    serve.print_start_warnings(load(overridden(tmp_path), env=ENV))
    assert "warning: 1 catalog override entry is superseded" in capsys.readouterr().err


class _Started(Exception):
    """Stops `_serve` right after its start warnings."""


@async_test
async def test_t_cat_06_serve_judges_the_warning_on_its_own_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`serve` passes the runtime's clock: a window that clock has closed is not named."""
    seen: list[int | None] = []

    def recorded(settings: Settings, now_ms: int | None = None) -> None:
        seen.append(now_ms)
        raise _Started

    monkeypatch.setattr(serve, "print_start_warnings", recorded)
    rt = SimpleNamespace(settings=load(overridden(tmp_path), env=ENV), now=lambda: 1_234)
    with pytest.raises(_Started):
        await serve._serve(rt, bootstrap=False)  # type: ignore[arg-type]
    assert seen == [1_234]


@async_test
async def test_t_cat_06_library_mode_logs_it_once_at_start(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = load(overridden(tmp_path), env=ENV)
    runtime = Runtime(settings, tmp_path / "local.db", Money.from_amount("10", "USD"))
    with caplog.at_level(logging.WARNING, logger="spendgate.local"):
        await runtime.start()
        await runtime.start()  # idempotent: still one warning
    await runtime.aclose()
    lines = [r.getMessage() for r in caplog.records if "override entry" in r.getMessage()]
    assert len(lines) == 1


def test_t_cat_06_no_warning_without_an_outdated_override(tmp_path: Path) -> None:
    assert check_config(write(tmp_path), env=ENV).outdated_overrides is None
    current = overridden(tmp_path, day="2099-01-01")
    assert check_config(current, env=ENV).outdated_overrides is None


def overrides(count: int) -> tuple[dict[str, object], ...]:
    return tuple(entry(f"openai/m{n}", effective_from="2026-01-01") for n in range(count))


@pytest.mark.parametrize(("count", "tail"), [(5, "openai/m4@2026-12-01"), (6, " and 1 more")])
def test_t_cat_06_the_warning_names_five_and_counts_the_rest(count: int, tail: str) -> None:
    ours = overrides(count)
    bundled = doc(*(e | {"effective_from": "2026-12-01"} for e in ours))
    line = outdated_summary(build(bundled, doc(*ours)), ms("2026-12-02"))
    assert line is not None and line.startswith(f"{count} catalog override entries are superseded")
    assert line.endswith(tail) and line.count("@2026-01-01 by ") == 5


def test_t_cat_06_the_warning_counts_overrides_and_lists_every_bundled_entry_of_each() -> None:
    later = [entry("openai/m0", effective_from=day) for day in ("2026-12-01", "2027-03-01")]
    line = outdated_summary(build(doc(*later), doc(*overrides(1))), ms("2026-12-02"))
    assert line is not None and line.startswith("1 catalog override entry is superseded")
    assert line.endswith(": openai/m0@2026-01-01 by openai/m0@2026-12-01 and openai/m0@2027-03-01")


@async_test
async def test_t_cat_06_a_window_ended_before_the_check_date_is_not_warned(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    after = (date.fromisoformat(bundled_day(tmp_path)) + timedelta(days=1)).isoformat()
    (tmp_path / "o.yaml").write_text(
        OVERRIDE.format(day="2026-01-01") + OVERRIDE.format(day=after).split("models:\n")[1],
        encoding="utf-8",
    )
    path = write(tmp_path, BASE + "catalog: {paths: [o.yaml]}\n")
    assert check_config(path, env=ENV).outdated_overrides is not None  # no date: every window
    assert check_config(path, env=ENV, now_ms=ms(after)).outdated_overrides is None
    settings = load(path, env=ENV)
    serve.print_start_warnings(settings, ms(after))
    assert "override entry" not in capsys.readouterr().err
    runtime = Runtime(
        settings, tmp_path / "l.db", Money.from_amount("1", "USD"), now_ms=lambda: ms(after)
    )
    with caplog.at_level(logging.WARNING, logger="spendgate.local"):
        await runtime.start()
    await runtime.aclose()
    assert not [r for r in caplog.records if "override entry" in r.getMessage()]
