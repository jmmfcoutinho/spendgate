# ruff: noqa: S608  (statements splice module-level constants only, never input)
"""Budget reports, with no row lock and at a cost that no number of sessions can raise.

A report that locked the rows it reads would make each hold on them wait until it has read them all
(Postgres), and one that asked per budget would keep its connection for as long as there are
budgets. Reports are not money decisions, so nothing here needs the locks: the statements may see a
call that settles in between.
"""

import json

from spendgate.core.budgets import Period, period_start
from spendgate.ledger import sql
from spendgate.ledger.admin_flow import totals_of
from spendgate.ledger.admin_port import BudgetView
from spendgate.ledger.common import budget_from, s
from spendgate.ledger.sql import Flow, Row, Value, q

_ONE = "id = :ref"  # a disabled one too
_OF_SCOPE = "scope_id = :ref AND disabled_at IS NULL"  # one index each: hence no common WHERE
_THESE = "id IN ($JSON_IDS)"
_PERIOD_NOW = """CASE b.period WHEN 'day' THEN CAST(:day AS BIGINT)
  WHEN 'month' THEN CAST(:month AS BIGINT) ELSE 0 END"""
# Budgets that may be due an alert, those awaiting review first. Sessions' own budgets are left
# out: their callers make as many as they like, and a full one only ends its session. The threshold
# ignores grants, which only raise it: whoever reads decides exactly. Divided before it is
# multiplied, and nothing is added up, so that no 64-bit number can overflow.
_MAYBE_DUE = f"""SELECT b.id FROM budgets b
  LEFT JOIN budget_periods p ON p.budget_id = b.id AND p.period_start = {_PERIOD_NOW}
  WHERE b.disabled_at IS NULL AND (b.review_required_at IS NOT NULL
    OR COALESCE(p.spent_nano, 0) >= b.cap_nano / 100 * b.soft_pct - COALESCE(p.held_nano, 0))
  AND EXISTS (SELECT 1 FROM scopes s WHERE s.id = b.scope_id AND s.kind <> 'session')
  ORDER BY CASE WHEN b.review_required_at IS NULL THEN 1 ELSE 0 END, b.id LIMIT :n"""


def _statements(where: str) -> tuple[str, str, str]:
    wanted = f"SELECT id FROM budgets WHERE {where}"
    return (
        f"SELECT * FROM budgets WHERE {where} ORDER BY id",
        f"""SELECT budget_id, amount_nano, valid_from, valid_until FROM budget_grants
          WHERE budget_id IN ({wanted})""",
        f"""SELECT p.* FROM budget_periods p JOIN budgets b ON b.id = p.budget_id
          WHERE b.id IN ({wanted}) AND p.period_start = {_PERIOD_NOW}""",
    )


_SQL = {where: _statements(where) for where in (_ONE, _OF_SCOPE, _THESE)}


def _starts(now: int) -> dict[str, int]:
    return {p.value: period_start(p, now) for p in (Period.DAY, Period.MONTH)}


def _views_flow(where: str, now: int, **which: Value) -> Flow[tuple[BudgetView, ...]]:
    rows, grants, periods = _SQL[where]
    budgets, grant_rows, period_rows = yield from sql.batch(
        q(rows, **which), q(grants, **which), q(periods, **which, **_starts(now))
    )
    granted: dict[str, list[Row]] = {}
    for grant in grant_rows:
        granted.setdefault(s(grant, "budget_id"), []).append(grant)
    current = {s(p, "budget_id"): p for p in period_rows}
    views: list[BudgetView] = []
    for row in budgets:
        ident = s(row, "id")
        budget = budget_from(row, granted.get(ident, []))
        note = row["note"] if isinstance(row["note"], str) else None
        totals = totals_of(budget, now, current.get(ident, {}))
        views.append(BudgetView(budget, totals, note, row["disabled_at"] is not None))
    return tuple(views)


def get_budget_flow(budget_id: str, now: int) -> Flow[BudgetView | None]:
    views = yield from _views_flow(_ONE, now, ref=budget_id)
    return views[0] if views else None


def list_budgets_flow(scope_id: str, now: int) -> Flow[tuple[BudgetView, ...]]:
    return (yield from _views_flow(_OF_SCOPE, now, ref=scope_id))


def alert_candidates_flow(now: int, limit: int) -> Flow[tuple[BudgetView, ...]]:
    ids = yield q(_MAYBE_DUE, n=limit, **_starts(now))
    found = json.dumps([s(row, "id") for row in ids])
    views = yield from _views_flow(_THESE, now, ids=found)
    return tuple(sorted(views, key=lambda v: (v.totals.review_required_at is None, v.budget.id)))
