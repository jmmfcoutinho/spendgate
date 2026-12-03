# ruff: noqa: S608  (statements splice a module-level constant only, never input)
"""Which budgets an expired grant left above their cap, with that not recorded yet (M-37).

Expired grants stay in the table, so the sweep would meet the same budgets at every pass. They are
compared here without a lock; only a budget that needs its `excess` written is then locked, alone,
and judged again under that lock (`normalise_budgets`). What changes meanwhile the next pass sees,
and until then no hold enters: admission normalises first.
"""

from collections import defaultdict

from spendgate.core.budgets import Period, effective_cap, normalise_excess, period_start
from spendgate.ledger import sql
from spendgate.ledger.common import budget_from, i, period_state, s
from spendgate.ledger.sql import Flow, Row, q

# The budgets that ever had an expired grant, the grants of theirs that can still count (an expired
# one is in no effective cap) and their current periods.
_IDS = "(SELECT budget_id FROM budget_grants WHERE valid_until <= :now)"
_BUDGETS = f"""SELECT id, scope_id, period, cap_nano, soft_pct, model_filter, strict_overrun,
  review_required_at FROM budgets WHERE id IN {_IDS} ORDER BY id $CODE_POINTS"""
_GRANTS = f"""SELECT budget_id, amount_nano, valid_from, valid_until FROM budget_grants
  WHERE valid_until > :now AND budget_id IN {_IDS}"""
_PERIODS = f"""SELECT budget_id, period_start, spent_nano, held_nano, overrun_nano, excess_nano,
  soft_alerted_at FROM budget_periods
  WHERE (period_start = 0 OR period_start >= :since) AND budget_id IN {_IDS}"""


def stale_excess_flow(now: int) -> Flow[list[str]]:
    since = min(period_start(p, now) for p in Period if p is not Period.NONE)
    budgets, grants, periods = yield from sql.batch(
        q(_BUDGETS, now=now),
        q(_GRANTS, now=now),
        q(_PERIODS, now=now, since=since),
    )
    of_grants, of_periods = _by_budget(grants), _by_budget(periods)
    ids = [s(row, "id") for row in budgets]
    return [
        budget_id
        for budget_id, row in zip(ids, budgets, strict=True)
        if _stale(row, of_grants[budget_id], of_periods[budget_id], now)
    ]


def _by_budget(rows: list[Row]) -> defaultdict[str, list[Row]]:
    out: defaultdict[str, list[Row]] = defaultdict(list)
    for row in rows:
        out[s(row, "budget_id")].append(row)
    return out


def _stale(row: Row, grants: list[Row], periods: list[Row], now: int) -> bool:
    try:
        budget = budget_from(row, grants)
        start = period_start(budget.period, now)
        current = [period_state(p) for p in periods if i(p, "period_start") == start]
    except Exception:  # its own transaction fails on it too, and reports it (M-23)
        return True
    eff = effective_cap(budget, now)
    return any(normalise_excess(state, eff) != state.excess_nano for state in current)
