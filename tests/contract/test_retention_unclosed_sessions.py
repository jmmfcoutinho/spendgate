"""T-ADM-21: retention also deletes a session that is over but that no call ever closed.

A session is closed by the next call that uses it, so one that was simply left is never closed. It
is deleted once, at the retention boundary, its own limits had ended it: the next call could only
have restarted or refused it. A session a call could still continue keeps its row, so its budget,
steps and time are never given out twice.
"""

import pytest

from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.port import Held, Refused
from spendgate.ledger.usage import DAY_MS, retention_boundary
from tests.contract.rig import T0, Rig, World
from tests.contract.test_scope_chain import old_key, sql

DAYS = 90
NOW = T0 + 200 * DAY_MS
BOUNDARY = retention_boundary(NOW, DAYS)
DAY_S = DAY_MS // 1_000
ENDED = {
    "idle": SessionDefaults(idle_seconds=60),
    "time": SessionDefaults(max_seconds=60),
    "steps": SessionDefaults(max_steps=1),
    "idle, with a budget": SessionDefaults(budget_nano=10**12, idle_seconds=60),
}
GOING = {
    "no limit": SessionDefaults(),
    "only a budget": SessionDefaults(budget_nano=10**12),
    "steps left": SessionDefaults(max_steps=2),
    "idle for less than it may": SessionDefaults(idle_seconds=110 * DAY_S),
    "time left": SessionDefaults(max_seconds=110 * DAY_S),
    "the largest numbers": SessionDefaults(
        max_steps=2**63 - 1, max_seconds=2**63 - 1, idle_seconds=2**63 - 1
    ),
}


def left_alone(rig: Rig, w: World, n: int, limits: SessionDefaults, *, settle: bool = True) -> str:
    """One call in a new session, long ago; its scope id."""
    key = rig.add_key(w, f"k{n}", limits)
    held = rig.hold_ok(w, f"r{n}", "1", key=key, session="person.name")
    assert held.session_scope_id is not None
    if settle:
        rig.settle(f"r{n}", "1")
    return held.session_scope_id


def exists(rig: Rig, scope_id: str) -> bool:
    return rig.run(rig.ledger.get_scope(scope_id)) is not None


def purge(rig: Rig, batch: int = 1_000) -> int:
    return rig.run(rig.ledger.delete_calls_older_than(DAYS, NOW, batch)).sessions


@pytest.mark.parametrize("batch", [1, 2, 1_000])
def test_t_adm_21_every_session_that_is_over_is_deleted_and_no_other(rig: Rig, batch: int) -> None:
    w = rig.world("100")
    cases = {n: (name, d) for n, (name, d) in enumerate([*GOING.items(), *ENDED.items()])}
    ids = {name: left_alone(rig, w, n, limits) for n, (name, limits) in cases.items()}
    assert purge(rig, batch) == len(ENDED)
    assert {name for name, i in ids.items() if exists(rig, i)} == set(GOING)
    assert purge(rig, batch) == 0
    assert rig.totals(w).spent_nano == len(ids) * 10**9  # the shared budget keeps what was spent


@pytest.mark.parametrize("name", GOING)
def test_t_adm_21_a_session_that_is_kept_goes_on_where_it_was(rig: Rig, name: str) -> None:
    w = rig.world("100")
    scope = left_alone(rig, w, 0, GOING[name])
    purge(rig)
    key = rig.add_key(w, "k0", GOING[name])
    at = BOUNDARY - 1
    held = rig.hold(w, "again", "1", at, key=key, session="person.name")
    assert isinstance(held, Held) and held.session_scope_id == scope


@pytest.mark.parametrize("name", ENDED)
def test_t_adm_21_a_session_that_is_deleted_could_not_have_gone_on(rig: Rig, name: str) -> None:
    """The control: without the purge, a call that names it is refused or gets a new session."""
    w = rig.world("100")
    scope = left_alone(rig, w, 0, ENDED[name])
    key = rig.add_key(w, "k0", ENDED[name])
    again = rig.hold(w, "again", "1", BOUNDARY, key=key, session="person.name")
    assert isinstance(again, Refused) or again.session_scope_id != scope


@pytest.mark.parametrize("field", ["idle_seconds", "max_seconds"])
@pytest.mark.parametrize(("over_s", "gone"), [(-1, False), (0, False), (1, True)])
def test_t_adm_21_it_must_have_been_over_at_the_boundary(
    rig: Rig, field: str, over_s: int, gone: bool
) -> None:
    w = rig.world("100")
    seconds = (BOUNDARY - T0) // 1_000 - over_s
    idle = SessionDefaults(idle_seconds=seconds)
    limits = idle if field == "idle_seconds" else SessionDefaults(max_seconds=seconds)
    scope = left_alone(rig, w, 0, limits)
    purge(rig)
    assert exists(rig, scope) is not gone


def test_t_adm_21_activity_after_the_boundary_keeps_it(rig: Rig) -> None:
    w = rig.world("100")
    scope = left_alone(rig, w, 0, SessionDefaults(max_steps=1))
    sql(rig, "UPDATE scopes SET last_activity_at = :at WHERE id = :id", at=BOUNDARY, id=scope)
    assert purge(rig) == 0 and exists(rig, scope)


def test_t_adm_21_what_keeps_a_closed_session_keeps_this_one_too(rig: Rig) -> None:
    w = rig.world("100")
    over = SessionDefaults(idle_seconds=60)
    pending = left_alone(rig, w, 0, over, settle=False)
    with_key, with_child = left_alone(rig, w, 1, over), left_alone(rig, w, 2, over)
    old_key(rig, "legacy", with_key)
    sql(
        rig,
        "INSERT INTO scopes (id, kind, parent_id, name, path, created_at, step_count, "
        "last_activity_at) VALUES ('child', 'session', :parent, 'child', 'child', 1, 0, 1)",
        parent=with_child,
    )
    assert purge(rig, 1) == 0
    assert all(exists(rig, i) for i in (pending, with_key, with_child))
