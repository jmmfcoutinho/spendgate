"""The sweep's pass over expired grants locks only what it changes, one budget at a time (M-37).

A grant that expired stays in the table for good. A pass that locked every budget that ever had one
(T-LED-11), all in one transaction, made holds on them wait for each other's locks at every sweep.
"""

from collections.abc import Iterator
from typing import Any

import pytest

from spendgate.core.budgets import Budget, Period
from spendgate.ledger.common import budget_from, normalise_budgets
from spendgate.ledger.engine import LedgerEngine
from spendgate.ledger.port import FailedRow, LedgerUnavailable, SweepStopped
from spendgate.ledger.sql import BUDGET_LOCK, Batch, Stmt
from tests.contract.rig import T0, E, Rig, World
from tests.contract.test_ledger_round_trips import Trips

ENDS = T0 + 1_000
LATER = T0 + 2_000
DAY_MS = 86_400_000


@pytest.fixture
def trips(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Iterator[Trips]:
    assert isinstance(rig.ledger, LedgerEngine)
    yield Trips(rig.ledger, monkeypatch)


def locks(trips: Trips) -> list[int]:
    """How many budgets each transaction since the last look locked; those that locked none go."""
    counts = []
    for flow in trips.flows:
        stmts = [x for step in flow for x in (step.stmts if isinstance(step, Batch) else [step])]
        counts.append(sum(isinstance(x, Stmt) and x.sql == BUDGET_LOCK for x in stmts))
    trips.flows.clear()
    return [n for n in counts if n]


def granted(rig: Rig, budget: Budget, amount: str = "5") -> None:
    rig.run(
        rig.ledger.create_grant(
            budget.id, amount_nano=E(amount), valid_from=T0, valid_until=ENDS, actor="a",
            reason="r", now=T0,
        )
    )  # fmt: skip


def above_both_caps(rig: Rig, period: Period = Period.NONE) -> World:
    """14 spent on two budgets of 10 that had a grant of 5 when it was held."""
    w = rig.world("10", org_cap="10", period=period)
    for budget in (w.budget, w.extra[0]):
        granted(rig, budget)
    rig.hold_ok(w, "A", "14")
    rig.settle("A", "14")
    return w


def sweep(rig: Rig, now: int) -> tuple[str, ...]:
    done = rig.run(rig.ledger.sweep_expired(now))
    assert done.failed == ()
    return done.normalised


def test_t_led_11_m37_each_budget_is_normalised_in_its_own_transaction(
    rig: Rig, trips: Trips
) -> None:
    w = above_both_caps(rig)
    trips.flows.clear()
    assert set(sweep(rig, LATER)) == {w.budget.id, w.extra[0].id}
    assert locks(trips) == [1, 1]
    for budget in (w.budget, w.extra[0]):
        assert rig.totals(w, LATER, budget=budget).excess_nano == E("4")


def test_t_led_11_m37_a_pass_with_nothing_left_to_record_locks_no_budget(
    rig: Rig, trips: Trips
) -> None:
    above_both_caps(rig)
    sweep(rig, LATER)
    trips.flows.clear()
    assert sweep(rig, LATER + 1) == ()
    assert locks(trips) == []


def test_t_led_11_m37_an_expired_grant_that_left_nothing_above_the_cap_takes_no_lock(
    rig: Rig, trips: Trips
) -> None:
    w = rig.world("10")
    granted(rig, w.budget)
    rig.hold_ok(w, "A", "10")  # used, and exactly the cap that is left
    rig.settle("A", "10")
    unused = rig.run(rig.ledger.create_budget(w.parent.id, Period.DAY, E("1"), now=T0))
    granted(rig, unused)  # no hold ever made a period row for it
    trips.flows.clear()
    assert sweep(rig, LATER) == ()
    assert locks(trips) == []


@pytest.mark.parametrize(("held", "above"), [("14", "1"), ("12", None)])
def test_t_led_11_m37_a_grant_that_is_still_valid_counts(
    rig: Rig, trips: Trips, held: str, above: str | None
) -> None:
    """Of two grants one expired: what the other still covers is not above the cap."""
    w = rig.world("10")
    granted(rig, w.budget)
    rig.run(
        rig.ledger.create_grant(
            w.budget.id, amount_nano=E("3"), valid_from=T0, valid_until=T0 + DAY_MS, actor="a",
            reason="r", now=T0,
        )
    )  # fmt: skip
    rig.hold_ok(w, "A", held)
    trips.flows.clear()
    assert sweep(rig, LATER) == ((w.budget.id,) if above else ())  # 13 allowed
    assert locks(trips) == ([1] if above else [])
    assert rig.totals(w, LATER).excess_nano == E(above or "0")


@pytest.mark.parametrize("period", [Period.DAY, Period.MONTH])
def test_t_led_11_m37_the_current_period_is_the_one_that_is_normalised(
    rig: Rig, trips: Trips, period: Period
) -> None:
    w = above_both_caps(rig, period)
    assert w.budget.id in sweep(rig, LATER)
    assert rig.totals(w, LATER).excess_nano == E("4")
    trips.flows.clear()
    assert sweep(rig, LATER + 40 * DAY_MS) == ()  # a new period: nothing spent in it
    assert locks(trips) == []


def test_t_led_11_m37_what_an_earlier_day_of_the_month_left_takes_no_lock(
    rig: Rig, trips: Trips
) -> None:
    """Never normalised on its own day, and not the current period any more. The lifetime budget
    beside it is."""
    w = above_both_caps(rig, Period.DAY)
    trips.flows.clear()
    assert sweep(rig, T0 + DAY_MS) == (w.extra[0].id,)
    assert locks(trips) == [1]


def test_t_led_11_m37_the_pass_reads_only_the_grants_that_can_still_count(
    rig: Rig, trips: Trips
) -> None:
    """Expired grants pile up for good and no cap depends on them."""
    w = rig.world("10")
    granted(rig, w.budget)
    trips.flows.clear()
    assert sweep(rig, LATER) == ()
    (reads,) = [x for flow in trips.flows for x in flow if isinstance(x, Batch)]
    budgets, grants, _ = reads.results
    assert [b["id"] for b in budgets] == [w.budget.id] and grants == []


@pytest.mark.parametrize("period", [Period.NONE, Period.DAY])
@pytest.mark.parametrize("ends", [LATER - 1, LATER, LATER + 1])
def test_t_led_11_m37_a_grant_counts_up_to_the_instant_it_expires(
    rig: Rig, trips: Trips, ends: int, period: Period
) -> None:
    """A second, larger grant covers everything held until it expires too."""
    w = rig.world("10", period=period)
    granted(rig, w.budget)
    rig.run(
        rig.ledger.create_grant(
            w.budget.id, amount_nano=E("90"), valid_from=T0, valid_until=ends, actor="a",
            reason="r", now=T0,
        )
    )  # fmt: skip
    rig.hold_ok(w, "A", "14")
    trips.flows.clear()
    assert sweep(rig, LATER) == (() if ends > LATER else (w.budget.id,))
    assert locks(trips) == ([] if ends > LATER else [1])


def test_m23_a_pass_that_the_ledger_ends_still_reports_the_excess_it_recorded(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first budget was committed; the ledger stops answering at the second."""
    above_both_caps(rig)
    assert isinstance(rig.ledger, LedgerEngine)
    run, seen = rig.ledger._run, [0]

    async def hooked(make_flow: Any, **kw: bool) -> Any:  # noqa: ANN401
        seen[0] += getattr(make_flow, "func", None) is normalise_budgets
        if seen[0] > 1:
            raise LedgerUnavailable("gone")
        return await run(make_flow, **kw)

    monkeypatch.setattr(rig.ledger, "_run", hooked)
    with pytest.raises(SweepStopped) as stopped:
        rig.run(rig.ledger.sweep_expired(LATER))
    done = stopped.value.done
    assert (done.expired, len(done.normalised), done.failed) == ((), 1, ())


def test_m23_a_budget_the_pass_cannot_read_is_reported_and_hides_no_other(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = above_both_caps(rig)
    real = budget_from

    def broken(row: dict[str, object], *args: object) -> Budget:
        if row["id"] == w.budget.id:
            raise TypeError("damaged row")
        return real(row, *args)  # type: ignore[arg-type]

    monkeypatch.setattr("spendgate.ledger.grant_expiry.budget_from", broken)
    monkeypatch.setattr("spendgate.ledger.common.budget_from", broken)
    done = rig.run(rig.ledger.sweep_expired(LATER))
    assert done.normalised == (w.extra[0].id,)
    assert done.failed == (FailedRow(w.budget.id, "TypeError", budget=True),)
