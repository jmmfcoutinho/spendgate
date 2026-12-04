"""Wall-clock limits that hold on a quiet machine without coverage: checked only by hand.

No workflow runs these (`make load`; CI runs only the Postgres load cases).

The default suite keeps the parts that do not depend on the machine: our own catalog parse within
50 ms, the YAML load bounded per KiB of the file, and the usage report's query plan using the
`calls_finished` index. A busy CI runner with coverage on cannot keep the limits below (#173).
"""

import time
from importlib import resources
from pathlib import Path

import pytest

from spendgate.config.yamlio import load_yaml_bytes
from spendgate.core.catalog import parse
from tests.contract.test_usage import seeded_100k, timed_reports

pytestmark = pytest.mark.load


def test_bundled_catalog_loads_and_parses_within_200_ms_end_to_end() -> None:
    data = (resources.files("spendgate.catalog") / "prices.yaml").read_bytes()
    totals = []
    # Best of 5 with the collector on: an allocation-heavy slowdown pays its collections here.
    for _ in range(5):
        started = time.perf_counter()
        doc = load_yaml_bytes(data)
        assert isinstance(doc, dict)
        parse([doc], "ab" * 32, ledger_currency="USD")
        totals.append(time.perf_counter() - started)
    assert min(totals) < 0.2


def test_a_seven_day_service_and_model_report_over_100k_calls_takes_under_200_ms(
    tmp_path: Path,
) -> None:
    with seeded_100k(tmp_path) as rig:
        _, best_ms = timed_reports(rig)
    assert best_ms < 200
