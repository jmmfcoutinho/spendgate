"""The bounds on sums (M-22) with the scope chain (M-24) and the charge a close reports (M-04).

Each rule has its own tests; these are the calls that need two of them at once.
"""

import pytest

from spendgate.core.budgets import AlertKind
from spendgate.core.outcomes import ReservationState
from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.port import Held, Settlement
from tests.contract.rig import LEASE_MS, T0, E, Rig
from tests.contract.test_ledger_int64 import TOP, figures, raw, refusal, top_world
from tests.contract.test_scope_chain import Deep, reason

LATER = T0 + LEASE_MS + 1


def spent(rig: Rig, scope_id: str) -> list[int]:
    return [t.spent_nano for t in rig.run(rig.ledger.totals(scope_id, T0))]


def session_of(rig: Rig, rid: str) -> str:
    ((scope_id,),) = raw(rig, f"SELECT session_id FROM reservations WHERE id = '{rid}'")  # noqa: S608
    assert isinstance(scope_id, str)
    return scope_id


def kept(rig: Rig, rid: str) -> int | None:
    row = rig.run(rig.ledger.get_reservation(rid))
    assert row is not None
    return row.charged_nano


def test_m22_m24_a_session_call_that_passes_int64_fills_every_budget_up_to_the_org(
    rig: Rig,
) -> None:
    d = Deep(rig)
    for rid in ("A", "B"):
        assert isinstance(d.hold(rid, "1", "s1"), Held)
    rig.settle("A", "1")
    done = rig.settle_nano("B", TOP, T0)
    assert done.applied and done.full and done.total_nano == TOP
    scopes = (d.scopes[0].id, d.scopes[-1].id, session_of(rig, "B"))
    held = {t.budget_id: t for s in scopes for t in rig.run(rig.ledger.totals(s, T0))}
    assert len(held) == 3  # the org's, the user's and the session's own
    assert {(t.spent_nano, t.held_nano) for t in held.values()} == {(TOP, 0)}
    assert set(done.review_flagged) == set(held)
    assert not any("session:" in a.scope_path for a in done.alerts)
    for session in ("s1", "s2", None):  # nor can another session, or none, get past the org
        assert refusal(d.hold(f"C{session}", "0", session))[0] == "budget_exhausted"


@pytest.mark.parametrize("late", [False, True], ids=["in-time", "late"])
def test_m22_m24_a_hold_below_a_nested_session_settles_past_int64_and_names_no_session(
    rig: Rig, late: bool
) -> None:
    """A hold an earlier release admitted on a session nested in another one: no call is admitted
    there any more, but the open hold ends, fills its budgets and tells nobody the outer path."""
    d = Deep(rig)
    for rid, session in (("A", "outer"), ("S", "inner"), ("B", "inner")):
        assert isinstance(d.hold(rid, "1", session), Held)
    rig.settle("S", "1")
    outer, inner = session_of(rig, "A"), session_of(rig, "B")
    raw(rig, f"UPDATE scopes SET parent_id = '{outer}' WHERE id = '{inner}'")  # noqa: S608
    assert reason(d.hold("C", "0", "inner")) == "scope_chain"
    if late:
        swept = rig.run(rig.ledger.sweep_expired(LATER))
        assert set(swept.expired) == {"A", "B"} and swept.failed == ()
    done = rig.settle_nano("B", TOP, LATER)
    assert (done.applied, done.late, done.full, done.total_nano) == (True, late, True, TOP)
    (own,) = rig.run(rig.ledger.totals(inner, T0))
    assert (own.spent_nano, own.held_nano) == (TOP, 0)
    (shown,) = {a.scope_path for a in done.alerts if a.budget_id == own.budget_id}
    assert shown == "" and not any("session:" in a.scope_path for a in done.alerts)
    assert spent(rig, d.scopes[0].id) == [TOP]


def test_m21_m24_a_session_limit_too_large_is_refused_on_the_whole_chain_and_writes_nothing(
    rig: Rig,
) -> None:
    d = Deep(rig)
    key = rig.add_key(d.world, "key-2", SessionDefaults(max_steps=TOP + 1))
    before = raw(rig, "SELECT COUNT(*) FROM scopes")
    result = rig.hold(d.world, "A", "1", key=key, session="s1")
    assert refusal(result)[0] == "session_limit_reached"
    assert raw(rig, "SELECT COUNT(*) FROM scopes") == before
    rig.run(rig.ledger.disable_scope(d.scopes[0].id, actor="a", now=T0))
    assert reason(rig.hold(d.world, "B", "1", key=key, session="s1")) == "scope_disabled"


# --- the charge a close reports, when the period is full -----------------------------------------


def full_behind(rig: Rig) -> Settlement:
    """Hold A is swept in a period that the overrun of call B left no room for it in."""
    w = top_world(rig, strict_overrun=False)
    rig.hold_ok(w, "B", "1")
    rig.hold_ok(w, "A", "5")
    rig.settle_nano("B", TOP - E("3"), T0)
    swept = rig.run(rig.ledger.sweep_expired(LATER))
    assert (swept.expired, swept.full) == (("A",), ("A",))
    assert figures(rig, w)[:2] == (TOP, 0)
    return Settlement(False, ReservationState.EXPIRED, total_nano=E("5"))


@pytest.mark.parametrize("close", ["settle-below", "settle-above", "settle-top", "release"])
def test_m04_m22_a_close_after_a_sweep_in_a_full_period_reports_the_charge_kept(
    rig: Rig, close: str
) -> None:
    swept = full_behind(rig)
    if close == "release":
        done = rig.release("A")
        assert done == swept
    else:
        charge = {"settle-below": E("1"), "settle-above": E("7"), "settle-top": TOP}[close]
        done = rig.settle_nano("A", charge, LATER)
        assert (done.applied, done.late) == (True, True)
        assert done.total_nano == max(E("5"), charge)
        assert done.full is (charge > E("5"))  # only an overrun is booked again
    assert done.total_nano == kept(rig, "A")
    (period,) = raw(rig, "SELECT spent_nano, held_nano FROM budget_periods")
    assert period == (TOP, 0)
    again = rig.settle_nano("A", E("9"), LATER)  # whoever closes next reads the same charge
    if close != "release":
        assert not again.applied and again.total_nano == done.total_nano


def test_m04_m22_a_settle_that_fills_the_period_reports_its_exact_charge(rig: Rig) -> None:
    w = rig.world("10")
    rig.hold_ok(w, "A", "1")
    rig.settle("A", "1")
    rig.hold_ok(w, "B", "1")
    done = rig.settle_nano("B", TOP - 1, T0)
    assert done.full and done.total_nano == TOP - 1 == kept(rig, "B")
    assert figures(rig, w)[0] == TOP
    assert [a.kind for a in done.alerts] == [AlertKind.CAP_BREACHED, AlertKind.BLOCKED]
    assert rig.settle_nano("B", 1, T0).total_nano == TOP - 1  # a repeat reports it too
