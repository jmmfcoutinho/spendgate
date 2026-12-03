"""An OpenAI data residency host is priced with its published uplift, end to end (ADR-0051).

OpenAI charges 10% more on its regional processing (data residency) hosts for models released on
or after 2026-03-05, and on its FedRAMP host. A deployment whose `base_url` is such a host takes
the host's region, so the hold, the charge and the call row use the bundled regional entry.
"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.fakes import FakeUsage, Script
from tests.integration.harness import MODELS, async_test, open_stack

ROUTES = f"""{MODELS}\
  luna-eu:
    catalog_id: openai/gpt-6-luna
    deployments: [{{provider: openai, base_url: "https://eu.api.openai.com/v1"}}]
  luna:
    catalog_id: openai/gpt-6-luna
    deployments: [{{provider: openai, base_url: "https://api.openai.com/v1"}}]
"""
# 200K input tokens at 0.10 and 100K output tokens at 0.50 per 1M (under the long-context
# threshold): 0.07 USD at the global price.
USAGE = FakeUsage(input_tokens=200_000, output_tokens=100_000)


def price_ids(tmp_path: Path, request_id: str) -> list[str]:
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as db:
        rows = db.execute("SELECT price_id FROM calls WHERE request_id = ?", (request_id,))
        return [r[0] for r in rows.fetchall()]


@async_test
async def test_m45_a_call_through_a_data_residency_host_is_booked_with_the_uplift(
    tmp_path: Path,
) -> None:
    # T-CAT-07
    async with open_stack(tmp_path, models=ROUTES) as s:
        s.fake.enqueue(Script(usage=USAGE))
        regional = await s.chat("luna-eu")
        s.fake.enqueue(Script(usage=USAGE))
        plain = await s.chat("luna")
        await s.pipeline.aclose()
        assert regional.status_code == plain.status_code == 200
        assert regional.headers["x-spendgate-cost"] == "0.077000000 USD"
        assert plain.headers["x-spendgate-cost"] == "0.070000000 USD"
        rid = regional.headers["x-spendgate-request-id"]
        assert price_ids(tmp_path, rid) == ["openai/gpt-6-luna@2026-11-13~eu"]
        regional_hold, plain_hold = (e.hold.nano for e in s.observer.held)
        assert regional_hold * 10 == plain_hold * 11  # the hold carries the uplift too


@pytest.mark.parametrize("dot", [".", chr(0x3002)], ids=["final-dot", "ideographic-dots"])
@async_test
async def test_m28_m45_a_rejected_call_on_a_residency_host_costs_what_it_costs_there(
    tmp_path: Path, dot: str
) -> None:
    """`eu.api.openai.com.`, and the host written with ideographic full stops, are
    `eu.api.openai.com`: the call is priced with its uplift, and a rejected key is OpenAI's own
    401, which costs nothing."""
    host = "eu.api.openai.com." if dot == "." else dot.join(["eu", "api", "openai", "com"])
    routes = f"""{MODELS}\
  luna-eu:
    catalog_id: openai/gpt-6-luna
    deployments: [{{provider: openai, base_url: "https://{host}/v1"}}]
"""
    error = {"error": {"message": "x", "type": "invalid_request_error", "code": "invalid_api_key"}}
    async with open_stack(tmp_path, models=routes) as s:
        s.fake.enqueue(Script(status=401, body=json.dumps(error).encode()))
        answer = await s.chat("luna-eu")
        await s.pipeline.aclose()
        assert s.fake.calls == 1  # a 401 of ours: the client gets a 502
        assert s.observer.held[0].hold.nano > 0
        assert await s.totals() == (0, 0)
        assert price_ids(tmp_path, answer.headers["x-spendgate-request-id"]) == [
            "openai/gpt-6-luna@2026-11-13~eu"
        ]
