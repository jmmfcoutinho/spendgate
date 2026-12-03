"""What a booking needs besides its SQL: an exact period row, and what a breach of it does.

`held_nano` is, by definition, the sum of the pending holds of its budget and period. Releases up
to 0.6.1 could lose that on SQLite, which turns an int64 sum that overflows into a float: the row
was unreadable until the sum came back under 2^63, rounded by about a thousand nano (M-22). Both
repairs run under the budget's lock, where the pending holds can be added up again, exactly.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace

from spendgate.core.budgets import AlertKind, Budget, BudgetAlert, PeriodState, effective_cap
from spendgate.core.money import INT64_MAX
from spendgate.ledger import sql
from spendgate.ledger.common import Ctx, audit, budget_alert, fit, i, inexact, period_state
from spendgate.ledger.sql import Flow, Row, Stmt, Value, q


@dataclass(frozen=True, slots=True)
class Sound:
    """A period a hold is leaving: the row with that hold still in it, and what is left to take
    off the stored `held_nano` (0 once a repair has stored the sum without the hold)."""

    period: PeriodState
    take: int


def sound_period(budget_id: str, start: int, state: PeriodState, held: int) -> Flow[Sound]:
    """The period row a hold of `held` is about to leave, repaired first if it has to be.

    Called after the reservation left `pending`, so the pending holds are exactly what stays. In a
    ledger that was never damaged this is one comparison: `held_nano` is at least `held`, and it
    reads `INT64_MAX` (how a float reads) only when the holds add up to that.
    """
    if held <= state.held_nano < INT64_MAX:
        return Sound(state, held)
    left = _pending((yield q(sql.PENDING_HELD, budget_id=budget_id)), start)
    yield _store(budget_id, start, state, left)
    return Sound(replace(state, held_nano=left + held), 0)


def repair_periods(ctx: Ctx, budget: Budget, actor: str, now: int) -> Flow[None]:
    """A `PATCH` of the budget also puts its damaged periods right, and audits it.

    Both reads must follow the budget lock. Before it, a settle that commits while this waits is in
    neither the rows nor the pending holds read here: the stale `held` would come back, and with it
    the stale `spent`, which `_store` writes too, so the charge would be lost.
    """
    periods = yield q(sql.PERIODS_OF, budget_id=budget.id)
    pending = yield q(sql.PENDING_HELD, budget_id=budget.id)
    for row in periods:
        start, state = i(row, "period_start"), period_state(row)
        held = _pending(pending, start)
        if fit(held) == state.held_nano and not inexact(row):
            continue
        yield _store(budget.id, start, state, held)
        target, fixed = ("budget", budget.id), replace(state, held_nano=fit(held))
        before, after = _shown(start, state), _shown(start, fixed)
        yield from audit(ctx, now, actor, "budget.repair", target, before, after)


def _pending(rows: Iterable[Row], start: int) -> int:
    """Added up here and not in SQL: a Python sum cannot overflow."""
    return sum(i(r, "held_nano") for r in rows if i(r, "period_start") == start)


def _shown(start: int, state: PeriodState) -> dict[str, Value]:
    return {
        "period_start": start,
        "spent_nano": state.spent_nano,
        "held_nano": state.held_nano,
        "overrun_nano": state.overrun_nano,
    }


def _store(budget_id: str, start: int, state: PeriodState, held: int) -> Stmt:
    """The row with `held`, its floats replaced by what they read as. Holds that add up past int64
    are stored as `INT64_MAX`: the period admits nothing, and each close adds them up again, until
    the sum fits."""
    return q(
        sql.PERIOD_REPAIR,
        budget_id=budget_id,
        period_start=start,
        spent=state.spent_nano,
        held=fit(held),
        overrun=state.overrun_nano,
    )


def passes(period: PeriodState, amount: int) -> bool:
    """Whether `amount` takes the period's spent past int64: it is booked up to it (M-22)."""
    return period.spent_nano + amount > INT64_MAX


def breach(budget: Budget, start: int, used: int, added: int, now: int) -> Flow[list[BudgetAlert]]:
    """An overrun that leaves `S + H` (`used`, after the booking) above the effective cap: alert,
    and flag a strict budget.

    `cap_breached` is reported only by the booking that crossed the cap (`S + H` was within it
    before `added`): once per crossing. Overruns while above the cap do not repeat it; a period
    that dips back within the cap and crosses again reports a new crossing. `blocked` follows
    `BUDGET_FLAG`, which sets `review_required_at` only once until `ack-overrun`.
    """
    cap = effective_cap(budget, now)
    if used <= cap:
        return []
    kinds: list[AlertKind] = []
    if used - added <= cap:
        kinds.append(AlertKind.CAP_BREACHED)
    if budget.strict_overrun and (yield q(sql.BUDGET_FLAG, id=budget.id, now=now)):
        kinds.append(AlertKind.BLOCKED)
    alerts: list[BudgetAlert] = []
    for kind in kinds:
        alerts.append((yield from budget_alert(kind, budget, start, used, cap)))
    return alerts
