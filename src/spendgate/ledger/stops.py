"""What stops a call whatever its budgets: a disabled scope or a kill switch (ADR-0045).

The hold asks twice. First without a lock, so that a stopped call costs little; then behind the
fence (`sql_stops.STOP_FENCE_HOLD`), once every other lock it needs is granted. Engaging a switch or
disabling a scope takes the other side of the fence, so of the two that commits second has seen the
first: no hold commits after a switch did without having seen it, however long it waited.
"""

from spendgate.core.budgets import ScopeKind
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.policy import KillSwitch, KillTarget, matching_kill_switch
from spendgate.ledger import sql, sql_stops
from spendgate.ledger.common import s
from spendgate.ledger.port import HoldRequest, NotFoundError, Refused, StopQuery
from spendgate.ledger.scope_chain import Link, forbidden, key_chain
from spendgate.ledger.sql import Flow, Row, Stmt, Value, q

_RESTARTED = (
    "this session was restarted after it went idle and its calls had ended; name the running one "
    "by its path, or stop its key or the scope above it"
)


def fenced(leaf_id: str) -> tuple[Stmt, Stmt, Stmt]:
    """The fence, then what is in force behind it: the switches and the chain from `leaf_id`."""
    return q(sql_stops.STOP_FENCE_HOLD), q(sql_stops.KILL_ACTIVE), q(sql.CHAIN, leaf=leaf_id)


def stopped(
    req: HoldRequest | StopQuery, chain: list[Link], kills: list[Row], lineage: tuple[str, ...]
) -> Refused | None:
    """Any `disabled_at` counts, whatever its time: the caller's clock may be behind the one that
    disabled the scope, and a hold's `now` is older than the locks it waited for."""
    for scope in chain:
        if scope.disabled_at is not None:
            return forbidden("scope_disabled", f"Scope {scope.path} is disabled.", scope.path)
    hit = matching_kill_switch(
        switches_of(kills),
        req.key,
        [c.id for c in chain],
        req.model,
        req.providers,
        key_lineage=lineage,
        route_keys=req.route_keys,
    )
    if hit is None:
        return None
    message = f"A {hit.target_kind.value} kill switch applies."
    return Refused(Refusal(ErrorCode.KILL_SWITCH, message))


def stopped_flow(query: StopQuery) -> Flow[Refused | None]:
    """The hold's first stop check, without a lock and without a hold (`MoneyLedger.stopped`)."""
    chain_rows, kill_rows, lineage_rows = yield from sql.batch(
        q(sql.CHAIN, leaf=query.key.scope_id),
        q(sql_stops.KILL_ACTIVE),
        q(sql.KEY_LINEAGE, id=query.key.id),
    )
    lineage = tuple(s(r, "id") for r in lineage_rows if s(r, "id") != query.key.id)
    chain = key_chain(query.key.scope_id, chain_rows)
    if isinstance(chain, Refused):
        return chain
    return stopped(query, chain, kill_rows, lineage)


def switches_of(rows: list[Row]) -> tuple[KillSwitch, ...]:
    return tuple(KillSwitch(KillTarget(s(r, "target_kind")), s(r, "target_ref")) for r in rows)


def stoppable_scope(scope_id: str) -> Flow[None]:
    """Lock a scope a switch or a disable is about to name; refuse one it could not stop.

    An idle session's next call gives it a new row under its old name, once none of its calls is
    open or ended lately (ADR-0050). The old row then belongs to no new call, so a stop on it would
    leave the session running. One on the new row reaches the old one too
    (`SESSIONS_STOPPED_BY_NAME`), in case a call of it is still open, which can no longer normally
    happen. The lock decides between the two: whoever is second sees what the first did.
    """
    rows = yield q(sql_stops.SCOPE_STOP_LOCK, id=scope_id)
    if not rows:
        raise NotFoundError(f"scope {scope_id} does not exist")
    if rows[0]["kind"] == ScopeKind.SESSION.value and "#" in s(rows[0], "name"):
        raise ValueError(_RESTARTED)


def fence_out_holds(write: str, **params: Value) -> Flow[None]:
    """A flow's last write: one that starts or ends a stop, with the fence and the COMMIT in one
    batch. Every hold waits while the fence is taken, so it is never held over a round trip to us,
    let alone over a process that has paused."""
    yield from sql.finish(q(write, **params), q(sql_stops.STOP_FENCE_WRITE))
