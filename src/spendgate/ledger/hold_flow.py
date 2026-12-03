"""The admission transaction (ledger-state-machine.md, "Admission"): one flow for both backends."""

from dataclasses import dataclass, replace

from spendgate.core.budgets import (
    Admission,
    AlertKind,
    Budget,
    BudgetAlert,
    Period,
    PeriodState,
    ScopeKind,
    check_admission,
    effective_cap,
    period_start,
)
from spendgate.core.errors import ErrorCode, LimitName, Refusal
from spendgate.core.policy import model_filter_matches
from spendgate.core.sessions import (
    SessionAction,
    SessionState,
    gate_session,
    refuse_unstorable,
    restart_cutoff,
    session_path,
)
from spendgate.ledger import sql, sql_stops
from spendgate.ledger.common import (
    HOUR_MS,
    Ctx,
    budget_alert,
    budget_from,
    i,
    normalise_budgets,
    oi,
    period_state,
    s,
)
from spendgate.ledger.port import (
    BudgetRoom,
    ConflictError,
    Held,
    HeldItem,
    HoldRequest,
    LedgerError,
    Refused,
)
from spendgate.ledger.scope_chain import (
    Link,
    broken,
    budget_rows,
    forbidden,
    key_chain,
    session_chain,
    whole,
)
from spendgate.ledger.sql import Flow, Row, Tx, q
from spendgate.ledger.stops import fenced, stopped


@dataclass(frozen=True, slots=True)
class _Session:
    scope: Link
    existed: bool  # False = created in this transaction, so a rollback removes it
    renamed: Row | None = None  # the row an idle restart renamed in this transaction


type _Locked = tuple[Budget, int, PeriodState]  # budget, period start, state
type _Check = tuple[Budget, int, PeriodState, Admission]  # budget, period start, state, verdict


def hold_flow(ctx: Ctx, req: HoldRequest) -> Flow[Held | Refused]:
    """Check kill switches, the session and every budget, then insert the hold, atomically.

    Locks are taken in the documented order: the key row and session scope row (a session call),
    then budget rows ascending, then the stop fence. The switches and disabled scopes are read again
    behind that fence: one that committed while this hold waited for a lock stops it (M-29).
    Any refusal rolls back the whole hold (no step, no session row, no partial hold). The reads
    that need no lock go in one batch, the budget locks in a second, the writes with the COMMIT.
    """
    if req.worst_nano < 0:
        raise ValueError("worst_nano must not be negative")
    exists, chain_rows, kill_rows, lineage_rows = yield from sql.batch(
        q(sql.RES_EXISTS, id=req.request_id),
        q(sql.CHAIN, leaf=req.key.scope_id),
        q(sql_stops.KILL_ACTIVE),
        q(sql.KEY_LINEAGE, id=req.key.id),
    )
    if exists:
        raise ConflictError(f"reservation {req.request_id} already exists")
    lineage = tuple(s(r, "id") for r in lineage_rows if s(r, "id") != req.key.id)
    chain = _open_chain(req, chain_rows, kill_rows, lineage)
    if isinstance(chain, Refused):
        return chain
    session: _Session | None = None
    if req.session is not None:
        entered = yield from _enter_session(ctx, req, chain[0], lineage)
        if isinstance(entered, Refused):
            return entered
        session, chain, chain_rows = entered
    leaf = chain[0]
    scopes = {c.id: c for c in chain}
    owners = _budget_owners(req, budget_rows(chain_rows))
    locked, kills, fresh = yield from _lock_budgets(req, owners, scopes, leaf)
    if (no := _stopped_behind_fence(req, _ends(leaf, session), kills, fresh, lineage)) is not None:
        yield Tx.ROLLBACK  # drop a session row created above
        return no
    if not any(_shared(budget, scopes) for budget, _, _ in locked):
        # No limit at all, or only a session's own budget, which the key's writer sets: fail
        # closed (ADR-0003, ADR-0030). A session budget narrows a shared one, never stands in.
        yield Tx.ROLLBACK  # drop a session row created above
        return forbidden("no_budget", "No active budget applies to this key.", leaf.path)
    checks: list[_Check] = []
    for budget, start, state in locked:
        verdict = check_admission(budget, state, req.worst_nano, req.now, ctx.currency)
        if verdict.refusal is not None:
            return (yield from _refuse(req, verdict.refusal, list(owners), session))
        checks.append((budget, start, state, verdict))
    held = yield from _admit(req, chain, session, checks)
    return replace(held, key_lineage=lineage)


def _open_chain(
    req: HoldRequest, rows: list[Row], kills: list[Row], lineage: tuple[str, ...]
) -> list[Link] | Refused:
    """The key's whole chain, with nothing on it that stops the call."""
    chain = key_chain(req.key.scope_id, rows)
    if isinstance(chain, Refused):
        return chain
    return stopped(req, chain, kills, lineage) or chain


def _ends(leaf: Link, session: _Session | None) -> list[Link]:
    """The leaf, then the row an idle restart renamed: a switch written without that row's lock (by
    hand, or by an instance of 0.6.1 or older) may have committed on it after the first read."""
    old = session.renamed if session is not None else None
    return [leaf] if old is None else [leaf, Link(s(old, "id"), ScopeKind.SESSION, leaf.path)]


def _stopped_behind_fence(
    req: HoldRequest, ends: list[Link], kills: list[Row], rows: list[Row], lineage: tuple[str, ...]
) -> Refused | None:
    chain = whole(rows)
    if chain is None or chain[0].id != ends[0].id:
        return broken()
    return stopped(req, [*ends[1:], *chain], kills, lineage)


def _enter_session(
    ctx: Ctx, req: HoldRequest, parent: Link, lineage: tuple[str, ...]
) -> Flow[tuple[_Session, list[Link], list[Row]] | Refused]:
    """Admit the session, then read the chain again from its scope: that adds its own budget."""
    session = yield from _admit_session(ctx, req, parent, lineage)
    if isinstance(session, Refused):
        return session
    rows = yield q(sql.CHAIN, leaf=session.scope.id)
    chain = session_chain(session.scope.id, parent.id, rows)
    if chain is None:
        yield Tx.ROLLBACK  # drop a session row created above
        return broken()
    return session, chain, rows


def _shared(budget: Budget, scopes: dict[str, Link]) -> bool:
    """A budget on a known, non-session scope of the chain (an unknown owner never counts)."""
    owner = scopes.get(budget.scope_id)
    return owner is not None and owner.kind is not ScopeKind.SESSION


def _lock_budgets(
    req: HoldRequest, owners: dict[str, tuple[str, Period]], scopes: dict[str, Link], leaf: Link
) -> Flow[tuple[list[_Locked], list[Row], list[Row]]]:
    """Lock the key row as the reservation's foreign key will, so that nothing is left to wait for
    behind the fence; lock each enabled budget (ascending id), read its grants and current period;
    then take the stop fence and read the switches and the chain again. One batch.

    The period start comes from the budget's period, which never changes once it is created.
    """
    stmts = [q(sql.KEY_SHARE_LOCK, id=req.key.id)]  # what the insert's foreign key will lock
    for budget_id, (_, period) in owners.items():
        start = period_start(period, req.now)
        stmts += [
            q(sql.BUDGET_LOCK, id=budget_id),
            q(sql.GRANTS_OF, id=budget_id),
            q(sql.PERIOD_ENSURE_LIVE, budget_id=budget_id, period_start=start),
            q(sql.PERIOD_GET, budget_id=budget_id, period_start=start),
        ]
    results = yield from sql.batch(*stmts, *fenced(leaf.id))
    out: list[_Locked] = []
    for n, (scope_id, _) in enumerate(owners.values()):
        rows, grants, _, found = results[4 * n + 1 : 4 * n + 5]
        if not rows or rows[0]["disabled_at"] is not None:
            continue  # deleted or disabled since the chain was read: not a limit any more
        owner = scopes.get(scope_id)
        budget = budget_from(rows[0], grants, (owner.kind, owner.path) if owner else None)
        start = period_start(budget.period, req.now)
        if not found or i(found[0], "period_start") != start:  # unreachable; never guess
            raise LedgerError(f"budget {budget.id}: no period row for {start}")
        out.append((budget, start, period_state(found[0])))
    return out, results[-2], results[-1]


def _budget_owners(req: HoldRequest, rows: list[Row]) -> dict[str, tuple[str, Period]]:
    """Budget id -> (owning scope id, period), ascending by id: the chain plus any budget the plan
    names."""
    wanted: dict[str, tuple[str, Period]] = {}
    for row in rows:
        pattern = row["model_filter"]
        if pattern is None or (
            isinstance(pattern, str) and model_filter_matches(pattern, req.model)
        ):
            wanted[s(row, "budget_id")] = (s(row, "id"), Period(s(row, "period")))
    if req.plan is not None:
        for planned in req.plan.budgets:  # a stale plan may add a budget, never remove one
            budget = planned.budget
            wanted.setdefault(budget.id, (budget.scope_id, budget.period))
    return dict(sorted(wanted.items()))


# --- sessions --------------------------------------------------------------------------------


def _state_of(row: Row) -> SessionState:
    reason = row["closed_reason"]
    return SessionState(
        i(row, "started_at"),
        i(row, "last_activity_at"),
        i(row, "step_count"),
        oi(row, "max_steps"),
        oi(row, "max_seconds"),
        oi(row, "idle_seconds"),
        oi(row, "closed_at"),
        LimitName(reason) if isinstance(reason, str) else None,
    )


def _admit_session(
    ctx: Ctx, req: HoldRequest, parent: Link, lineage: tuple[str, ...]
) -> Flow[_Session | Refused]:
    defaults = req.key.session_defaults
    if defaults is None or req.session is None:
        raise ValueError("a session needs a key with session_defaults")
    path = session_path(parent.path, req.key.id, req.session)
    prefix = f"{req.key.id}:"
    # The key lock comes first: under it the count cannot go stale before this hold inserts its
    # session, and a hold racing to create the same session finds it (Postgres; SQLite has one
    # writer). One round trip; the statements still run in this order.
    _, found, count, kills = yield from sql.batch(
        q(sql.SESSION_KEY_LOCK, id=req.key.id),
        q(sql.SCOPE_BY_PATH, path=path),
        q(
            sql.SESSION_NEW_COUNT,
            parent=parent.id,
            plen=len(prefix),
            prefix=prefix,
            since=req.now - HOUR_MS,
        ),
        q(sql_stops.KILL_ACTIVE),  # under the session's lock, which a switch on it takes too
    )
    old = found[0] if found else None
    if old is not None and (no := _old_stopped(req, old, path, kills, lineage)) is not None:
        return no  # before the gate: an idle session must not restart out of its switch
    state = _state_of(old) if old else None
    active = yield from _active(old, state, req.now)
    decision = gate_session(defaults, state, req.now, i(count[0], "n"), active=active)
    if decision.refusal is not None:
        limit = LimitName(str(decision.refusal.details["limit"]))
        # A new-session rate refusal never closes the (idle, restartable) session.
        if old is not None and old["closed_at"] is None and limit is not LimitName.NEW_SESSIONS:
            yield from close_if_final(s(old, "id"), limit, req.now)
        return Refused(decision.refusal)
    if decision.action is SessionAction.CONTINUE:
        if old is None:  # CONTINUE only follows an existing row
            raise LedgerError("session state machine: CONTINUE without a session row")
        return _Session(Link(s(old, "id"), ScopeKind.SESSION, path), existed=True)
    if (refusal := refuse_unstorable(defaults)) is not None:
        return Refused(refusal)  # nothing written: the session of this name stays as it was
    if decision.action is SessionAction.RESTART:
        if old is None:
            raise LedgerError("session state machine: RESTART without a session row")
        yield q(sql.SESSION_RENAME, id=s(old, "id"), now=req.now, suffix=str(i(old, "started_at")))
    new = decision.new_state
    if new is None:  # CREATE and RESTART always carry a fresh state
        raise LedgerError("session state machine: no new session state to create")
    scope = yield from _create_session(ctx, req, parent, path, new)
    return _Session(scope, existed=False, renamed=old)  # CREATE: no row, so None


def _old_stopped(
    req: HoldRequest, old: Row, path: str, kills: list[Row], lineage: tuple[str, ...]
) -> Refused | None:
    """The stop on the session row itself, read before the gate decides anything about it."""
    link = Link(s(old, "id"), ScopeKind.SESSION, path, oi(old, "disabled_at"))
    return stopped(req, [link], kills, lineage)


def _active(old: Row | None, state: SessionState | None, now: int) -> Flow[bool]:
    """Whether an idle-looking session still has a call in flight or one that ended lately.

    Read only when a restart is due, under the key lock that every hold of the session takes
    first. A settle racing this read leaves its call in flight or just ended: either one counts.
    """
    if old is None or state is None or (since := restart_cutoff(state, now)) is None:
        return False
    found = yield q(sql.SESSION_ACTIVE, id=s(old, "id"), since=since)
    return i(found[0], "n") > 0


def _create_session(
    ctx: Ctx, req: HoldRequest, parent: Link, path: str, new: SessionState
) -> Flow[Link]:
    """Insert the session row (limits copied from the key) and its own budget, if any."""
    scope_id = ctx.new_id()
    yield q(
        sql.SCOPE_INSERT,
        id=scope_id,
        kind=ScopeKind.SESSION.value,
        parent_id=parent.id,
        name=f"{req.key.id}:{req.session}",
        path=path,
        now=req.now,
        max_steps=new.max_steps,
        max_seconds=new.max_seconds,
        idle_seconds=new.idle_seconds,
        started_at=new.started_at,
        last_activity_at=new.last_activity_at,
    )
    budget = req.key.session_defaults.budget_nano if req.key.session_defaults else None
    if budget is not None:
        yield q(
            sql.BUDGET_INSERT,
            id=ctx.new_id(),
            scope_id=scope_id,
            period="none",
            cap=budget,
            soft_pct=80,
            model_filter=None,
            strict=1,
            note=None,
            now=req.now,
        )
    return Link(scope_id, ScopeKind.SESSION, path)


def close_if_final(scope_id: str, limit: LimitName, now: int) -> Flow[None]:
    """Close a session that hit a limit, unless another of its requests is still in flight.

    A pending request may still be released, which refunds its step and hold (scenario 9), so
    steps and budget limits are final only when nothing is pending. Time cannot be refunded.
    """
    yield q(sql.SCOPE_LOCK, id=scope_id)
    if limit is not LimitName.TIME:
        pending = yield q(sql.SESSION_ACTIVE, id=scope_id, since=None)
        if i(pending[0], "n") > 0:
            return
    yield q(sql.SESSION_CLOSE, id=scope_id, now=now, reason=limit.value)


# --- outcome of the budget loop --------------------------------------------------------------


def _refuse(
    req: HoldRequest, refusal: Refusal, budget_ids: list[str], session: _Session | None
) -> Flow[Refused]:
    """Roll the hold back, then persist what must outlive a refusal in its own transaction.

    That is the recorded `excess` (A1: normalise_chain) and a session that hit its own budget.
    """
    yield Tx.ROLLBACK
    yield Tx.BEGIN
    own_budget = refusal.code is ErrorCode.SESSION_LIMIT_REACHED
    if own_budget and session is not None and session.existed:
        yield from close_if_final(session.scope.id, LimitName.BUDGET, req.now)
    yield from normalise_budgets(budget_ids, req.now)
    yield Tx.COMMIT
    return Refused(refusal)


def _admit(
    req: HoldRequest, chain: list[Link], session: _Session | None, checks: list[_Check]
) -> Flow[Held]:
    """Book the hold on every budget and insert the reservation, sent with the COMMIT."""
    items = tuple(HeldItem(b.id, start, req.worst_nano) for b, start, _, _ in checks)
    alerts: list[BudgetAlert] = []
    for budget, start, _, verdict in checks:  # read first: nothing may follow the last writes
        if (warning := verdict.warning) is not None:  # soft_alerted_at keeps it once per period
            used, cap = warning.used_nano, warning.effective_cap_nano
            alerts.append(
                (yield from budget_alert(AlertKind.SOFT_THRESHOLD, budget, start, used, cap))
            )
    lease_until = req.now + req.lease_ms
    session_id = session.scope.id if session else None
    yield from sql.finish(*_hold_writes(req, chain[0].id, session_id, checks, lease_until))
    warnings = tuple(v.warning for _, _, _, v in checks if v.warning is not None)
    rooms = tuple(
        BudgetRoom(
            b.id,
            b.scope_id,
            effective_cap(b, req.now) - p.spent_nano - p.held_nano - req.worst_nano,
        )
        for b, _, p, _ in checks
    )
    ids = tuple(c.id for c in chain)
    return Held(req.request_id, lease_until, items, session_id, ids, warnings, tuple(alerts), rooms)


def _hold_writes(
    req: HoldRequest, leaf_id: str, session_id: str | None, checks: list[_Check], lease: int
) -> list[sql.Stmt]:
    """`H += worst` on every budget, the reservation, its items and the session step."""
    writes = [
        q(
            sql.PERIOD_HOLD,
            budget_id=budget.id,
            period_start=start,
            worst=req.worst_nano,
            excess=verdict.excess_nano,
            soft=req.now if verdict.warning is not None else None,
        )
        for budget, start, _, verdict in checks
    ]
    writes.append(
        q(
            sql.RES_INSERT,
            id=req.request_id,
            owner=req.instance,
            lease=lease,
            key_id=req.key.id,
            scope_id=leaf_id,
            session_id=session_id,
            meta=req.meta.to_json(),
            now=req.now,
        )
    )
    writes += [
        q(
            sql.ITEM_INSERT,
            id=req.request_id,
            budget_id=b.id,
            period_start=start,
            held=req.worst_nano,
        )
        for b, start, _, _ in checks
    ]
    if session_id is not None:
        writes.append(q(sql.SESSION_TOUCH, id=session_id, now=req.now))
    return writes
