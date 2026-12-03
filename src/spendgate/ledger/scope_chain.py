"""The scope chain of a call: the key's scope (or its session) up to the org, whole or refused.

Budgets, scope kill switches and disabled scopes are found by walking the chain, so a walk that
stops early lets a call escape every rule above the cut. One statement reads the links
and their budgets together, and `whole` proves the links reach the org; a chain that is cut short,
out of order or circular is no chain, and the call is refused (ADR-0041).
"""

from dataclasses import dataclass
from itertools import pairwise

from spendgate.core.budgets import ScopeKind
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.ledger.common import oi, s
from spendgate.ledger.port import NotFoundError, Refused
from spendgate.ledger.sql import Row

_RANK = {kind: n for n, kind in enumerate(ScopeKind)}  # org first, session last


@dataclass(frozen=True, slots=True)
class Link:
    id: str
    kind: ScopeKind
    path: str
    disabled_at: int | None = None


def forbidden(reason: str, message: str, scope: str | None = None) -> Refused:
    """`scope` is shown to the caller: never the path of another key's session."""
    details = {"reason": reason} if scope is None else {"reason": reason, "scope": scope}
    return Refused(Refusal(ErrorCode.FORBIDDEN, message, None, details))


def links_of(rows: list[Row]) -> list[Row]:
    """One row per link, nearest first: `sql.CHAIN` repeats a link for each of its budgets."""
    return [r for n, r in enumerate(rows) if n == 0 or r["depth"] != rows[n - 1]["depth"]]


def whole(rows: list[Row]) -> list[Link] | None:
    """The links from leaf to org, or None unless the walk reached an org with no parent and each
    scope sits strictly below its parent (org > project > service > user > session)."""
    found = links_of(rows)
    kinds = [_RANK[ScopeKind(s(r, "kind"))] for r in found]
    ordered = all(lower > upper for lower, upper in pairwise(kinds))
    if not found or found[-1]["parent_id"] is not None or kinds[-1] != 0 or not ordered:
        return None
    return [
        Link(s(r, "id"), ScopeKind(s(r, "kind")), s(r, "path"), oi(r, "disabled_at")) for r in found
    ]


def key_chain(leaf_id: str, rows: list[Row]) -> list[Link] | Refused:
    """The chain of a key's own scope. A key on a session scope never spends: sessions belong to
    one key, and letting them nest is what pushed the org out of reach."""
    if not rows:
        raise NotFoundError(f"scope {leaf_id} does not exist")
    if rows[0]["kind"] == ScopeKind.SESSION.value:
        message = "This key is on a session scope, which no call may use; issue a new key."
        return forbidden("key_on_session", message)
    return whole(rows) or broken()


def session_chain(session_id: str, parent_id: str, rows: list[Row]) -> list[Link] | None:
    """The chain of a call's session, which must hang from the key's own scope."""
    chain = whole(rows)
    if chain is None or [c.id for c in chain[:2]] != [session_id, parent_id]:
        return None
    return chain


def broken() -> Refused:
    message = "The scope chain of this key cannot be read in full; no call is admitted."
    return forbidden("scope_chain", message)


def budget_rows(rows: list[Row]) -> list[Row]:
    """The budgets of the chain's links (id, owner, model filter, period)."""
    return [r for r in rows if r["budget_id"] is not None]
