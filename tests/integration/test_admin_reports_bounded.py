"""T-ADM-18: what a report costs does not grow with the sessions callers open.

A key may open a session with a budget of its own 60 times an hour. `/status` read every one of
them, on the connection the calls wait for.
"""

import asyncio
import contextlib
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from spendgate.cli.runtime import open_runtime
from spendgate.config import load
from spendgate.core.budgets import Period, ScopeKind, period_start
from spendgate.gateway import admin_reports
from spendgate.ledger.engine import LedgerEngine
from spendgate.ledger.sql import Batch, Flow, Row
from spendgate.ledger.sqlite import SqliteLedger
from tests.integration.admin_key_rig import Lab, lab_test
from tests.integration.harness import NOW_MS
from tests.integration.test_bootstrap_secrets import write_config

MOST = 2**63 - 1


class Rows:
    """How many rows the first gateway's ledger is sent by what it reads."""

    def __init__(self, lab: Lab, patch: pytest.MonkeyPatch) -> None:
        assert isinstance(lab.ledger, LedgerEngine)
        self.count, self._run = 0, lab.ledger._run
        patch.setattr(lab.ledger, "_run", self._counted)

    async def _counted[T](
        self, make_flow: Callable[[], Flow[T]], *, write: bool = True, slow: bool = False
    ) -> T:
        return await self._run(lambda: self._copied(make_flow()), write=write, slow=slow)

    def _copied[T](self, flow: Flow[T]) -> Flow[T]:
        with contextlib.closing(flow):
            try:
                step = next(flow)
                while True:
                    rows: list[Row] = yield step
                    self.count += len(rows)
                    if isinstance(step, Batch):
                        self.count += sum(map(len, step.results))
                    step = flow.send(rows)
            except StopIteration as done:
                result: T = done.value
                return result


async def sessions(lab: Lab, first: int, last: int) -> None:
    """Sessions, each with a spent-out budget of its own, as calls leave them behind."""
    for n in range(first, last):
        await lab.session_scope(f"s{n}")
        await lab.sql(
            "INSERT INTO budgets (id, scope_id, period, cap_nano, soft_pct, strict_overrun, "
            "created_at) VALUES (:id, :id, 'none', 5, 80, 1, 1)", id=f"s{n}",
        )  # fmt: skip
        await lab.sql(
            "INSERT INTO budget_periods (budget_id, period_start, spent_nano) VALUES (:id, 0, 5)",
            id=f"s{n}",
        )  # fmt: skip


READS = (
    "/status", "/scopes?limit=5", "/scopes?kind=org", "/scopes/org:acme", "/kill-switches",
    "/scopes/org:acme/budgets", "/keys?limit=5", "/keys?on_session=true&limit=5",
    "/usage?by=key", "/calls?limit=5", "/audit?limit=5",
)  # fmt: skip


@lab_test
async def test_t_adm_18_no_report_reads_more_rows_for_more_sessions(lab: Lab) -> None:
    await lab.virtual_key()
    assert await lab.gateways[0].use(lab.ops.secret) == 200  # its key is cached from here on
    costs = list[dict[str, int]]()
    for first, last in ((0, 20), (20, 60)):
        await sessions(lab, first, last)
        costs.append({})
        for path in READS:
            with pytest.MonkeyPatch.context() as patch:
                read = Rows(lab, patch)
                r = await lab.gateways[0].call(lab.ops.secret, "GET", path)
                assert r.status_code == 200, (path, r.text)
                costs[-1][path] = read.count
    assert {p: n for p, n in costs[1].items() if n > costs[0][p]} == {}


@lab_test
async def test_t_adm_18_a_list_of_keys_reads_one_page_of_them(lab: Lab) -> None:
    made = [(await lab.virtual_key()).record.id for _ in range(12)]
    await lab.ledger.revoke_key(made[3], actor="op", now=NOW_MS)
    await lab.ledger.create_scope(ScopeKind.ORG, "other", None, now=NOW_MS)
    assert await lab.gateways[0].use(lab.ops.secret) == 200
    with pytest.MonkeyPatch.context() as patch:
        read = Rows(lab, patch)
        assert (await lab.gateways[0].call(lab.ops.secret, "GET", "/keys?limit=3")).is_success
        assert read.count == 4  # a page, and one to see whether there is another
    for query, wanted in (
        ("", {*made} - {made[3]}), ("&include_revoked=true", {*made}),
        ("&scope_id=org:acme", {*made} - {made[3]}), ("&on_session=true", set[str]()),
        ("&scope_id=org:other", set[str]()),
    ):  # fmt: skip
        got, cursor = list[str](), ""
        while True:
            url = f"/keys?limit=5{query}{cursor}"
            page = (await lab.gateways[0].call(lab.ops.secret, "GET", url)).json()
            got += [k["id"] for k in page["data"]]
            if page["next_cursor"] is None:
                break
            cursor = f"&cursor={page['next_cursor']}"
        assert len(got) == len(wanted) and set(got) == wanted, query
    pages, cursor = 0, ""
    while True:  # twelve in pages of four: three of them, and no fourth that is empty
        url = f"/keys?include_revoked=true&limit=4{cursor}"
        page = (await lab.gateways[0].call(lab.ops.secret, "GET", url)).json()
        pages += 1
        assert len(page["data"]) == 4
        if page["next_cursor"] is None:
            break
        cursor = f"&cursor={page['next_cursor']}"
    assert pages == 3


async def alerts(lab: Lab) -> tuple[list[tuple[str, str]], bool]:
    status = (await lab.gateways[0].call(lab.ops.secret, "GET", "/status")).json()
    found = [(a["budget_id"], a["kind"]) for a in status["budget_alerts"]]
    assert status["ledger"]["healthy"] is True
    return found, status["budget_alerts_truncated"]


async def budget(  # noqa: PLR0913 - a budget and what its period has spent
    lab: Lab, ident: str, cap: int, spent: int, held: int = 0, *, period: Period = Period.NONE
) -> None:
    org = await lab.ledger.find_scope("org:acme")
    assert org is not None
    await lab.ledger.create_budget(org.id, period, cap, now=NOW_MS, budget_id=ident)
    start = 0 if period is Period.NONE else period_start(period, NOW_MS)
    await lab.sql(
        "INSERT INTO budget_periods (budget_id, period_start, spent_nano, held_nano) "
        "VALUES (:id, :start, :spent, :held)", id=ident, start=start, spent=spent, held=held,
    )  # fmt: skip


@lab_test
async def test_t_adm_18_status_alerts_on_the_same_budgets_as_before(lab: Lab) -> None:
    await lab.virtual_key()
    await sessions(lab, 0, 2)  # their callers' own: no operator waits for these
    for ident, cap, spent, held in (
        ("a-quiet", 1000, 799, 0), ("b-soft", 1000, 700, 100), ("c-exhausted", 1000, 0, 1000),
        ("d-odd", 199, 159, 0), ("e-odd", 199, 160, 0), ("f-zero", 0, 0, 0),
        ("g-most", MOST, MOST, 0), ("h-most", MOST, 1, 0), ("i-granted", 1000, 900, 0),
        ("j-deleted", 1000, 1000, 0), ("k-review", 1000, 1, 0), ("l-both", MOST, MOST, MOST),
    ):  # fmt: skip
        await budget(lab, ident, cap, spent, held)
    await lab.ledger.create_grant(
        "i-granted", amount_nano=1000, valid_from=0, valid_until=NOW_MS + 1, actor="a",
        reason="r", now=NOW_MS,
    )  # fmt: skip
    await lab.ledger.delete_budget("j-deleted", actor="a", now=NOW_MS)
    await lab.sql("UPDATE budgets SET review_required_at = 1 WHERE id = 'k-review'")
    assert period_start(Period.DAY, NOW_MS) != period_start(Period.MONTH, NOW_MS)
    await budget(lab, "m-day", 1000, 800, period=Period.DAY)  # each read in its own period
    await budget(lab, "n-month", 1000, 1000, period=Period.MONTH)
    found, more = await alerts(lab)
    assert found == [
        ("k-review", "overrun_review"), ("b-soft", "soft_threshold"),
        ("c-exhausted", "exhausted"), ("e-odd", "soft_threshold"), ("f-zero", "exhausted"),
        ("g-most", "exhausted"), ("l-both", "exhausted"), ("m-day", "soft_threshold"),
        ("n-month", "exhausted"),
    ]  # fmt: skip
    assert more is False


@lab_test
async def test_t_adm_18_status_says_when_it_did_not_look_at_every_budget(lab: Lab) -> None:
    await lab.virtual_key()
    for n in range(5):
        await budget(lab, f"b{n}", 10, 10)
    await lab.sql("UPDATE budgets SET review_required_at = 1 WHERE id = 'b4'")
    lab.monkeypatch.setattr(admin_reports, "MAX_ALERTS", 5)
    assert (await alerts(lab))[1] is False
    lab.monkeypatch.setattr(admin_reports, "MAX_ALERTS", 3)
    assert await lab.gateways[0].use(lab.ops.secret) == 200  # its key is cached from here on
    with pytest.MonkeyPatch.context() as patch:
        read = Rows(lab, patch)
        await alerts(lab)
    assert read.count == 13  # pending holds; four ids; their budgets and periods
    found, more = await alerts(lab)
    assert found == [("b4", "overrun_review"), ("b0", "exhausted"), ("b1", "exhausted")] and more
    code, out, _ = await lab.cli("status")
    assert code == 0 and "budget alerts: 3 (there are more)" in out


def test_t_adm_18_a_sqlite_report_waits_its_turn_pool_timeout_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Path(write_config(tmp_path, monkeypatch))
    text = config.read_text()
    config.write_text(
        text.replace(
            "{currency: USD, backend:", "{currency: USD, pool_timeout_seconds: 3, backend:"
        )
    )

    async def opened() -> float:
        async with open_runtime(load(str(config), env=os.environ)) as rt:
            assert isinstance(rt.ledger, SqliteLedger)
            return rt.ledger.reports.wait_s

    assert asyncio.run(opened()) == 3
