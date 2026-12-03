"""Admin-side changes and reads, named after the admin API operations.

Every change writes its `admin_audit` row in the same transaction. Cap and grant changes also
re-normalise `excess` so the invariant `S + H <= eff + ovr + exc` holds when they commit.
"""

from dataclasses import replace

from spendgate.core.budgets import (
    Budget,
    Grant,
    Period,
    ScopeKind,
    effective_cap,
    fits_int64,
    period_start,
)
from spendgate.core.money import MAX_AMOUNT
from spendgate.core.policy import KillSwitch, KillTarget
from spendgate.ledger import sql, sql_keys, sql_stops
from spendgate.ledger.booking import repair_periods
from spendgate.ledger.common import (
    Ctx,
    audit,
    i,
    lock_budget,
    nano,
    oi,
    read_budget,
    renormalise_all_periods,
    s,
)
from spendgate.ledger.key_types import KeyKind
from spendgate.ledger.port import (
    BudgetTotals,
    ConflictError,
    CurrencyMismatch,
    NotFoundError,
    ScopeRow,
)
from spendgate.ledger.sql import Flow, Row, q
from spendgate.ledger.stops import fence_out_holds, stoppable_scope

_RANK = {k: n for n, k in enumerate(ScopeKind)}


def create_scope_flow(  # noqa: PLR0913 - mirrors the admin ScopeCreate body
    ctx: Ctx,
    kind: ScopeKind,
    name: str,
    parent_id: str | None,
    now: int,
    *,
    actor: str = "system",
    display_name: str | None = None,
) -> Flow[ScopeRow]:
    if kind is ScopeKind.SESSION:
        raise ValueError("session scopes are created by the first call that uses them")
    parent_path = ""
    if parent_id is None:
        if kind is not ScopeKind.ORG:
            raise ValueError("only an org scope has no parent")
    else:
        rows = yield q(sql.SCOPE_GET, id=parent_id)
        if not rows:
            raise NotFoundError(f"scope {parent_id} does not exist")
        if _RANK[ScopeKind(s(rows[0], "kind"))] >= _RANK[kind]:
            raise ValueError("a scope must sit below its parent (org > project > service > user)")
        parent_path = s(rows[0], "path") + "/"
    now = ctx.at(now)
    scope_id = ctx.new_id()
    path = f"{parent_path}{kind.value}:{name}"
    if (yield q(sql.SCOPE_BY_PATH, path=path)):
        raise ConflictError(f"scope {path} already exists")
    yield q(
        sql.SCOPE_INSERT_NAMED,
        id=scope_id,
        kind=kind.value,
        parent_id=parent_id,
        name=name,
        path=path,
        now=now,
        display_name=display_name,
    )
    yield from audit(
        ctx,
        now,
        actor,
        "scope.create",
        ("scope", scope_id),
        None,
        {"path": path, "display_name": display_name},
    )
    return ScopeRow(
        scope_id, kind, parent_id, name, path, created_at=now, display_name=display_name
    )


def update_scope_flow(
    ctx: Ctx, scope_id: str, display_name: str | None, actor: str, now: int
) -> Flow[ScopeRow]:
    rows = yield q(sql.SCOPE_GET, id=scope_id)
    if not rows:
        raise NotFoundError(f"scope {scope_id} does not exist")
    now = ctx.at(now)
    yield q(sql.SCOPE_SET_NAME, id=scope_id, display_name=display_name)
    before = scope_row(rows[0])
    yield from audit(
        ctx,
        now,
        actor,
        "scope.update",
        ("scope", scope_id),
        {"display_name": before.display_name},
        {"display_name": display_name},
    )
    return replace(before, display_name=display_name)


def _budget_json(b: Budget) -> dict[str, int | str | None]:
    return {
        "scope_id": b.scope_id,
        "period": b.period.value,
        "cap_nano": b.cap_nano,
        "soft_pct": b.soft_pct,
        "model_filter": b.model_filter,
        "strict_overrun": int(b.strict_overrun),
    }


def create_budget_flow(  # noqa: PLR0913 - mirrors the admin BudgetCreate body
    ctx: Ctx,
    *,
    scope_id: str,
    period: Period,
    cap_nano: int,
    now: int,
    soft_pct: int,
    model_filter: str | None,
    strict_overrun: bool,
    note: str | None,
    actor: str,
    budget_id: str | None = None,
) -> Flow[Budget]:
    budget = Budget(
        budget_id or ctx.new_id(),
        scope_id,
        period,
        cap_nano,
        soft_pct,
        model_filter,
        strict_overrun,
    )  # validates cap and soft_pct
    if not (yield q(sql.SCOPE_GET, id=scope_id)):
        raise NotFoundError(f"scope {scope_id} does not exist")
    if budget_id is not None and (yield q(sql.BUDGET_NOTE, id=budget_id)):
        raise ConflictError(f"budget {budget_id} already exists")
    now = ctx.at(now)
    yield q(
        sql.BUDGET_INSERT,
        id=budget.id,
        scope_id=scope_id,
        period=period.value,
        cap=cap_nano,
        soft_pct=soft_pct,
        model_filter=model_filter,
        strict=int(strict_overrun),
        note=note,
        now=now,
    )
    yield from audit(
        ctx, now, actor, "budget.create", ("budget", budget.id), None, _budget_json(budget)
    )
    return budget


def update_budget_flow(  # noqa: PLR0913
    ctx: Ctx,
    *,
    budget_id: str,
    actor: str,
    now: int,
    cap_nano: int | None,
    soft_pct: int | None,
    strict_overrun: bool | None,
    note: str | None = None,
) -> Flow[Budget]:
    """Change the cap (even below spent: `excess` records it) and re-normalise (scenarios 7, 16).

    Any change also repairs period rows an earlier release damaged (M-22). A cap that would take
    the effective cap past int64 is refused; lowering one that already does is not (M-21).
    """
    before = yield from must_lock(budget_id)
    now = ctx.at(now)
    if cap_nano is not None:
        wanted = replace(before, cap_nano=cap_nano)  # validates the cap
        if cap_nano > before.cap_nano:
            _must_fit(wanted, now)
    yield q(
        sql.BUDGET_UPDATE,
        id=budget_id,
        cap=cap_nano,
        soft_pct=soft_pct,
        strict=None if strict_overrun is None else int(strict_overrun),
    )
    if note is not None:
        yield q(sql.BUDGET_SET_NOTE, id=budget_id, note=note)
    after = yield from must_lock(budget_id)
    yield from repair_periods(ctx, after, actor, now)
    yield from renormalise_all_periods(after, now)
    yield from audit(
        ctx,
        now,
        actor,
        "budget.set_cap",
        ("budget", budget_id),
        _budget_json(before),
        _budget_json(after),
    )
    return after


def _must_fit(budget: Budget, now: int) -> None:
    if not fits_int64(budget, now):
        raise ValueError(
            f"the cap plus the grants active at any one time must be at most {MAX_AMOUNT}"
        )


def must_lock(budget_id: str) -> Flow[Budget]:
    budget = yield from lock_budget(budget_id)
    if budget is None:
        raise NotFoundError(f"budget {budget_id} does not exist")
    return budget


def create_grant_flow(  # noqa: PLR0913
    ctx: Ctx,
    *,
    budget_id: str,
    amount_nano: int,
    valid_from: int,
    valid_until: int,
    actor: str,
    reason: str,
    now: int,
) -> Flow[str]:
    before = yield from must_lock(budget_id)
    now = ctx.at(now)
    grant = Grant(amount_nano, valid_from, valid_until)  # validates the amount and the window
    _must_fit(replace(before, grants=(*before.grants, grant)), now)
    grant_id = ctx.new_id()
    yield q(
        sql.GRANT_INSERT,
        id=grant_id,
        budget_id=budget_id,
        amount=amount_nano,
        valid_from=valid_from,
        valid_until=valid_until,
        actor=actor,
        reason=reason,
        now=now,
    )
    after = yield from must_lock(budget_id)  # re-read: now includes the new grant
    yield from renormalise_all_periods(after, now)
    yield from audit(
        ctx,
        now,
        actor,
        "budget.grant",
        ("budget", budget_id),
        None,
        {"grant_id": grant_id, "amount_nano": amount_nano, "valid_until": valid_until},
    )
    return grant_id


def ack_overrun_flow(ctx: Ctx, budget_id: str, actor: str, reason: str, now: int) -> Flow[None]:
    budget = yield from must_lock(budget_id)
    now = ctx.at(now)
    yield q(sql.BUDGET_ACK, id=budget_id)
    yield from audit(
        ctx,
        now,
        actor,
        "overrun.ack",
        ("budget", budget_id),
        {"review_required_at": budget.review_required_at},
        {"reason": reason},
    )


def engage_kill_switch_flow(
    ctx: Ctx, switch: KillSwitch, actor: str, reason: str, now: int
) -> Flow[str]:
    """A switch that could stop nothing is refused, not recorded: whoever engages it reads "engaged"
    (ADR-0040, ADR-0045). Models and providers are config names; the admin API checks those."""
    if switch.target_kind is KillTarget.KEY:
        yield from _a_virtual_key(switch.target_ref)
    if switch.target_kind is KillTarget.SCOPE:
        yield from stoppable_scope(switch.target_ref)
    now = ctx.at(now)
    switch_id = ctx.new_id()
    kind, ref = switch.target_kind.value, switch.target_ref
    yield from audit(
        ctx, now, actor, "kill.set", ("kill_switch", switch_id), None, {"kind": kind, "ref": ref}
    )
    yield from fence_out_holds(
        sql_stops.KILL_INSERT, id=switch_id, kind=kind, ref=ref, reason=reason, actor=actor, now=now
    )
    return switch_id


def _a_virtual_key(key_id: str) -> Flow[None]:
    """Not an unknown key, and not an admin key: a switch stops calls, and an admin key makes none,
    so accepting it would tell an operator in an incident that the key is stopped (ADR-0040).
    Applying it instead would let any `budgets:write` key, a leaked one too, lock the operator's own
    key out of the API that lifts it. A key's kind never changes, so there is nothing to race."""
    rows = yield q(sql_keys.KEY_GET, id=key_id)
    if not rows:
        raise NotFoundError(f"key {key_id} does not exist")
    if s(rows[0], "kind") == KeyKind.ADMIN.value:
        raise ValueError(
            "a kill switch does not stop an admin key: revoke it on the gateway's host with "
            "`spendgate admin-keys revoke KEY_ID --local`"
        )


def lift_kill_switch_flow(ctx: Ctx, switch_id: str, actor: str, now: int) -> Flow[None]:
    if not (yield q(sql_stops.KILL_GET, id=switch_id)):
        raise NotFoundError(f"kill switch {switch_id} does not exist")
    now = ctx.at(now)
    yield from audit(ctx, now, actor, "kill.lift", ("kill_switch", switch_id), None, None)
    yield from fence_out_holds(sql_stops.KILL_LIFT, id=switch_id, now=now)


def disable_scope_flow(ctx: Ctx, scope_id: str, actor: str, now: int) -> Flow[None]:
    """A disabled scope refuses every hold whose chain contains it (ADR-0003)."""
    yield from stoppable_scope(scope_id)
    now = ctx.at(now)
    yield from audit(
        ctx, now, actor, "scope.disable", ("scope", scope_id), None, {"disabled_at": now}
    )
    yield from fence_out_holds(sql.SCOPE_DISABLE, id=scope_id, now=now)


def delete_budget_flow(ctx: Ctx, budget_id: str, actor: str, now: int) -> Flow[None]:
    """Soft delete: the budget stops applying; history and in-flight holds stay settleable."""
    yield from must_lock(budget_id)
    now = ctx.at(now)
    yield q(sql.BUDGET_DISABLE, id=budget_id, now=now)
    yield from audit(
        ctx, now, actor, "budget.delete", ("budget", budget_id), None, {"disabled_at": now}
    )


def currency_flow(currency: str) -> Flow[None]:
    """Record the ledger currency on first open; refuse a different one afterwards."""
    yield q(sql.META_INIT, currency=currency)
    stored = s((yield q(sql.META_GET))[0], "value")
    if stored != currency:
        raise CurrencyMismatch(f"ledger currency is {stored}, opened with {currency}")


def add_key_record_flow(key_id: str, scope_id: str, now: int) -> Flow[None]:
    """Idempotent: a key id that exists (made by a racing process) is left as it is."""
    if (yield q(sql_keys.KEY_GET, id=key_id)):
        return
    scope = yield q(sql.SCOPE_GET, id=scope_id)
    if scope and scope[0]["kind"] == ScopeKind.SESSION.value:
        raise ValueError("a key cannot be on a session scope; use the scope the session is under")
    yield q(sql.KEY_INSERT, id=key_id, scope_id=scope_id, now=now)


# --- reads -----------------------------------------------------------------------------------


def budget_totals_flow(budget: Budget, now: int) -> Flow[BudgetTotals]:
    """One budget's current period row (zeros when nothing was spent) with its effective cap."""
    start = period_start(budget.period, now)
    found = yield q(sql.PERIOD_GET, budget_id=budget.id, period_start=start)
    return totals_of(budget, now, found[0] if found else {})


def totals_of(budget: Budget, now: int, p: Row) -> BudgetTotals:
    """`p` is the budget's row for the current period, empty when it has none."""
    return BudgetTotals(
        budget.id,
        period_start(budget.period, now),
        effective_cap(budget, now),
        _n(p, "spent_nano"),
        _n(p, "held_nano"),
        _n(p, "overrun_nano"),
        _n(p, "excess_nano"),
        _n(p, "calls_count"),
        budget.review_required_at,
    )


def totals_flow(scope_id: str, now: int) -> Flow[tuple[BudgetTotals, ...]]:
    """A report of the scope's budgets. No row locks: a report must never queue behind holds."""
    out: list[BudgetTotals] = []
    for row in (yield q(sql.BUDGETS_OF_SCOPE, scope=scope_id)):
        budget = yield from read_budget(s(row, "id"))
        if budget is not None:  # gone between the two reads: not reported
            out.append((yield from budget_totals_flow(budget, now)))
    return tuple(out)


def _n(row: Row, key: str) -> int:
    return nano(row, key) if row else 0


def scope_row(r: Row) -> ScopeRow:
    return ScopeRow(
        s(r, "id"),
        ScopeKind(s(r, "kind")),
        r["parent_id"] if isinstance(r["parent_id"], str) else None,
        s(r, "name"),
        s(r, "path"),
        i(r, "step_count"),
        oi(r, "max_steps"),
        oi(r, "started_at"),
        oi(r, "last_activity_at"),
        oi(r, "closed_at"),
        r["closed_reason"] if isinstance(r["closed_reason"], str) else None,
        i(r, "created_at"),
        r["display_name"] if isinstance(r["display_name"], str) else None,
        oi(r, "max_seconds"),
    )


def get_scope_flow(scope_id: str) -> Flow[ScopeRow | None]:
    rows = yield q(sql.SCOPE_GET, id=scope_id)
    return scope_row(rows[0]) if rows else None
