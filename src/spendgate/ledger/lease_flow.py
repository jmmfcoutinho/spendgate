"""Leases: the heartbeat's renewal and the sweeper's expiry (ledger-state-machine.md).

As every transition after `hold`, the expiry starts with the state-guarded UPDATE on the
reservation row, so the owner and the sweeper make exactly one money transition between them.
"""

import json

from spendgate.core.budgets import Budget, BudgetAlert
from spendgate.core.outcomes import Outcome
from spendgate.ledger import sql
from spendgate.ledger.booking import breach, passes, sound_period
from spendgate.ledger.common import call_params, i, lock_budget, period_state, s
from spendgate.ledger.port import AttemptRecord, Expired, HoldMeta, NotFoundError
from spendgate.ledger.sql import Flow, Row, q


def _locked(item: Row) -> Flow[Budget]:
    """Lock the budget of a reservation item; it cannot have been deleted while held."""
    budget = yield from lock_budget(s(item, "budget_id"))
    if budget is None:
        raise NotFoundError(f"budget {item['budget_id']} is gone")
    return budget


def _book_expired(items: list[Row], now: int) -> Flow[Expired]:
    """Charge the hold in every period; `full` if one of them was filled (M-22)."""
    full = False
    alerts: list[BudgetAlert] = []
    for item in items:
        budget = yield from _locked(item)
        start, mine = i(item, "period_start"), i(item, "held_nano")
        row = (yield q(sql.PERIOD_GET, budget_id=budget.id, period_start=start))[0]
        sound = yield from sound_period(budget.id, start, period_state(row), mine)
        period = sound.period
        yield q(
            sql.PERIOD_BOOK,
            budget_id=budget.id,
            period_start=start,
            held=sound.take,
            charge=mine,
            over=0,
        )
        if passes(period, mine):  # only after overruns took up the room this hold had (M-22)
            full = True
            used = period.spent_nano + period.held_nano
            alerts += yield from breach(budget, start, used, 0, now)
    return Expired(full, tuple(alerts))


def expire_flow(request_id: str, now: int) -> Flow[Expired | None]:
    """Sweeper: charge the whole hold of one lease-expired reservation. None if it was not due."""
    rows = yield q(sql.RES_EXPIRE, id=request_id, now=now)
    if not rows:
        return None  # the owner settled first, or someone else swept it
    res = rows[0]
    items = yield q(sql.ITEMS_OF, id=request_id)
    held = max((i(it, "held_nano") for it in items), default=0)
    done = yield from _book_expired(items, now)
    meta = HoldMeta.from_json(s(res, "meta"))
    guess = meta.candidates[0]  # which deployment was in use is unknown after a crash
    a = AttemptRecord(
        1,
        guess.provider,
        guess.deployment,
        guess.price_id,
        Outcome.EXPIRED,
        held,
        i(res, "created_at"),
        now,
        native_currency=guess.native_currency,
        fx_rate_nano=guess.fx_rate_nano,
        review_required=done.full,
    )
    yield q(
        sql.CALL_INSERT,
        **call_params(
            res,
            meta,
            a,
            hold=held,
            overrun=0,
            charged=held,
            settled_by="sweeper",
            request_id=request_id,
        ),
    )
    return done


type DuePage = tuple[int, str]  # (lease, id) of a page's last hold: the next page starts after it
FIRST_PAGE: DuePage = (-1, "")


def due_flow(now: int, limit: int, after: DuePage = FIRST_PAGE) -> Flow[list[DuePage]]:
    lease, rid = after
    rows = yield q(sql.RES_DUE, now=now, limit=limit, after_lease=lease, after_id=rid)
    return [(i(r, "lease_expires_at"), s(r, "id")) for r in rows]


def renew_flow(instance: str, ids: tuple[str, ...], until: int) -> Flow[tuple[str, ...]]:
    """Extend the lease of each named hold that is still pending and owned by this instance.

    Only the ids the caller still owns: a hold whose owner failed to settle must reach the sweeper.
    One statement for all of them. On Postgres a locked row is skipped, not waited for (a lock wait
    would fail every renewal): the owner is closing it, or a sweeper is expiring an overdue lease.
    If that sweep rolls back, the hold stays pending and a later sweep expires it.
    """
    rows = yield q(sql.RES_RENEW, ids=json.dumps(list(ids)), owner=instance, until=until)
    return tuple(sorted(s(r, "id") for r in rows))
