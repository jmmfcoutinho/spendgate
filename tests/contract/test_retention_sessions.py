"""A session something still refers to is kept, and does not keep the others (ADR-0041).

Up to 0.6.1 a key could be placed on a session scope. Its foreign key refused the session's DELETE,
which took the whole purge batch with it, at every run, also after the key was revoked.
"""

import sqlite3
from pathlib import Path

import pytest

from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.port import Held
from tests.contract.rig import T0, Rig
from tests.contract.test_scope_chain import old_key, sql

DAY = 86_400_000
LATER = T0 + 200 * DAY


def closed_sessions(rig: Rig, names: list[str]) -> list[str]:
    w = rig.world("100", session_defaults=SessionDefaults(max_steps=50))
    ids: list[str] = []
    for name in names:
        held = rig.hold(w, name, "1", session=name)
        assert isinstance(held, Held) and held.session_scope_id is not None
        rig.settle(name, "1")
        sql(
            rig, "UPDATE scopes SET closed_at = :at WHERE id = :id",
            at=T0 + len(ids), id=held.session_scope_id,
        )  # fmt: skip
        ids.append(held.session_scope_id)
    return ids


def left(rig: Rig, ids: list[str]) -> list[bool]:
    return [rig.run(rig.ledger.get_scope(i)) is not None for i in ids]


@pytest.mark.parametrize("batch", [1, 2, 1_000])
def test_a_key_on_a_session_scope_keeps_that_session_and_no_other(rig: Rig, batch: int) -> None:
    ids = closed_sessions(rig, ["a", "b", "c", "d"])
    old_key(rig, "legacy", ids[0])  # the oldest: first in every batch
    rig.run(rig.ledger.revoke_key("legacy", actor="op", now=T0))
    sql(
        rig,
        "INSERT INTO scopes (id, kind, parent_id, name, path, created_at, step_count) "
        "VALUES ('child', 'session', :parent, 'child', 'child', 1, 0)",
        parent=ids[1],
    )
    done = rig.run(rig.ledger.delete_calls_older_than(90, LATER, batch))
    assert done.sessions == 2 and left(rig, ids) == [True, True, False, False]
    again = rig.run(rig.ledger.delete_calls_older_than(90, LATER, batch))  # and it stays quiet
    assert again.sessions == 0


def test_everything_that_refers_to_a_scope_is_known_to_the_purge(tmp_path: Path) -> None:
    """A new foreign key to `scopes` or `budgets` must be purged with the session or keep it."""
    root = Path(__file__).parents[2] / "src/spendgate/ledger/migrations/sqlite"
    db = sqlite3.connect(tmp_path / "x.db")
    try:
        for file in sorted(root.glob("*.sql")):
            db.executescript(file.read_text())
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        refs = {
            (t, r[3], r[2])
            for t in tables
            for r in db.execute(f"PRAGMA foreign_key_list({t})")
            if r[2] in {"scopes", "budgets"}
        }
    finally:
        db.close()
    assert refs == {
        ("scopes", "parent_id", "scopes"),  # keeps the session
        ("keys", "scope_id", "scopes"),  # keeps it
        ("budgets", "scope_id", "scopes"),  # goes with it
        ("reservations", "scope_id", "scopes"),  # goes; under another key, that key keeps it
        ("reservations", "session_id", "scopes"),  # goes
        ("reservation_items", "budget_id", "budgets"),  # goes
        ("budget_periods", "budget_id", "budgets"),  # goes
        ("budget_grants", "budget_id", "budgets"),  # goes
    }
