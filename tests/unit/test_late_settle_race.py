"""The late settle that loses a race, step by step and without a server.

On Postgres the same interleaving needs a second connection that holds the row locks and commits
while this settle waits for them; SQLite serialises writers, so it cannot happen there.
"""

from spendgate.core.outcomes import Outcome, ReservationState
from spendgate.ledger import sql
from spendgate.ledger.port import AttemptRecord
from spendgate.ledger.settle_flow import settle_flow
from spendgate.ledger.sql import Batch, Row, Stmt

HELD, OURS, WINNERS = 1_000, 1_800, 2_500
BUDGET: Row = {
    "id": "b1",
    "scope_id": "s1",
    "period": "month",
    "cap_nano": 1_000_000,
    "soft_pct": 80,
    "model_filter": None,
    "strict_overrun": 1,
    "review_required_at": None,
    "disabled_at": None,
}
_EMPTY = {
    sql.RES_SETTLE,  # already terminal
    sql.CALL_LATE,  # already rewritten by the winner
    sql.ITEM_GRANTS,
    sql.ITEM_PERIODS,
}


class LostRace:
    """A ledger where another late settle commits right after this one read the sweeper's row."""

    def __init__(self) -> None:
        self.charged = HELD  # the reservation's charge: the swept hold, until the winner commits

    def rows(self, stmt: Stmt) -> list[Row]:
        if stmt.sql == sql.RES_GET:
            return [{"state": "expired", "charged_nano": self.charged}]
        if stmt.sql == sql.ITEMS_OF:
            return [{"budget_id": "b1", "period_start": 0, "held_nano": HELD}]
        if stmt.sql == sql.ITEM_BUDGETS_LOCK:
            return [BUDGET]
        if stmt.sql == sql.CALL_SWEEPER_ROW:
            self.charged = WINNERS
            return [{"attempt": 1}]
        assert stmt.sql in _EMPTY, stmt.sql
        return []


def test_m04_a_late_settle_that_loses_the_race_reports_what_the_winner_kept() -> None:
    """The charge it read first (the swept hold) is stale by then: it must read it again."""
    ledger, done = LostRace(), None
    flow = settle_flow("A", OURS, (AttemptRecord(1, "p", "d", "x", Outcome.OK, OURS, 0, 1),), 1)
    step = next(flow)
    while done is None:
        rows: list[Row] = []
        if isinstance(step, Batch):
            step.results.extend(ledger.rows(stmt) for stmt in step.stmts)
        elif isinstance(step, Stmt):
            rows = ledger.rows(step)
        try:
            step = flow.send(rows)
        except StopIteration as end:
            done = end.value
    assert (done.applied, done.state) == (False, ReservationState.EXPIRED)
    assert (done.charged_nano, done.total_nano) == (0, WINNERS)
