"""Every transition locks budgets in the same order, whatever the database's collation (T-LED-10).

Admission sorts budget ids in the application, by code point. A linguistic collation sorts them
otherwise (`a` before `B`), so a statement that leaves the order to the database would take the
locks the other way round and deadlock with a hold. The default collation of this test's columns is
replaced, so it does not depend on how the server was set up. Which lock a transition takes first
is seen from outside: it waits for `B`, held by the test, and `a` must still be free.
"""

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import psycopg
import pytest

from spendgate.core.budgets import Period
from spendgate.core.outcomes import Outcome
from spendgate.ledger.common import normalise_budgets
from spendgate.ledger.port import SweepResult
from spendgate.ledger.sql import BUDGET_LOCK, Stmt
from tests.contract.rig import LEASE_MS, T0, E, World, attempt
from tests.contract.test_postgres_repair_race import Race, race

__all__ = ["race"]  # a fixture
pytestmark = pytest.mark.postgres
FIRST, SECOND = "B", "a"  # ascending by code point; a linguistic collation puts `a` first
LATER = T0 + LEASE_MS + 1


def linguistic(race: Race) -> World:
    """Two budgets on one chain, in a schema whose ids sort linguistically."""
    for table, column in (
        ("budgets", "id"),
        ("reservation_items", "budget_id"),
        ("budget_grants", "budget_id"),
    ):
        alter = f'ALTER TABLE {table} ALTER COLUMN {column} TYPE TEXT COLLATE "en-US-x-icu"'
        race.sql.execute(alter)
    row = race.sql.execute("SELECT 'a' < 'B' COLLATE \"en-US-x-icu\"").fetchone()
    assert row == (True,), "the collation must disagree with the code points"
    w = race.rig.world("1000000")
    race.rig.disable_budget(w.budget.id)
    for scope, budget_id in ((w.scope, SECOND), (w.parent, FIRST)):
        race.rig.run(
            race.rig.ledger.create_budget(
                scope.id, Period.NONE, E("100"), now=T0, budget_id=budget_id
            )
        )
    return w


def transitions(race: Race, w: World) -> dict[str, Callable[[], Coroutine[Any, Any, object]]]:
    ledger = race.rig.ledger
    made = (attempt(1, Outcome.OK, E("0.5"), LATER),)
    over = (attempt(1, Outcome.OK, E("5"), LATER),)
    free = (attempt(1, Outcome.THROTTLED, 0, LATER, True),)

    async def expired() -> SweepResult:
        swept = await ledger.sweep_expired(LATER)
        assert swept.failed == ()
        return swept

    return {
        "hold": lambda: ledger.hold(race.rig.request(w, "new", "1", LATER)),
        "refused": lambda: ledger.hold(race.rig.request(w, "new", "1000", LATER)),
        "settle": lambda: ledger.settle("A", E("0.5"), made, LATER),
        "release": lambda: ledger.release("A", free, LATER),
        "late": lambda: ledger.settle("A", E("5"), over, LATER),
        "expire": expired,
    }


@pytest.mark.parametrize("op", ["hold", "refused", "settle", "release", "late", "expire"])
def test_t_led_10_every_transition_locks_the_lowest_code_point_first(race: Race, op: str) -> None:
    w = linguistic(race)
    race.rig.hold_ok(w, "A", "1")
    if op == "late":
        assert race.rig.sweep(LATER) == ("A",)
    run = transitions(race, w)[op]

    async def go() -> None:
        race.lock.execute("SELECT 1 FROM budgets WHERE id = %s FOR UPDATE", (FIRST,))
        task = asyncio.ensure_future(run())
        await asyncio.to_thread(race.waiting, 1)
        try:  # a transition that took the second lock already holds it now
            race.sql.execute("SELECT 1 FROM budgets WHERE id = %s FOR UPDATE NOWAIT", (SECOND,))
            free = True
        except psycopg.errors.LockNotAvailable:
            free = False
        race.lock.commit()
        await task
        assert free, "the budgets were locked in the database's order"

    race.rig.run(go())


def test_t_led_10_what_outlives_a_refusal_locks_in_the_same_order() -> None:
    flow = normalise_budgets([SECOND, FIRST], T0)
    stmts = [next(flow), flow.send([])]  # no such budget: the pass goes on to the next one
    assert [(x.sql, dict(x.params)) for x in stmts if isinstance(x, Stmt)] == [
        (BUDGET_LOCK, {"id": FIRST}),
        (BUDGET_LOCK, {"id": SECOND}),
    ]
