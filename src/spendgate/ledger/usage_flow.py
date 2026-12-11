"""Flows for usage reports and retention. Each retention batch is its own transaction."""

import json

from spendgate.ledger import sql
from spendgate.ledger import sql_retention as retention
from spendgate.ledger.common import s
from spendgate.ledger.port import NotFoundError
from spendgate.ledger.sql import Flow, Row, q
from spendgate.ledger.usage import (
    UsageQuery,
    UsageRangeError,
    UsageResult,
    UsageRow,
    build,
    decode_row,
    retention_boundary,
)


def _stored_boundary() -> Flow[int]:
    rows = yield q(retention.RETENTION_GET)
    return int(s(rows[0], "value")) if rows else 0


def _sum_rows(rows: list[UsageRow]) -> UsageRow:
    outcomes: dict[str, int] = {}
    for row in rows:
        for name, count in row.outcomes.items():
            outcomes[name] = outcomes.get(name, 0) + count
    return UsageRow(
        group={},
        calls=sum(r.calls for r in rows),
        tokens_in=sum(r.tokens_in for r in rows),
        tokens_out=sum(r.tokens_out for r in rows),
        tokens_cached=sum(r.tokens_cached for r in rows),
        tokens_cache_write=sum(r.tokens_cache_write for r in rows),
        tokens_cache_write_5m=sum(r.tokens_cache_write_5m for r in rows),
        tokens_cache_write_1h=sum(r.tokens_cache_write_1h for r in rows),
        tokens_reasoning=sum(r.tokens_reasoning for r in rows),
        audio_ms=sum(r.audio_ms for r in rows),
        characters=sum(r.characters for r in rows),
        cost_nano=sum(r.cost_nano for r in rows),
        outcomes=outcomes,
        cache_hits=sum(r.cache_hits for r in rows),
    )


def usage_flow(
    query: UsageQuery,
    currency: str,
    now: int,
    retention_days: int | None,
    *,
    exact: bool = False,
) -> Flow[UsageResult]:
    # The floor is what retention already deleted, or what a configured retention is about to.
    floor = yield from _stored_boundary()
    if retention_days is not None:
        floor = max(floor, retention_boundary(now, retention_days))
    if query.since is not None and query.since < floor:
        raise UsageRangeError(query.since, floor)
    since = query.since if query.since is not None else (floor or None)
    scope_path: str | None = None
    if query.filters.scope is not None:
        found = yield q(retention.SCOPE_REF, ref=query.filters.scope)
        if not found:
            raise NotFoundError(f"scope {query.filters.scope} does not exist")
        scope_path = s(found[0], "path")
    effective = UsageQuery(
        query.group_by, since, query.until, query.filters, query.basis, query.limit, query.offset
    )
    grouped: list[Row] = []
    if query.group_by:
        grouped = yield build(effective, scope_path, grouped=True, exact=exact)
    rows = [decode_row(r, query.group_by) for r in grouped]
    has_more = len(rows) > query.limit
    rows = rows[: query.limit]
    if query.group_by and not has_more and not query.offset and "tag" not in query.group_by:
        total = _sum_rows(rows)  # the groups partition the calls: no second scan needed
    else:
        whole = yield build(effective, scope_path, grouped=False, exact=exact)
        total = decode_row(whole[0], ())
    return UsageResult(
        currency=currency,
        basis=query.basis,
        since=since,
        until=query.until,
        rows=tuple(rows) if query.group_by else (total,),
        total=total,
        has_more=has_more,
        tags_overlap="tag" in query.group_by,
    )


def boundary_flow(boundary: int) -> Flow[None]:
    """Recorded before any deletion, so usage refuses the window while it is being cut."""
    yield q(retention.RETENTION_SET, boundary=str(boundary))


def calls_batch_flow(boundary: int, n: int) -> Flow[int]:
    return len((yield q(retention.CALLS_PURGE, boundary=boundary, n=n)))


def reservations_batch_flow(boundary: int, n: int) -> Flow[int]:
    old = yield q(retention.RES_OLD, boundary=boundary, n=n)
    ids = json.dumps([s(row, "id") for row in old])
    yield q(retention.RES_ITEMS_PURGE, ids=ids)  # items first: they reference rows
    yield q(retention.RES_PURGE, ids=ids)
    return len(old)


def sessions_batch_flow(boundary: int, n: int) -> Flow[int]:
    """Delete up to `n` closed sessions with their budgets, periods, grants and reservations."""
    ids = yield q(retention.SESSIONS_OLD, boundary=boundary, n=n)
    return (yield from _purge_sessions(ids, retention.SESSION_STILL_OLD, boundary))


def sessions_over_flow(boundary: int, n: int, after: str) -> Flow[tuple[list[str], int]]:
    """The same for sessions that are over and that no call closed, in id order past `after`: the
    ids read, for the next page, and how many were deleted."""
    ids = yield q(retention.SESSIONS_OVER, boundary=boundary, n=n, after=after)
    purged = yield from _purge_sessions(ids, retention.SESSION_STILL_OVER, boundary)
    return [s(row, "id") for row in ids], purged


def _purge_sessions(ids: list[Row], still: str, boundary: int) -> Flow[int]:
    purged = 0
    for row in ids:
        session = s(row, "id")
        locked, kept = yield from sql.batch(
            q(retention.SESSION_PURGE_LOCK, id=session),
            q(still, id=session, boundary=boundary),
        )
        if not (locked and kept):
            continue
        purged += 1
        for statement in retention.SESSION_PURGE:
            yield q(statement, id=session)
    return purged
