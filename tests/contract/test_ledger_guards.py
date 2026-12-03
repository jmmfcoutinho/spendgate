"""Ledger contract: guards whose removal no other test notices (T-LED-05)."""

import asyncio
from dataclasses import replace

import pytest

from spendgate.core.budgets import AlertKind, Budget, Period
from spendgate.core.errors import ErrorCode
from spendgate.core.policy import Limits, Plan, PlannedBudget
from spendgate.ledger.port import Held, Refused
from tests.contract.rig import LEASE_MS, T0, E, Rig, World
from tests.contract.test_ledger import figures
from tests.contract.test_postgres_repair_race import Race, race

__all__ = ["race"]  # a fixture
LATER = T0 + LEASE_MS + 1


def test_t_led_05_m07_a_late_overrun_is_judged_with_what_is_still_held(rig: Rig) -> None:
    """2 spent and 8.50 held is above the cap of 10, although what is spent alone is far below."""
    w = rig.world("10")
    rig.hold_ok(w, "A", "1")
    rig.hold_ok(w, "open", "8.5", lease_ms=10 * LEASE_MS)
    assert rig.sweep(LATER) == ("A",)
    late = rig.settle("A", "2", LATER + 1, usage="2")
    assert late.late and late.overrun_nano == E("1")
    assert [a.kind for a in late.alerts] == [AlertKind.CAP_BREACHED, AlertKind.BLOCKED]
    assert late.review_flagged == (w.budget.id,)
    assert rig.totals(w, LATER).review_required_at is not None


def planned(budget: Budget) -> Plan:
    """A plan read before the change under test: the hold must judge the budget by its row."""
    return Plan((PlannedBudget(budget, 0),), Limits(None, None, None), None, None, None)


def hold_with(rig: Rig, w: World, worst: str, plan: Plan) -> Held | Refused:
    return rig.run(rig.ledger.hold(replace(rig.request(w, "A", worst), plan=plan)))


def test_t_led_05_a_budget_disabled_since_the_plan_was_made_takes_no_hold(rig: Rig) -> None:
    w = rig.world("10", org_cap="100")
    rig.disable_budget(w.budget.id)
    held = hold_with(rig, w, "50", planned(w.budget))  # 50 does not fit the disabled cap of 10
    assert isinstance(held, Held), held
    assert [item.budget_id for item in held.items] == [w.extra[0].id]
    assert figures(rig.totals(w, budget=w.extra[0])) == (0, E("50"), 0, 0)


def test_t_led_05_m17_a_planned_budget_outside_the_chain_is_no_limit_on_its_own(rig: Rig) -> None:
    """No budget of the key's own chain applies, so nothing that limits the key was found."""
    w = rig.world("10")
    rig.disable_budget(w.budget.id)
    elsewhere = rig.run(rig.ledger.create_scope(w.parent.kind, "other", None, now=T0))
    budget = rig.run(rig.ledger.create_budget(elsewhere.id, Period.NONE, E("100"), now=T0))
    refused = hold_with(rig, w, "1", planned(budget))
    assert isinstance(refused, Refused)
    assert refused.refusal.code is ErrorCode.FORBIDDEN
    assert refused.refusal.details["reason"] == "no_budget"


@pytest.mark.postgres
def test_t_led_05_a_budget_disabled_while_the_hold_waits_for_it_takes_no_hold(race: Race) -> None:
    """The chain was read while it was enabled; its lock returns it disabled."""
    rig = race.rig
    w = rig.world("10", org_cap="100")

    async def go() -> Held | Refused:
        race.lock.execute("UPDATE budgets SET disabled_at = 1 WHERE id = %s", (w.budget.id,))
        hold = asyncio.ensure_future(rig.ledger.hold(rig.request(w, "A", "50")))
        await asyncio.to_thread(race.waiting, 1)
        race.lock.commit()
        return await hold

    held = rig.run(go())
    assert isinstance(held, Held), held
    assert [item.budget_id for item in held.items] == [w.extra[0].id]


def test_t_led_05_m06_an_admitted_hold_keeps_the_excess_that_was_recorded(rig: Rig) -> None:
    """Excess is history: room that came back (a release) does not take it away."""
    w = rig.world("10")
    rig.run(
        rig.ledger.create_grant(
            w.budget.id, amount_nano=E("5"), valid_from=T0, valid_until=T0 + 10, actor="a",
            reason="r", now=T0,
        )
    )  # fmt: skip
    rig.hold_ok(w, "A", "9")
    rig.hold_ok(w, "B", "5")
    rig.sweep(T0 + 20)
    rig.release("B", T0 + 20)
    rig.hold_ok(w, "C", "0.5", T0 + 20)
    assert figures(rig.totals(w, T0 + 20)) == (0, E("9.5"), 0, E("4"))
