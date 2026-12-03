"""Settle and release: the owner's transitions after `hold` (ledger-state-machine.md).

Every transition starts with the state-guarded UPDATE on the reservation row; 0 rows means a
terminal transition already happened, which makes each one idempotent per request id.
"""

from dataclasses import dataclass, replace

from spendgate.core.budgets import (
    AlertKind,
    Budget,
    BudgetAlert,
    PeriodState,
    effective_cap,
    period_start,
)
from spendgate.core.outcomes import Outcome, ReservationState
from spendgate.ledger import sql
from spendgate.ledger.booking import breach, passes, sound_period
from spendgate.ledger.common import (
    attempt_params,
    budget_from,
    call_params,
    fit,
    i,
    oi,
    period_state,
    s,
)
from spendgate.ledger.port import (
    AttemptRecord,
    BudgetRoom,
    HoldMeta,
    NotFoundError,
    Settlement,
)
from spendgate.ledger.sql import Flow, Row, Stmt, q


def _check_attempts(charge: int, attempts: tuple[AttemptRecord, ...]) -> None:
    if not attempts or charge < 0:
        raise ValueError("settle needs at least one attempt and a non-negative charge")
    if sum(a.charged_nano for a in attempts) != charge:
        raise ValueError("per-attempt charges must sum to the settle charge")
    if any(a.outcome is Outcome.EXPIRED for a in attempts):
        raise ValueError("only the sweeper writes the expired outcome")


def settle_flow(
    request_id: str, charge: int, attempts: tuple[AttemptRecord, ...], now: int
) -> Flow[Settlement]:
    """Move the money once: `H -= held; S += charge`; the part above the hold is an overrun.

    The state-guarded UPDATE and the budget locks go in one batch, the bookings with the COMMIT.
    A charge that does not fit on top of what a period has spent fills it (M-22).
    """
    _check_attempts(charge, attempts)
    settled, *reads = yield from sql.batch(
        q(
            sql.RES_SETTLE,
            id=request_id,
            outcome=attempts[-1].outcome.value,
            charged=fit(charge),
            now=now,
        ),
        *_item_reads(request_id),
    )
    if not settled:
        kept = yield from _kept(request_id)
        if kept.state is ReservationState.EXPIRED:
            return (yield from _late_settle(request_id, reads, charge, attempts, now))
        return kept
    locked = yield from _sound(_locked_items(reads))
    held = max((lk.held for lk in locked), default=0)
    over = max(0, charge - held)
    full = any(passes(lk.period, charge) for lk in locked)
    writes, alerts = yield from _bookings(locked, request_id, charge, over, now)
    writes += _call_stmts(
        settled[0], request_id, _flagged(attempts) if full else attempts, held, over
    )
    yield from sql.finish(*writes)
    rooms = _rooms(locked, now, spent=charge)
    return Settlement(
        True,
        ReservationState.SETTLED,
        fit(charge),
        fit(over),
        review_flagged=_blocked(alerts),
        alerts=tuple(alerts),
        rooms=rooms,
        total_nano=fit(charge),
        full=full,
    )


def _flagged(attempts: tuple[AttemptRecord, ...]) -> tuple[AttemptRecord, ...]:
    """The same attempts, the one that consumed the hold flagged for review (C-22)."""
    used = _consuming(attempts)
    return tuple(replace(a, review_required=True) if a is used else a for a in attempts)


@dataclass(frozen=True, slots=True)
class _Item:
    """One reservation item with its budget and period, read under the budget lock."""

    budget: Budget
    start: int
    held: int
    period: PeriodState  # before this transition
    enabled: bool
    take: int  # what its booking takes off the stored `held_nano` (see `Sound`)


def _bookings(
    locked: list[_Item], request_id: str, charge: int, over: int, now: int
) -> Flow[tuple[list[Stmt], list[BudgetAlert]]]:
    """Book `charge` in each locked period; an overrun is also recorded per item and alerted.

    A charge that passes int64 is judged like an overrun, by what was charged and not by what the
    column could take: it is above any cap, so a strict budget is blocked.
    """
    alerts: list[BudgetAlert] = []
    writes: list[Stmt] = []
    for lk in locked:  # ascending budget id
        b, start = lk.budget, lk.start
        writes.append(
            q(
                sql.PERIOD_BOOK,
                budget_id=b.id,
                period_start=start,
                held=lk.take,
                charge=fit(charge),
                over=fit(over),
            )
        )
        if over:
            writes.append(q(sql.ITEM_OVERRUN, id=request_id, budget_id=b.id, over=fit(over)))
        if over or passes(lk.period, charge):
            used = lk.period.spent_nano + lk.period.held_nano - lk.held + charge  # after booking
            alerts += yield from breach(b, start, used, charge - lk.held, now)
    return writes, alerts


def _item_reads(request_id: str) -> tuple[Stmt, ...]:
    """Items, then their budgets locked in ascending id order, grants and periods: no row needed."""
    return (
        q(sql.ITEMS_OF, id=request_id),
        q(sql.ITEM_BUDGETS_LOCK, id=request_id),
        q(sql.ITEM_GRANTS, id=request_id),
        q(sql.ITEM_PERIODS, id=request_id),
    )


def _locked_items(reads: list[list[Row]]) -> list[_Item]:
    items, budgets, grants, periods = reads
    rows = {s(b, "id"): b for b in budgets}
    out: list[_Item] = []
    for item in items:
        budget_id = s(item, "budget_id")
        if (row := rows.get(budget_id)) is None:  # cannot be deleted while held
            raise NotFoundError(f"budget {budget_id} is gone")
        mine = [g for g in grants if g["budget_id"] == budget_id]
        period = next((p for p in periods if p["budget_id"] == budget_id), None)
        state = period_state(period) if period else PeriodState(0, 0)
        budget = budget_from(row, mine)
        enabled = row["disabled_at"] is None
        held = i(item, "held_nano")
        out.append(_Item(budget, i(item, "period_start"), held, state, enabled, held))
    return out


def _sound(locked: list[_Item], *, gone: bool = False) -> Flow[list[_Item]]:
    """The items with their periods put right, in lock order (see `sound_period`). `gone`: the
    hold left `held` before, as a late settle's did."""
    out: list[_Item] = []
    for lk in locked:
        mine = 0 if gone else lk.held
        sound = yield from sound_period(lk.budget.id, lk.start, lk.period, mine)
        out.append(replace(lk, period=sound.period, take=sound.take))
    return out


def _rooms(locked: list[_Item], now: int, *, spent: int) -> tuple[BudgetRoom, ...]:
    """Room in each enabled budget once its hold left `held` and `spent` entered `spent`.

    Only for an item booked in the budget's current period: a hold taken before a period
    boundary books into the old period, whose room is not what a header reports now.
    """
    return tuple(
        BudgetRoom(
            lk.budget.id,
            lk.budget.scope_id,
            effective_cap(lk.budget, now)
            - lk.period.spent_nano
            - spent
            - (lk.period.held_nano - lk.held),
        )
        for lk in locked
        if lk.enabled and lk.start == period_start(lk.budget.period, now)
    )


def _call_stmts(
    res: Row, request_id: str, attempts: tuple[AttemptRecord, ...], held: int, over: int
) -> list[Stmt]:
    """One calls row per attempt; the overrun is recorded on the attempt that used the hold."""
    if not attempts:  # a release before any attempt was made writes no calls rows
        return []
    meta = HoldMeta.from_json(s(res, "meta"))
    used = _consuming(attempts)
    return [
        q(
            sql.CALL_INSERT,
            **call_params(
                res,
                meta,
                a,
                hold=held,
                overrun=over if a is used else 0,
                charged=a.charged_nano,
                settled_by="owner",
                request_id=request_id,
            ),
        )
        for a in attempts
    ]


def _kept(request_id: str) -> Flow[Settlement]:
    """Not applied: an earlier transition stands. Its state and the charge it booked."""
    rows = yield q(sql.RES_GET, id=request_id)
    if not rows:
        raise NotFoundError(f"reservation {request_id} does not exist")
    state = ReservationState(s(rows[0], "state"))
    return Settlement(False, state, total_nano=oi(rows[0], "charged_nano"))


def _blocked(alerts: list[BudgetAlert]) -> tuple[str, ...]:
    return tuple(a.budget_id for a in alerts if a.kind is AlertKind.BLOCKED)


def _consuming(attempts: tuple[AttemptRecord, ...]) -> AttemptRecord:
    """The attempt that used the hold: the last one that may have been processed."""
    return next((a for a in reversed(attempts) if not a.not_processed), attempts[-1])


def _late_settle(
    request_id: str,
    reads: list[list[Row]],
    charge: int,
    attempts: tuple[AttemptRecord, ...],
    now: int,
) -> Flow[Settlement]:
    """The sweeper already charged the full hold; book only `max(0, charge - held)` (M-04).

    The sweeper's `calls` row is rewritten as the attempt that consumed the hold; its
    `outcome = 'expired'` marks "not yet late-settled", so a repeat finds nothing to do. The
    reservation's `charged_nano` follows the same `max(held, charge)` as that row.
    """
    locked = _locked_items(reads)
    held = max((lk.held for lk in locked), default=0)
    over = max(0, charge - held)
    full = any(passes(lk.period, over) for lk in locked)
    swept = yield q(sql.CALL_SWEEPER_ROW, id=request_id)
    if not swept:
        return (yield from _kept(request_id))
    attempts = _flagged(attempts) if full else attempts
    used = _consuming(attempts)
    updated = yield q(
        sql.CALL_LATE,
        request_id=request_id,
        old_attempt=i(swept[0], "attempt"),
        **attempt_params(used, charged=max(held, charge), overrun=over),
    )
    if not updated:  # another late settle won the race: report what it booked
        return (yield from _kept(request_id))
    yield q(sql.RES_LATE, id=request_id, charged=fit(max(held, charge)))
    alerts: list[BudgetAlert] = []
    if over:  # judged on a repaired `held`, as every other booking
        locked = yield from _sound(locked, gone=True)
        alerts = yield from _book_late(request_id, locked, over, now)
    yield from _other_calls(request_id, attempts, used, held)
    return Settlement(
        True,
        ReservationState.EXPIRED,
        fit(over),
        fit(over),
        late=True,
        review_flagged=_blocked(alerts),
        alerts=tuple(alerts),
        total_nano=fit(max(held, charge)),
        full=full,
    )


def _other_calls(
    request_id: str, attempts: tuple[AttemptRecord, ...], used: AttemptRecord, held: int
) -> Flow[None]:
    """The attempts besides `used` get their own rows, charged 0 (the money is on `used`)."""
    res = (yield q(sql.RES_GET, id=request_id))[0]
    meta = HoldMeta.from_json(s(res, "meta"))
    for a in attempts:
        if a is not used:
            yield q(
                sql.CALL_INSERT,
                **call_params(
                    res,
                    meta,
                    a,
                    hold=held,
                    overrun=0,
                    charged=0,
                    settled_by="owner",
                    request_id=request_id,
                ),
            )


def _book_late(
    request_id: str, locked: list[_Item], over: int, now: int
) -> Flow[list[BudgetAlert]]:
    """Add only the overrun to spent (the hold was already charged in full by the sweeper)."""
    alerts: list[BudgetAlert] = []
    for lk in locked:  # ascending budget id, locked by the settle that found the hold expired
        yield q(sql.PERIOD_LATE, budget_id=lk.budget.id, period_start=lk.start, over=fit(over))
        yield q(sql.ITEM_OVERRUN, id=request_id, budget_id=lk.budget.id, over=fit(over))
        used = lk.period.spent_nano + lk.period.held_nano + over
        alerts += yield from breach(lk.budget, lk.start, used, over, now)
    return alerts


def release_flow(
    request_id: str, attempts: tuple[AttemptRecord, ...], now: int
) -> Flow[Settlement]:
    """Final refund: only when every attempt was `not_processed` (never sent, or a free status)."""
    if any(not a.not_processed or a.charged_nano != 0 for a in attempts):
        raise ValueError("release needs every attempt not_processed and charged 0")
    outcome = attempts[-1].outcome.value if attempts else None
    released, _session, *reads = yield from sql.batch(
        q(sql.RES_RELEASE, id=request_id, outcome=outcome, now=now),
        q(sql.RES_SESSION_LOCK, id=request_id),  # before the budgets, as hold takes them
        *_item_reads(request_id),
    )
    if not released:
        return (yield from _kept(request_id))  # swept: the hold was charged, not given back
    res = released[0]
    locked = yield from _sound(_locked_items(reads))
    writes = [
        q(sql.PERIOD_RELEASE, budget_id=lk.budget.id, period_start=lk.start, held=lk.take)
        for lk in locked
    ]
    if res["session_id"] is not None:  # the step is refunded, the session stays
        writes.append(q(sql.SESSION_REFUND, id=s(res, "session_id")))
    held = max((lk.held for lk in locked), default=0)
    writes += _call_stmts(res, request_id, attempts, held, 0)
    yield from sql.finish(*writes)
    rooms = _rooms(locked, now, spent=0)
    return Settlement(True, ReservationState.RELEASED, rooms=rooms, total_nano=0)
