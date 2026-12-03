# ruff: noqa: S608  (raw SQL with the test's own constants: what an earlier release left behind)
"""Ledger contract: no stored sum leaves int64 (M-21, M-22, M-23; threat model TH-24, C-30).

Every amount here sits near 2^63 - 1 nano (about 9.2e9 units). What must hold on both backends: a
hold that does not fit is refused, a charge that does not fit still ends its hold and fills the
period, the sweeper passes over what it cannot process, and a row that an earlier release turned
into a float on SQLite is readable and can be put right.
"""

import asyncio
import json
import sqlite3
from dataclasses import replace
from typing import Any

import psycopg
import pytest

from spendgate.core.budgets import AlertKind, Period
from spendgate.core.outcomes import Outcome, ReservationState
from spendgate.core.sessions import SessionDefaults
from spendgate.ledger import common
from spendgate.ledger.port import (
    FailedRow,
    Held,
    LedgerUnavailable,
    Refused,
    Settlement,
    SweepResult,
    SweepStopped,
)
from spendgate.ledger.postgres import PostgresLedger
from spendgate.ledger.usage import UsageQuery
from tests.contract.rig import LEASE_MS, T0, E, Rig, World, attempt

TOP = 2**63 - 1
NINE = 9 * 10**18
DAY_MS = 86_400_000
LATER = T0 + LEASE_MS + 1


def raw(rig: Rig, statement: str) -> list[tuple[Any, ...]]:
    """Run SQL behind the ledger's back: what an earlier release, or damage, left in the file."""
    if rig.kind == "sqlite":
        with sqlite3.connect(rig.location) as conn:
            rows = conn.execute(statement).fetchall()
        conn.close()
        return rows
    with psycopg.connect(rig.location, autocommit=True) as pg:
        cursor = pg.execute(statement.encode())
        return cursor.fetchall() if cursor.description else []


def grant(  # noqa: PLR0913, PLR0917 - a test helper with defaults
    rig: Rig, w: World, amount: int, start: int = T0, end: int = T0 + DAY_MS, now: int = T0
) -> str:
    return rig.run(
        rig.ledger.create_grant(
            w.budget.id, amount_nano=amount, valid_from=start, valid_until=end,
            actor="a", reason="r", now=now,
        )
    )  # fmt: skip


def stored_grant(rig: Rig, w: World, amount: int, n: int) -> None:
    """A grant stored by a release that did not bound the effective cap."""
    raw(
        rig,
        "INSERT INTO budget_grants (id, budget_id, amount_nano, valid_from, valid_until, "
        f"created_by, created_at, reason) VALUES ('old-{n}', '{w.budget.id}', {amount}, {T0}, "
        f"{T0 + DAY_MS}, 'a', {T0}, 'r')",
    )


def set_cap(rig: Rig, w: World, cap: int | None, now: int = T0, **kw: Any) -> None:  # noqa: ANN401
    rig.run(rig.ledger.update_budget(w.budget.id, actor="a", now=now, cap_nano=cap, **kw))


def top_world(rig: Rig, **kw: Any) -> World:  # noqa: ANN401
    """A budget whose cap is the largest the ledger stores."""
    w = rig.world("1", **kw)
    set_cap(rig, w, TOP)
    return w


def refusal(result: Held | Refused) -> tuple[str, object]:
    assert isinstance(result, Refused), result
    return result.refusal.code.value, result.refusal.details.get("reason")


def figures(rig: Rig, w: World, now: int = T0) -> tuple[int, int, int]:
    t = rig.totals(w, now)
    return t.spent_nano, t.held_nano, t.overrun_nano


def all_integers(rig: Rig) -> bool:
    """The stored types, read raw: the ledger shows a float as `TOP`, which hides it."""
    if rig.kind != "sqlite":
        return True  # a Postgres BIGINT cannot hold anything else
    kinds = {
        "budget_periods": (
            "spent_nano", "held_nano", "overrun_nano", "excess_nano", "calls_count",
        ),
        "reservation_items": ("held_nano", "overrun_nano"),
        "scopes": ("step_count",),
    }  # fmt: skip
    found: set[object] = set()
    for table, columns in kinds.items():
        picked = ", ".join(f"typeof({c})" for c in columns)
        found.update(k for row in raw(rig, f"SELECT {picked} FROM {table}") for k in row)
    return found <= {"integer"}


def stuck(done: SweepResult) -> tuple[str, ...]:
    return tuple(row.id for row in done.failed)


# --- M-22: charges ---------------------------------------------------------------------------


@pytest.mark.parametrize("strict", [True, False], ids=["strict", "not-strict"])
def test_t_int_01_m22_a_charge_that_does_not_fit_ends_the_hold_fills_the_period_and_blocks(
    rig: Rig, strict: bool
) -> None:
    w = rig.world("10", strict_overrun=strict)
    rig.hold_ok(w, "A", "1")
    rig.settle("A", "1")
    rig.hold_ok(w, "B", "1")
    done = rig.settle_nano("B", TOP, T0)
    assert done.applied and done.full and done.charged_nano == TOP
    assert done.overrun_nano == TOP - E("1")
    assert figures(rig, w) == (TOP, 0, TOP - E("1")) and all_integers(rig)
    assert bool(done.review_flagged) is strict
    (call,) = rig.run(rig.ledger.get_calls("B"))
    assert (call.charged_nano, call.usage_cost_nano) == (
        TOP,
        TOP,
    )  # the call keeps the exact charge
    assert call.review_required_at is not None  # C-22
    reservation = rig.run(rig.ledger.get_reservation("B"))
    assert reservation is not None and reservation.state is ReservationState.SETTLED
    expected = ("budget_exhausted", "overrun_review" if strict else None)
    assert refusal(rig.hold_nano(w, "C", 1, T0)) == expected
    assert rig.sweep(LATER) == ()  # nothing was left pending


def test_m22_a_full_period_admits_nothing_after_ack_and_whatever_the_cap(rig: Rig) -> None:
    w = rig.world("10")
    for rid in ("0", "A", "B"):
        rig.hold_ok(w, rid, "1")
    rig.settle("0", "1")
    rig.settle_nano("B", TOP, T0)
    rig.run(rig.ledger.ack_overrun(w.budget.id, actor="a", reason="r", now=T0))
    set_cap(rig, w, TOP)
    for worst in (0, 1, E("1")):  # what the column could not take is still spent
        assert refusal(rig.hold_nano(w, f"C{worst}", worst, T0))[0] == "budget_exhausted"
    rig.release("A")  # room given back by other calls does not open it either
    assert figures(rig, w)[:2] == (TOP, 0)
    for worst in (0, 1):
        assert refusal(rig.hold_nano(w, f"D{worst}", worst, T0))[0] == "budget_exhausted"


def test_m22_a_charge_inside_its_hold_that_does_not_fit_any_more_fills_and_blocks_again(
    rig: Rig,
) -> None:
    """The overrun of one call took the room another had held. The second stays inside its hold,
    so it is no overrun, but the sum passes int64: it is judged by what it charged."""
    w = top_world(rig)
    rig.hold_ok(w, "A", "1")
    rig.hold_ok(w, "B", "5")
    first = rig.settle_nano("A", TOP - E("3"), T0)
    assert not first.full and first.review_flagged  # spent + held is above the cap
    rig.run(rig.ledger.ack_overrun(w.budget.id, actor="a", reason="r", now=T0))
    second = rig.settle_nano("B", E("5"), T0)
    assert second.full and second.overrun_nano == 0
    assert second.review_flagged == (w.budget.id,)
    assert figures(rig, w)[:2] == (TOP, 0) and all_integers(rig)
    (call,) = rig.run(rig.ledger.get_calls("B"))
    assert call.review_required_at is not None


def test_m22_the_breach_is_judged_by_the_charge_not_by_what_the_column_took(rig: Rig) -> None:
    """With the cap at the top of the column, the stored sum can never be above it."""
    w = top_world(rig)
    rig.hold_ok(w, "A", "1")
    rig.settle("A", "1")
    rig.hold_ok(w, "B", "1")
    done = rig.settle_nano("B", TOP, T0)
    assert [a.kind for a in done.alerts] == [AlertKind.CAP_BREACHED, AlertKind.BLOCKED]
    assert done.alerts[0].spent_nano == TOP + E("1")


def test_m22_a_strict_budget_filled_past_int64_stays_blocked_in_the_next_period(rig: Rig) -> None:
    w = rig.world("10", period=Period.DAY)
    rig.hold_ok(w, "A", "1")
    rig.settle("A", "1")
    rig.hold_ok(w, "B", "1")
    rig.settle_nano("B", TOP, T0)
    tomorrow = T0 + DAY_MS
    assert refusal(rig.hold(w, "C", "1", tomorrow)) == ("budget_exhausted", "overrun_review")
    rig.run(rig.ledger.ack_overrun(w.budget.id, actor="a", reason="r", now=tomorrow))
    rig.hold_ok(w, "D", "1", tomorrow)


def test_m22_each_budget_of_the_chain_is_bounded_on_its_own(rig: Rig) -> None:
    w = rig.world("10", org_cap="20")
    rig.hold_ok(w, "A", "1")
    rig.settle("A", "1")
    other = rig.run(rig.ledger.create_budget(w.scope.id, Period.NONE, E("10"), now=T0))
    rig.hold_ok(w, "B", "1")
    rig.settle_nano("B", TOP, T0)
    assert rig.totals(w, budget=w.extra[0]).spent_nano == TOP
    assert rig.totals(w, budget=other).spent_nano == TOP  # it had spent nothing: exact


@pytest.mark.parametrize("strict", [True, False], ids=["strict", "not-strict"])
def test_t_int_01_m22_a_late_settle_that_does_not_fit_fills_the_period_and_flags(
    rig: Rig, strict: bool
) -> None:
    w = rig.world("10", strict_overrun=strict)
    rig.hold_ok(w, "A", "1")
    rig.settle("A", "1")
    rig.hold_ok(w, "B", "1")
    assert rig.sweep(LATER) == ("B",)
    late = rig.settle_nano("B", TOP, LATER)
    assert late.applied and late.late and late.full
    assert figures(rig, w) == (TOP, 0, TOP - E("1")) and all_integers(rig)
    (call,) = rig.run(rig.ledger.get_calls("B"))
    assert call.settled_by == "sweeper" and call.review_required_at is not None
    assert call.charged_nano == TOP
    assert refusal(rig.hold_nano(w, "C", 1, LATER))[0] == "budget_exhausted"
    assert not rig.settle_nano("B", TOP, LATER).applied  # idempotent as before


def test_t_int_01_m22_a_late_settle_judges_only_its_overrun_against_int64(rig: Rig) -> None:
    """The sweeper already put the hold in `spent`; a late settle adds only the overrun. Counted
    with the hold once more, this charge would pass int64; it does not fill the period."""
    w = top_world(rig, strict_overrun=False)
    half = 2**62
    assert isinstance(rig.hold_nano(w, "A", half, T0), Held)
    assert rig.sweep(LATER) == ("A",)
    late = rig.settle_nano("A", half + 10, LATER)
    assert late.applied and late.late and not late.full
    assert figures(rig, w) == (half + 10, 0, 10) and all_integers(rig)
    (call,) = rig.run(rig.ledger.get_calls("A"))
    assert call.review_required_at is None and call.charged_nano == half + 10


def test_m22_the_sweeper_charges_a_hold_that_does_not_fit_any_more(rig: Rig) -> None:
    w = top_world(rig, strict_overrun=True)
    rig.hold_ok(w, "A", "1")
    rig.hold_ok(w, "B", "5")
    rig.settle_nano("A", TOP - E("3"), T0)
    rig.run(rig.ledger.ack_overrun(w.budget.id, actor="a", reason="r", now=T0))
    done = rig.run(rig.ledger.sweep_expired(LATER))
    assert (done.expired, done.full) == (("B",), ("B",))
    (alert,) = done.alerts  # the sweeper blocked the budget: it has to say so
    assert (alert.kind, alert.budget_id) == (AlertKind.BLOCKED, w.budget.id)
    assert alert.spent_nano == TOP + E("2")
    assert figures(rig, w)[:2] == (TOP, 0) and all_integers(rig)
    (call,) = rig.run(rig.ledger.get_calls("B"))
    assert call.outcome is Outcome.EXPIRED and call.review_required_at is not None
    assert rig.totals(w).review_required_at is not None  # acknowledged before: blocked again
    late = rig.settle("B", "5", LATER)  # inside the hold: books nothing, and keeps the flag
    assert late.applied and late.late
    (call,) = rig.run(rig.ledger.get_calls("B"))
    assert call.outcome is Outcome.OK and call.review_required_at is not None


def test_m22_concurrent_settles_that_pass_int64_together_are_each_booked_once(rig: Rig) -> None:
    w = rig.world("100", strict_overrun=False)
    ids = [f"c{n}" for n in range(8)]
    for rid in ids:
        rig.hold_ok(w, rid, "1")
    third = TOP // 3

    async def settle(rid: str) -> Settlement:
        made = (attempt(1, Outcome.OK, third, T0, usage_cost_nano=third),)
        return await rig.ledger.settle(rid, third, made, T0)

    async def all_at_once() -> list[Settlement]:
        return await asyncio.gather(*(settle(rid) for rid in ids))

    done = rig.run(all_at_once())
    assert all(d.applied for d in done)
    assert sum(d.full for d in done) == 5  # three thirds of TOP fit
    assert figures(rig, w) == (TOP, 0, TOP) and rig.totals(w).calls == 8
    flagged = [rig.run(rig.ledger.get_calls(rid))[0].review_required_at is not None for rid in ids]
    assert flagged == [d.full for d in done]


def test_m22_numbers_no_column_holds_never_leave_a_hold_pending(rig: Rig) -> None:
    w = rig.world("10")
    rig.hold_ok(w, "A", "1")
    made = (attempt(1, Outcome.OK, 2**70, usage_cost_nano=2**70),)
    done = rig.run(rig.ledger.settle("A", 2**70, made, T0))
    assert done.applied and done.full and done.charged_nano == TOP
    assert figures(rig, w)[:2] == (TOP, 0)
    (call,) = rig.run(rig.ledger.get_calls("A"))
    assert (call.charged_nano, call.usage_cost_nano) == (TOP, TOP)
    assert call.review_required_at is not None
    assert refusal(rig.hold_nano(w, "B", 1, T0))[0] == "budget_exhausted"


def test_m22_a_hold_whose_stored_exchange_rate_is_too_large_is_swept(rig: Rig) -> None:
    """Held by a release that did not bound `fx` rates: its `calls` row is written all the same."""
    w = rig.world("10")
    rig.hold_ok(w, "A", "1")
    ((meta,),) = raw(rig, "SELECT meta FROM reservations WHERE id = 'A'")
    old = str(meta).replace('"fx_rate_nano": 1000000000', '"fx_rate_nano": 20000000000000000000')
    assert old != meta
    raw(rig, f"UPDATE reservations SET meta = '{old}' WHERE id = 'A'")
    assert rig.sweep(LATER) == ("A",)
    assert figures(rig, w)[:2] == (E("1"), 0)


def test_m22_the_call_counters_stop_at_int64(rig: Rig) -> None:
    w = rig.world("10")
    rig.hold_ok(w, "A", "1")
    raw(rig, f"UPDATE budget_periods SET calls_count = {TOP}")
    rig.settle("A", "1")
    assert rig.totals(w).calls == TOP and all_integers(rig)


def test_m22_the_session_step_counter_stops_at_int64(rig: Rig) -> None:
    w = rig.world("10", session_defaults=SessionDefaults())
    held = rig.hold_ok(w, "A", "1", session="s1")
    raw(rig, f"UPDATE scopes SET step_count = {TOP} WHERE id = '{held.session_scope_id}'")
    rig.hold_ok(w, "B", "1", session="s1")
    ((count,),) = raw(rig, f"SELECT step_count FROM scopes WHERE id = '{held.session_scope_id}'")
    assert count == TOP


def test_m22_a_late_overrun_that_passes_int64_stays_an_integer(rig: Rig) -> None:
    """Two late settles whose overruns together pass int64, with `spent` capped by the first."""
    w = rig.world("10", strict_overrun=False)
    for rid in ("A", "B"):
        rig.hold_ok(w, rid, "1")
    assert rig.sweep(LATER) == ("A", "B")
    for rid in ("A", "B"):
        assert rig.settle_nano(rid, TOP, LATER).overrun_nano == TOP - E("1")
        assert all_integers(rig)
    assert figures(rig, w) == (TOP, 0, TOP)


def test_m22_a_settle_above_int64_flags_and_blocks_early_or_late(rig: Rig) -> None:
    """No figure the pipeline passes on is this large: a direct call of the ledger port."""
    w = top_world(rig)
    assert isinstance(rig.hold_nano(w, "A", TOP, T0), Held)
    early = rig.settle_nano("A", 2**70, T0)  # exactly its hold once clipped, still an overrun
    assert early.full and early.review_flagged == (w.budget.id,)
    assert early.total_nano == TOP  # what it reports is what it kept
    other = rig.run(rig.ledger.create_budget(w.parent.id, Period.DAY, E("10"), now=T0))
    rig.disable_budget(w.budget.id)
    rig.hold_ok(w, "B", "1")
    rig.sweep(LATER)
    late = rig.settle_nano("B", 2**70, LATER)
    assert late.full and late.review_flagged == (other.id,)
    assert (late.charged_nano, late.overrun_nano) == (TOP, TOP)
    assert late.total_nano == TOP
    again = rig.settle_nano("B", 2**70, LATER)  # a retry: the late settle already happened
    assert (again.applied, again.total_nano) == (False, TOP)
    for rid in ("A", "B"):
        (call,) = rig.run(rig.ledger.get_calls(rid))
        assert call.review_required_at is not None and call.charged_nano == TOP
    assert all_integers(rig)


# --- M-22: holds -----------------------------------------------------------------------------


def test_t_int_02_m22_a_hold_that_does_not_fit_is_a_budget_refusal_and_writes_nothing(
    rig: Rig,
) -> None:
    w = top_world(rig)
    for n in range(2):  # an effective cap above int64, from before it was refused
        stored_grant(rig, w, NINE, n)
    assert rig.totals(w).effective_cap_nano == TOP
    assert isinstance(rig.hold_nano(w, "A", NINE, T0), Held)
    for rid, worst in (("B", NINE), ("C", TOP), ("D", 2**64), ("E", 2 * 10**19)):
        assert refusal(rig.hold_nano(w, rid, worst, T0))[0] == "budget_exhausted"
        assert rig.run(rig.ledger.get_reservation(rid)) is None
    assert figures(rig, w) == (0, NINE, 0)
    assert isinstance(rig.hold_nano(w, "F", TOP - NINE, T0), Held)  # to the last nano
    assert refusal(rig.hold_nano(w, "G", 1, T0))[0] == "budget_exhausted"
    rig.release("A")
    rig.release("F")
    assert figures(rig, w) == (0, 0, 0) and all_integers(rig)


def test_m22_excess_stays_in_the_column_when_the_cap_is_cut(rig: Rig) -> None:
    w = top_world(rig, strict_overrun=False)
    rig.hold_ok(w, "A", "1")
    rig.hold_ok(w, "B", "5")
    rig.hold_ok(w, "0", "1")
    rig.settle("0", "1")
    rig.settle_nano("A", TOP, T0)  # past the top, and 5 still held
    set_cap(rig, w, 0)
    t = rig.totals(w)
    assert (t.spent_nano, t.held_nano) == (TOP, E("5"))
    assert t.spent_nano + t.held_nano <= t.effective_cap_nano + t.overrun_nano + t.excess_nano
    assert 0 <= t.excess_nano <= TOP and all_integers(rig)


def test_m21_a_session_limit_too_large_to_store_refuses_the_session_not_the_ledger(
    rig: Rig,
) -> None:
    """Only a key stored before such limits were refused has one."""
    for n, name in enumerate(("budget_nano", "max_steps", "max_seconds", "idle_seconds")):
        if n == 0:
            w = rig.world("10", session_defaults=too_big(name))
            key = w.key
        else:
            key = rig.add_key(w, f"key-{name}", too_big(name))
        code, _ = refusal(rig.hold(w, f"S{n}", "1", key=key, session="s1"))
        assert code == "session_limit_reached"
        assert isinstance(rig.hold(w, f"P{n}", "1", key=key), Held)  # without a session: as before


def filled_by_the_next_expiry(rig: Rig) -> World:
    """A strict budget whose room an acknowledged overrun took: expiring `B` passes int64."""
    w = top_world(rig)
    rig.hold_ok(w, "A", "1")
    rig.hold_ok(w, "B", "5")
    rig.settle_nano("A", TOP - E("3"), T0)
    rig.run(rig.ledger.ack_overrun(w.budget.id, actor="a", reason="r", now=T0))
    return w


def too_big(name: str) -> SessionDefaults:
    limits: dict[str, Any] = {name: 10**30}
    return replace(SessionDefaults(), **limits)


# --- M-21: the effective cap -----------------------------------------------------------------


def test_t_int_03_m21_grants_that_would_take_the_effective_cap_past_int64_are_refused(
    rig: Rig,
) -> None:
    w = rig.world("1")
    grant(rig, w, NINE)
    for start in (T0, T0 + 1000):  # overlapping now, and only later
        with pytest.raises(ValueError, match="at most"):
            grant(rig, w, NINE, start, start + DAY_MS)
    grant(rig, w, NINE, T0 + DAY_MS, T0 + 2 * DAY_MS)  # begins as the first ends: never both
    with pytest.raises(ValueError, match="at most"):
        grant(rig, w, 10**19)
    assert len(raw(rig, "SELECT id FROM budget_grants")) == 2


def test_m21_an_expired_grant_does_not_count_against_a_new_one(rig: Rig) -> None:
    w = rig.world("1")
    grant(rig, w, NINE)
    after = T0 + DAY_MS
    grant(rig, w, NINE, T0, after + DAY_MS, now=after)


def test_m21_a_cap_is_refused_when_it_does_not_fit_with_the_grants_it_meets(rig: Rig) -> None:
    w = rig.world("1")
    grant(rig, w, NINE, T0 + DAY_MS, T0 + 2 * DAY_MS)  # not active yet
    for cap in (TOP, TOP + 1, 10**30):
        with pytest.raises(ValueError, match="at most"):
            set_cap(rig, w, cap)
    set_cap(rig, w, TOP - NINE)
    with pytest.raises(ValueError, match="at most"):
        set_cap(rig, w, TOP - NINE + 1)
    with pytest.raises(ValueError, match="at most"):
        rig.run(rig.ledger.create_budget(w.scope.id, Period.NONE, TOP + 1, now=T0))


def test_m21_a_budget_stored_above_the_bound_stays_readable_patchable_and_removable(
    rig: Rig,
) -> None:
    w = rig.world("5")
    for n in range(3):
        stored_grant(rig, w, NINE, n)
    assert rig.totals(w).effective_cap_nano == TOP
    assert len(rig.run(rig.ledger.list_budgets(w.scope.id, T0))) == 1
    set_cap(rig, w, None, note="kept", soft_pct=50)
    set_cap(rig, w, E("4"))  # lowering is never refused
    set_cap(rig, w, E("4"))
    with pytest.raises(ValueError, match="at most"):
        set_cap(rig, w, E("5"))  # raising makes it worse
    rig.hold_ok(w, "A", "1")
    rig.settle("A", "1")
    rig.disable_budget(w.budget.id)
    assert rig.run(rig.ledger.list_budgets(w.scope.id, T0)) == ()


# --- M-22: usage sums ------------------------------------------------------------------------


def test_t_int_01_m22_usage_reports_stay_exact_past_int64(rig: Rig) -> None:
    w = rig.world("100", strict_overrun=False)
    for n, cost in enumerate((TOP, TOP, 7, 2**32, TOP - 1)):
        rig.run(rig.ledger.create_budget(w.scope.id, Period.NONE, E("1"), now=T0))
        for b in rig.run(rig.ledger.list_budgets(w.scope.id, T0))[:-1]:
            rig.disable_budget(b.budget.id)
        rid = f"c{n}"
        rig.hold_ok(w, rid, "1", model=f"m{n // 2}")
        rig.settle_nano(rid, cost, T0)
    raw(rig, f"UPDATE calls SET tokens_in = {TOP}")
    result = rig.run(rig.ledger.usage(UsageQuery(("model",)), now=T0))
    assert [(r.group["model"], r.cost_nano) for r in result.rows] == [
        ("m0", 2 * TOP), ("m2", TOP - 1), ("m1", 7 + 2**32),
    ]  # fmt: skip
    assert result.total.cost_nano == 3 * TOP - 1 + 7 + 2**32
    assert result.total.tokens_in == 5 * TOP
    ungrouped = rig.run(rig.ledger.usage(UsageQuery(), now=T0))
    assert ungrouped.total == result.total


# --- M-23: the sweeper -----------------------------------------------------------------------


def break_meta(rig: Rig, *ids: str) -> None:
    for rid in ids:
        raw(rig, f"UPDATE reservations SET meta = '{{' WHERE id = '{rid}'")


def test_t_int_04_m23_one_hold_the_sweeper_cannot_charge_never_blocks_the_others(rig: Rig) -> None:
    w = rig.world("10")
    for rid in ("A", "B", "C"):
        rig.hold_ok(w, rid, "1")
    break_meta(rig, "A")  # the oldest, so the first of every batch
    done = rig.run(rig.ledger.sweep_expired(LATER))
    assert (done.expired, stuck(done)) == (("B", "C"), ("A",))
    assert figures(rig, w)[:2] == (E("2"), E("1"))  # still held: it counts against the cap
    again = rig.run(rig.ledger.sweep_expired(LATER))
    assert (again.expired, stuck(again)) == ((), ("A",))
    (row,) = done.failed  # enough to find it and to tell a bug from a damaged row
    assert (row.error, row.budget) == ("JSONDecodeError", False)


def test_m23_a_failed_row_names_the_database_error_behind_the_ledgers_own(rig: Rig) -> None:
    w = rig.world("10")
    rig.hold_ok(w, "A", "1")
    rig.hold_ok(w, "B", "1")
    rig.settle("B", "1")
    raw(rig, "UPDATE calls SET request_id = 'A'")  # its key is taken: the row cannot be written
    (row,) = rig.run(rig.ledger.sweep_expired(LATER)).failed
    database = "IntegrityError" if rig.kind == "sqlite" else "UniqueViolation"
    assert row == FailedRow("A", f"LedgerUnavailable({database})")


@pytest.mark.parametrize("fails", ["next row", "grant step"])
def test_m23_what_a_sweep_committed_before_it_stopped_is_in_its_error(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """The block is reported once, by the row that made it: it must not go with the pass."""
    w = filled_by_the_next_expiry(rig)
    if fails == "next row":
        raw(rig, "UPDATE budget_periods SET spent_nano = 0")  # room for one more
        rig.hold_ok(w, "C", "0", lease_ms=LEASE_MS + 1)  # due after B
        raw(rig, f"UPDATE budget_periods SET spent_nano = {TOP - E('3')}")
    run, calls = rig.ledger._run, []  # type: ignore[attr-defined]

    async def down_after_b(make_flow: Any, **kw: bool) -> Any:  # noqa: ANN401
        calls.append(1)
        if len(calls) > 2:  # the list of due holds, then B; after that the next hold or the grants
            raise LedgerUnavailable("gone")
        return await run(make_flow, **kw)

    with monkeypatch.context() as down:
        down.setattr(rig.ledger, "_run", down_after_b)
        with pytest.raises(SweepStopped) as caught:
            rig.run(rig.ledger.sweep_expired(LATER + 1))
    done = caught.value.done
    assert (done.expired, done.full, done.failed) == (("B",), ("B",), ())
    assert [a.kind for a in done.alerts] == [AlertKind.BLOCKED]
    assert type(caught.value.error) is LedgerUnavailable
    assert rig.totals(w).review_required_at is not None
    assert rig.run(rig.ledger.sweep_expired(LATER + 1)).alerts == ()  # never again


def test_m23_a_sweep_that_did_nothing_ends_with_the_error_itself(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(make_flow: Any, **kw: bool) -> Any:  # noqa: ANN401
        raise LedgerUnavailable("gone")

    monkeypatch.setattr(rig.ledger, "_run", down)
    with pytest.raises(LedgerUnavailable) as caught:
        rig.run(rig.ledger.sweep_expired(LATER))
    assert not isinstance(caught.value, SweepStopped)


def test_t_int_04_m23_a_batch_full_of_bad_holds_does_not_hide_the_ones_behind_it(rig: Rig) -> None:
    w = rig.world("100")
    bad = [f"A{n}" for n in range(5)]
    for rid in (*bad, "B", "C"):
        rig.hold_ok(w, rid, "1")
    break_meta(rig, *bad)
    done = rig.run(rig.ledger.sweep_expired(LATER, batch=2))
    assert (done.expired, stuck(done)) == (("B", "C"), tuple(bad))


def test_m23_a_budget_that_cannot_be_normalised_never_blocks_the_others(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = rig.world("10", org_cap="20")
    for budget in (w.budget, w.extra[0]):
        rig.run(
            rig.ledger.create_grant(
                budget.id, amount_nano=E("5"), valid_from=T0, valid_until=T0 + 10, actor="a",
                reason="r", now=T0,
            )
        )  # fmt: skip
    rig.hold_ok(w, "A", "15")
    raw(rig, f"UPDATE budgets SET soft_pct = 99 WHERE id = '{w.budget.id}'")

    real = common.budget_from

    def broken(row: dict[str, Any], *args: Any) -> Any:  # noqa: ANN401
        if row["soft_pct"] == 99:
            raise TypeError("damaged row")
        return real(row, *args)

    raw(rig, f"UPDATE budgets SET cap_nano = {E('1')} WHERE id = '{w.extra[0].id}'")
    monkeypatch.setattr(common, "budget_from", broken)
    done = rig.run(rig.ledger.sweep_expired(T0 + 100))
    assert done.normalised == (w.extra[0].id,)
    assert done.failed == (FailedRow(w.budget.id, "TypeError", budget=True),)


def test_m23_a_ledger_that_does_not_answer_ends_the_sweep_with_its_error(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passing over bad rows must not turn an outage into a sweep that says all is well."""
    w = rig.world("10")
    for rid in ("A", "B"):
        rig.hold_ok(w, rid, "1")
    run, calls = rig.ledger._run, []  # type: ignore[attr-defined]

    async def down_after_the_list(make_flow: Any, **kw: bool) -> Any:  # noqa: ANN401
        calls.append(1)
        if len(calls) > 1:
            raise LedgerUnavailable("gone")
        return await run(make_flow, **kw)

    monkeypatch.setattr(rig.ledger, "_run", down_after_the_list)
    with pytest.raises(LedgerUnavailable):
        rig.run(rig.ledger.sweep_expired(LATER))
    assert len(calls) == 3  # the list, the first hold, the check that the ledger answers


# --- rows damaged by releases up to 0.6.1 ----------------------------------------------------


@pytest.fixture
def lite(rig: Rig) -> Rig:
    if rig.kind != "sqlite":
        pytest.skip("only SQLite turns an overflowing sum into a float")
    return rig


def old_sum(rig: Rig, column: str, amount: int) -> None:
    """The statement earlier releases ran: SQLite adds two integers into a float past int64."""
    raw(rig, f"UPDATE budget_periods SET {column} = {column} + {amount}")


def damaged_held(rig: Rig, w: World, ids: tuple[str, ...], worst: int) -> None:
    """Pending holds whose sum passed int64, as the old admission let them add up."""
    for rid in ids:
        raw(rig, "UPDATE budget_periods SET held_nano = 0")
        assert isinstance(rig.hold_nano(w, rid, worst, T0), Held)
    raw(rig, "UPDATE budget_periods SET held_nano = 0")
    for _ in ids:
        old_sum(rig, "held_nano", worst)
    ((kind,),) = raw(rig, "SELECT typeof(held_nano) FROM budget_periods")
    assert kind == "real"


def test_t_int_05_m22_a_spent_damaged_by_an_earlier_release_reads_as_full_and_hides_no_budget(
    lite: Rig,
) -> None:
    rig = lite
    w = rig.world("10", strict_overrun=False, org_cap="20")
    rig.hold_ok(w, "A", "1")
    rig.settle("A", "1")
    rig.hold_ok(w, "B", "1")
    raw(
        rig,
        "UPDATE budget_periods SET spent_nano = spent_nano + 9223372036854775807, "
        "overrun_nano = overrun_nano + 9223372036854775807 + 1 "
        f"WHERE budget_id = '{w.budget.id}'",
    )
    assert not all_integers(rig)
    assert figures(rig, w) == (TOP, E("1"), TOP)
    for scope in (w.scope, w.parent):  # every list stays readable, and so does /status's
        assert len(rig.run(rig.ledger.list_budgets(scope.id, T0))) == 1
    due = rig.run(rig.ledger.budget_alert_candidates(T0, 10))
    assert [v.budget.id for v in due] == [w.budget.id]  # the full one
    assert refusal(rig.hold_nano(w, "C", 1, T0))[0] == "budget_exhausted"
    grant(rig, w, 5, T0, T0 + 10)
    rig.run(rig.ledger.ack_overrun(w.budget.id, actor="a", reason="r", now=T0))
    assert rig.run(rig.ledger.sweep_expired(T0 + 20)).failed == ()
    rig.settle("B", "1")  # the next booking stores the exact integer again
    assert figures(rig, w) == (TOP, 0, TOP) and all_integers(rig)
    assert refusal(rig.hold_nano(w, "D", 1, T0))[0] == "budget_exhausted"
    rig.disable_budget(w.budget.id)  # the way out of a full lifetime budget: a new one
    fresh = rig.run(rig.ledger.create_budget(w.scope.id, Period.NONE, E("5"), now=T0))
    rig.hold_ok(w, "E", "1")
    assert rig.totals(w, budget=fresh).held_nano == E("1")


@pytest.mark.parametrize("close", ["settle", "release", "sweep"])
def test_t_int_05_m22_a_held_damaged_by_an_earlier_release_is_exact_again_after_the_next_close(
    lite: Rig, close: str
) -> None:
    rig = lite
    w = top_world(rig, strict_overrun=False)
    assert isinstance(rig.hold_nano(w, "keep", 1001, T0, lease_ms=DAY_MS), Held)
    damaged_held(rig, w, ("A", "B"), 8 * 10**18 + 7)
    old_sum(rig, "held_nano", 1001)
    assert refusal(rig.hold_nano(w, "C", 1, T0))[0] == "budget_exhausted"  # unknown: closed
    for rid in ("A", "B"):
        if close == "settle":
            assert rig.settle_nano(rid, 1, T0).applied
        elif close == "release":
            assert rig.release(rid).applied
    if close == "sweep":
        done = rig.run(rig.ledger.sweep_expired(LATER))
        assert (done.expired, done.failed) == (("A", "B"), ())
    spent, held, _ = figures(rig, w)
    assert held == 1001 and all_integers(rig)  # not a thousand nano off
    assert spent == {"settle": 2, "release": 0, "sweep": TOP}[close]
    rig.release("keep")
    assert figures(rig, w)[1] == 0


def test_t_int_05_m22_holds_that_add_up_past_int64_all_close_and_refuse_others_meanwhile(
    lite: Rig,
) -> None:
    rig = lite
    w = top_world(rig, strict_overrun=False)
    ids = ("A", "B", "C", "D")
    damaged_held(rig, w, ids, NINE)
    for n, left in enumerate((TOP, TOP, NINE)):  # three, two and one hold of 9e18 still pending
        assert refusal(rig.hold_nano(w, f"X{n}", 1, T0))[0] == "budget_exhausted"
        assert rig.release(ids[n]).applied
        assert all_integers(rig) and figures(rig, w)[1] == left
    assert rig.settle_nano("D", 1, T0).applied
    assert figures(rig, w)[:2] == (1, 0)  # exact again, nothing lost and nothing kept


def test_t_int_05_m22_a_held_left_too_low_by_rounding_never_stops_a_hold_from_closing(
    rig: Rig,
) -> None:
    """Rounded back into an integer, so nothing marks it: the CHECK used to stop the last close."""
    w = top_world(rig)
    for rid in ("A", "B"):
        assert isinstance(rig.hold_nano(w, rid, 4 * 10**18 + 1, T0), Held)
    raw(rig, "UPDATE budget_periods SET held_nano = 8000000000000000000")  # 2 too low
    assert rig.release("A").applied
    assert rig.release("B").applied
    assert figures(rig, w)[1] == 0


@pytest.mark.parametrize("close", ["settle", "late"])
def test_t_int_05_m22_an_overrun_is_judged_on_the_repaired_held(lite: Rig, close: str) -> None:
    """Spent and held end exactly at the cap: a hold counted twice would block."""
    rig = lite
    w = rig.world("5")
    rig.hold_ok(w, "A", "1")
    rig.hold_ok(w, "keep", "3", lease_ms=DAY_MS)
    if close == "late":
        assert rig.sweep(LATER) == ("A",)
    raw(rig, "UPDATE budget_periods SET held_nano = 9.3e18")
    done = rig.settle("A", "2", LATER)
    assert done.applied and done.review_flagged == () and done.alerts == ()
    if close == "settle":
        assert [r.room_nano for r in done.rooms] == [0]
    assert rig.totals(w).review_required_at is None
    assert figures(rig, w) == (E("2"), E("3"), E("1")) and all_integers(rig)


@pytest.mark.parametrize("wrong", [0, 5, TOP])
def test_t_int_05_m22_a_patch_of_a_budget_puts_its_held_right_and_audits_it(
    rig: Rig, wrong: int
) -> None:
    w = rig.world("10")
    rig.hold_ok(w, "A", "1")
    raw(rig, f"UPDATE budget_periods SET held_nano = {wrong}")
    set_cap(rig, w, None, note="repair")
    assert figures(rig, w)[1] == E("1")
    rows = rig.run(rig.ledger.list_audit(since=0, until=None, actor=None, before=None, limit=50))
    (repair,) = [r for r in rows if r.action == "budget.repair"]
    assert f'"held_nano": {wrong}' in str(repair.before)
    assert f'"held_nano": {E("1")}' in str(repair.after)
    set_cap(rig, w, None, note="again")
    rows = rig.run(rig.ledger.list_audit(since=0, until=None, actor=None, before=None, limit=50))
    assert sum(r.action == "budget.repair" for r in rows) == 1  # nothing left to repair


def test_t_int_05_m22_a_change_repairs_a_float_row_at_once(lite: Rig) -> None:
    rig = lite
    w = top_world(rig, strict_overrun=False)
    damaged_held(rig, w, ("A", "B"), 5 * 10**18)
    rig.release("B")  # exact again: 5e18 held
    old_sum(rig, "spent_nano", TOP)
    old_sum(rig, "spent_nano", 1)
    set_cap(rig, w, None, note="repair")
    assert figures(rig, w)[:2] == (TOP, 5 * 10**18) and all_integers(rig)


def test_m22_holds_that_add_up_past_int64_are_not_audited_as_repaired_every_time(lite: Rig) -> None:
    rig = lite
    w = top_world(rig)
    damaged_held(rig, w, ("A", "B"), NINE)
    for n in range(3):
        set_cap(rig, w, None, note=f"n{n}")
        assert figures(rig, w)[1] == TOP and all_integers(rig)
    raw_rows = raw(rig, "SELECT before, after FROM admin_audit WHERE action = 'budget.repair'")
    ((_, after),) = raw_rows  # the float became an integer once; after that nothing changes
    assert json.loads(after)["held_nano"] == TOP  # what was stored, not what it stands for


def test_m22_a_grant_or_an_ack_repairs_nothing(rig: Rig) -> None:
    w = rig.world("10")
    rig.hold_ok(w, "A", "1")
    raw(rig, "UPDATE budget_periods SET held_nano = 5")
    grant(rig, w, 7)
    rig.run(rig.ledger.ack_overrun(w.budget.id, actor="a", reason="r", now=T0))
    assert figures(rig, w)[1] == 5


def test_m22_a_change_to_a_healthy_budget_with_holds_in_flight_repairs_nothing(rig: Rig) -> None:
    w = rig.world("10", period=Period.DAY)
    rig.hold_ok(w, "A", "1")
    rig.hold_ok(w, "B", "2", T0 + DAY_MS)
    rig.settle("A", "0.5")
    before = [rig.totals(w, t) for t in (T0, T0 + DAY_MS)]
    set_cap(rig, w, E("9"), T0 + DAY_MS)
    after = [rig.totals(w, t) for t in (T0, T0 + DAY_MS)]
    assert [(t.spent_nano, t.held_nano) for t in before] == [
        (t.spent_nano, t.held_nano) for t in after
    ]
    rows = rig.run(rig.ledger.list_audit(since=0, until=None, actor=None, before=None, limit=50))
    assert "budget.repair" not in {r.action for r in rows}


def test_m22_a_number_the_driver_cannot_bind_is_the_ledgers_own_error(rig: Rig) -> None:
    """Both backends answer alike, so the pipeline's handling of one is the other's."""
    w = rig.world("10")
    with pytest.raises(LedgerUnavailable):
        rig.hold(w, "A", "1", lease_ms=2**70)
    assert isinstance(rig.ledger, PostgresLedger) is (rig.kind == "postgres")
    rig.hold_ok(w, "B", "1")
