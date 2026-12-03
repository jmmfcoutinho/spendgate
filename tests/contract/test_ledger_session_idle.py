"""M-44, T-SESS-11: a session is idle only when none of its calls started, ran or ended lately.

`idle_seconds` restarts a session with a fresh session budget, so a session that is still working
must never count as idle: not with a call in flight, and not while its calls follow each other
with no pause, however long each one runs (ADR-0050).
"""

from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.port import Held
from tests.contract.rig import SECOND, T0, E, Rig
from tests.contract.test_ledger_sessions import limit_of, scope_of

IDLE = 10  # seconds
DEFAULTS = SessionDefaults(budget_nano=E("1"), idle_seconds=IDLE)
LONG = 10**9  # a lease no test reaches: only the session rule may refuse


def test_t_sess_11_m44_a_call_in_flight_keeps_its_session_from_restarting(rig: Rig) -> None:
    w = rig.world("1000", session_defaults=DEFAULTS)
    admitted = 0
    for n in range(20):  # each hold starts just past the idle limit of the one before
        now = T0 + n * (IDLE * SECOND + 1)
        held = rig.hold(w, f"r{n}", "1", now, session="s", lease_ms=LONG)
        admitted += isinstance(held, Held)
    assert admitted == 1  # the session budget of 1.00, once
    assert limit_of(rig.hold(w, "last", "1", T0 + 99 * SECOND, session="s")) == "budget"
    assert rig.totals(w).held_nano == E("1")


def test_t_sess_11_m44_calls_back_to_back_keep_their_session_from_restarting(rig: Rig) -> None:
    w = rig.world("1000", session_defaults=DEFAULTS)
    admitted, now = 0, T0
    for n in range(20):  # each call runs longer than idle_seconds; the next starts 1 ms after
        held = rig.hold(w, f"r{n}", "1", now, session="s", lease_ms=LONG)
        if isinstance(held, Held):
            admitted += 1
            rig.settle(f"r{n}", "1", now + (IDLE + 1) * SECOND)
        now += (IDLE + 1) * SECOND + 1
    assert admitted == 1
    assert rig.totals(w).spent_nano == E("1")


def test_t_sess_11_m44_idle_counts_from_the_last_call_that_ended(rig: Rig) -> None:
    w = rig.world("1000", session_defaults=DEFAULTS)
    first = rig.hold_ok(w, "A", "0.1", session="s")
    ended = T0 + 50 * SECOND  # one call, much longer than idle_seconds
    rig.settle("A", "0.1", ended)
    at_limit = ended + IDLE * SECOND  # A ended exactly idle_seconds ago: not idle yet
    held = rig.hold_ok(w, "B", "0.1", at_limit, session="s")
    assert held.session_scope_id == first.session_scope_id
    rig.settle("B", "0.1", at_limit)
    past = at_limit + IDLE * SECOND + 1  # quiet for idle_seconds and 1 ms: restarted
    fresh = rig.hold_ok(w, "C", "0.1", past, session="s")
    assert fresh.session_scope_id != first.session_scope_id
    assert scope_of(rig, first).closed_at == past


def test_t_sess_11_m44_a_released_call_counts_as_activity_too(rig: Rig) -> None:
    w = rig.world("1000", session_defaults=DEFAULTS)
    first = rig.hold_ok(w, "A", "0.6", session="s")
    rig.release("A", T0 + 50 * SECOND)
    again = rig.hold_ok(w, "B", "0.6", T0 + 51 * SECOND, session="s")
    assert again.session_scope_id == first.session_scope_id  # continued, step and budget kept


def test_t_sess_11_m44_another_sessions_call_does_not_keep_this_one_open(rig: Rig) -> None:
    w = rig.world("1000", session_defaults=DEFAULTS)
    other = rig.add_key(w, "key-2", DEFAULTS)
    first = rig.hold_ok(w, "A", "0.6", session="s")
    rig.settle("A", "0.6", T0 + 1)
    later = T0 + 60 * SECOND
    rig.hold_ok(w, "B", "0.1", T0 + 59 * SECOND, session="s2", lease_ms=LONG)  # same key
    rig.hold_ok(w, "C", "0.1", T0 + 59 * SECOND, session="s", key=other, lease_ms=LONG)
    fresh = rig.hold_ok(w, "D", "0.6", later, session="s")
    assert fresh.session_scope_id != first.session_scope_id


def test_t_sess_11_m44_a_busy_session_needs_no_new_session_slot(rig: Rig) -> None:
    capped = SessionDefaults(budget_nano=E("5"), idle_seconds=IDLE, max_new_sessions_per_hour=1)
    w = rig.world("1000", session_defaults=capped)
    first = rig.hold_ok(w, "A", "1", session="s", lease_ms=LONG)
    held = rig.hold_ok(w, "B", "1", T0 + 60 * SECOND, session="s")  # A still runs: not idle
    assert held.session_scope_id == first.session_scope_id
