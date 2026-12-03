"""T-ADM-18: an admin read never holds up a call, however much it reads.

A read that locked the budgets it reports made every hold on them wait until the whole report was
done: a key that may only read could stop every tenant's calls (Postgres). On both ledgers a report
also keeps a connection, the only one on SQLite, so it must not cost a round trip per budget.
"""

import contextlib
from collections.abc import Callable
from pathlib import Path

import psycopg
import pytest

from spendgate.core.budgets import Period, ScopeKind
from spendgate.gateway.admin import OPERATIONS
from spendgate.ledger.engine import LedgerEngine
from spendgate.ledger.sql import Batch, Flow, Row, Stmt, Tx
from tests.integration.admin_key_rig import Lab, lab_test, open_lab
from tests.integration.harness import NOW_MS, async_test

CAP = {"amount": "9", "currency": "USD"}
LOCKS = ("$LOCK", "$NO_KEY_LOCK", "$SKIP_LOCKED")


class Steps:
    """Every statement the first gateway's ledger runs; a batch is one step (a round trip)."""

    def __init__(self, lab: Lab, patch: pytest.MonkeyPatch) -> None:
        assert isinstance(lab.ledger, LedgerEngine)
        self.sent: list[tuple[str, ...]] = []
        self._run = lab.ledger._run
        patch.setattr(lab.ledger, "_run", self._recorded)

    async def _recorded[T](
        self, make_flow: Callable[[], Flow[T]], *, write: bool = True, slow: bool = False
    ) -> T:
        return await self._run(lambda: self._copied(make_flow()), write=write, slow=slow)

    def _copied[T](self, flow: Flow[T]) -> Flow[T]:
        rows: list[Row] = []
        with contextlib.closing(flow):
            try:
                step = next(flow)
                while True:
                    self._note(step)
                    rows = yield step
                    step = flow.send(rows)
            except StopIteration as done:
                result: T = done.value
                return result

    def _note(self, step: Stmt | Batch | Tx) -> None:
        if isinstance(step, Stmt):
            self.sent.append((step.sql,))
        elif isinstance(step, Batch):
            self.sent.append(tuple(s.sql for s in step.stmts))

    @property
    def statements(self) -> list[str]:
        return [sql for step in self.sent for sql in step]


async def budgets(lab: Lab, count: int) -> str:
    """`count` budgets on one org; the id of one of them."""
    scope = await lab.ledger.create_scope(ScopeKind.ORG, "big", None, now=NOW_MS)
    for _ in range(count):
        made = await lab.ledger.create_budget(scope.id, Period.DAY, 10, now=NOW_MS)
    return made.id


@lab_test
async def test_t_adm_18_no_admin_read_locks_a_row(lab: Lab) -> None:
    await budgets(lab, 2)
    key = (await lab.virtual_key()).record.id
    paths = {
        "/scopes/{scope_id:path}/budgets": "/scopes/org:big/budgets",
        "/scopes/{scope_id:path}": "/scopes/org:big",
        "/keys/{key_id}": f"/keys/{key}",
        "/calls/{request_id}": "/calls/none",
    }
    ran = Steps(lab, lab.monkeypatch)
    reads = [op.path for op in OPERATIONS if op.method == "GET"]
    for path in reads:
        before = len(ran.sent)
        r = await lab.gateways[0].call(lab.ops.secret, "GET", paths.get(path, path))
        assert r.status_code == (404 if path in {"/calls/{request_id}", "/readiness"} else 200)
        assert path == "/readiness" or len(ran.sent) > before  # it did reach the ledger
    assert len(reads) == 12
    locked = [sql for sql in ran.statements if any(mark in sql for mark in LOCKS)]
    assert locked == []


@lab_test
async def test_t_adm_18_a_report_costs_the_same_round_trips_for_any_number_of_budgets(
    lab: Lab,
) -> None:
    assert await lab.gateways[0].use(lab.ops.secret) == 200  # its key is cached from here on
    costs = list[list[int]]()
    for more in (1, 30):
        scope = await lab.ledger.find_scope("org:big")
        if scope is None:
            scope = await lab.ledger.create_scope(ScopeKind.ORG, "big", None, now=NOW_MS)
        for _ in range(more):
            await lab.ledger.create_budget(scope.id, Period.DAY, 10, now=NOW_MS)
        costs.append([])
        for url in ("/status", "/scopes/org:big", "/scopes/org:big/budgets"):
            with pytest.MonkeyPatch.context() as patch:
                ran = Steps(lab, patch)
                r = await lab.gateways[0].call(lab.ops.secret, "GET", url)
                assert r.status_code == 200
            costs[-1].append(len(ran.sent))
    assert costs[0] == costs[1]


@lab_test
async def test_t_adm_18_a_report_shows_each_budget_with_its_own_period_and_grants(lab: Lab) -> None:
    """What one statement per table must not mix up: periods, grants, notes, disabled rows."""
    call, ops = lab.gateways[0].call, lab.ops.secret
    await lab.virtual_key()
    url, ids = "/scopes/org:acme/budgets", dict[str, str]()
    for period in ("none", "day", "month"):
        body = {"cap": CAP, "period": period, "note": f"n-{period}"}
        ids[period] = (await call(ops, "POST", url, json=body)).json()["id"]
    gone = (await call(ops, "POST", url, json={"cap": CAP})).json()["id"]
    await call(ops, "DELETE", f"/budgets/{gone}")
    grant = {"amount": CAP, "valid_until": "2030-01-01T00:00:00Z", "reason": "r"}
    assert (await call(ops, "POST", f"/budgets/{ids['day']}/grants", json=grant)).is_success
    day = NOW_MS // 86_400_000 * 86_400_000
    month = 1_793_491_200_000  # 2026-11-01
    for period, start, spent in (
        ("none", 0, 1), ("day", day, 2), ("day", day - 86_400_000, 50),
        ("month", month, 3), ("month", 0, 60),
    ):  # fmt: skip
        await lab.sql(
            "INSERT INTO budget_periods (budget_id, period_start, spent_nano) "
            "VALUES (:id, :start, :spent)",
            id=ids[period], start=start, spent=spent,
        )  # fmt: skip
    rows = (await call(ops, "GET", url)).json()["data"]
    seen = {r["id"]: (r["note"], r["spent"]["amount"], r["effective_cap"]["amount"]) for r in rows}
    assert seen == {
        ids["none"]: ("n-none", "0.000000001", "9.000000000"),
        ids["day"]: ("n-day", "0.000000002", "18.000000000"),
        ids["month"]: ("n-month", "0.000000003", "9.000000000"),
    }
    assert [r["id"] for r in rows] == sorted(ids.values())


@pytest.mark.postgres
@async_test
async def test_t_adm_18_a_report_does_not_wait_for_a_locked_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    postgres_url: str,
) -> None:
    """Nor does a call wait for a report: the lock is the same one, seen from the other side."""
    assert postgres_url  # the fixture skips without a server
    async with open_lab("postgres", tmp_path, monkeypatch, capsys) as lab:
        budget = await budgets(lab, 1)
        with psycopg.connect(lab.dsn or "") as holder:
            holder.execute("SELECT id FROM budgets WHERE id = %s FOR UPDATE", (budget,))
            assert await lab.ledger.get_budget(budget, NOW_MS) is not None
            r = await lab.gateways[0].call(lab.ops.secret, "GET", "/status")
            assert r.json()["ledger"]["healthy"] is True
