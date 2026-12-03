"""The lock a key write takes: strong enough for the other key writes, too weak to stop a call.

T-ADM-19. A call's hold inserts its reservation, which checks the key's row (`FOR KEY SHARE`) while
it has its budgets locked. A key write that shut that check out closed a cycle through a session
hold, which has the key's row and waits for the budgets: a deadlock, and up to seconds of waiting
for every key under the same budgets (docs/ledger-state-machine.md, lock order).
"""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from spendgate.core.policy import KeyPolicy
from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.admin_port import AdminLedger
from spendgate.ledger.key_types import KeyChange, KeySpec
from spendgate.ledger.port import Held, LedgerUnavailable
from spendgate.ledger.postgres import PostgresLedger
from tests.contract.rig import T0, Rig, World, workdir_location

pytestmark = pytest.mark.postgres

PEPPER = b"p" * 32
WRITES: dict[str, Callable[[AdminLedger, KeyPolicy], Awaitable[object]]] = {
    "update": lambda led, k: led.update_key(
        k.id, lambda _: KeyChange(name="n"), actor="a", now=T0
    ),
    "policy": lambda led, k: led.set_key_policy(k, actor="a", now=T0),
    "expiry": lambda led, k: led.set_key_expiry(k.id, T0 + 1, actor="a", now=T0),
    "rotate": lambda led, k: led.rotate_key(k.id, grace_ms=1, pepper=PEPPER, actor="a", now=T0),
    "revoke": lambda led, k: led.revoke_key(k.id, actor="a", now=T0),
}  # fmt: skip


@pytest.fixture
def world(
    postgres_url: str, tmp_path: Path, new_id: Callable[[], str]
) -> "tuple[Rig, World, KeyPolicy]":
    assert postgres_url  # skips without a server
    rig = Rig("postgres", workdir_location("postgres", tmp_path), new_id)
    w = rig.world("1000")
    spec = KeySpec(w.scope.id, "app", session_defaults=SessionDefaults(max_steps=50))
    key = rig.run(rig.ledger.create_key(spec, pepper=PEPPER, actor="a", now=T0)).record.policy
    return rig, w, key


@pytest.mark.parametrize("write", WRITES)
def test_t_adm_19_a_key_write_does_not_wait_for_a_call_that_checks_the_key(
    world: tuple[Rig, World, KeyPolicy], write: str
) -> None:
    rig, _, key = world
    try:
        with psycopg.connect(rig.location) as call:
            call.execute("SELECT id FROM keys WHERE id = %s FOR KEY SHARE", (key.id,))
            rig.run(asyncio.wait_for(_done(WRITES[write](rig.ledger, key)), 60))
    finally:
        rig.close()


@pytest.mark.parametrize("write", WRITES)
def test_t_adm_19_a_key_write_still_waits_for_another_write_of_the_key(
    world: tuple[Rig, World, KeyPolicy], write: str
) -> None:
    """It waits where it reads the row, not only at its UPDATE: what it decides on cannot move."""
    rig, _, key = world
    try:
        ledger = rig.ledger
        assert isinstance(ledger, PostgresLedger)
        options = f"-c search_path={_schema(rig)} -c lock_timeout=50ms"
        ledger._dsn = make_conninfo(ledger._dsn, options=options)
        with psycopg.connect(rig.location) as other:
            other.execute("UPDATE keys SET name = 'other' WHERE id = %s", (key.id,))
            with pytest.raises(LedgerUnavailable, match="while locking tuple"):
                rig.run(_done(WRITES[write](rig.ledger, key)))
        with psycopg.connect(rig.location) as other:
            other.execute("SELECT id FROM keys WHERE id = %s FOR NO KEY UPDATE", (key.id,))
            with pytest.raises(LedgerUnavailable, match="while locking tuple"):
                rig.run(_done(WRITES[write](rig.ledger, key)))
    finally:
        rig.close()


def test_t_adm_19_a_key_write_between_two_calls_closes_no_cycle(
    world: tuple[Rig, World, KeyPolicy],
) -> None:
    """The order that deadlocked: the row is busy; a session call, the write and a plain call that
    has its budgets queue for it, in that order; the row is let go."""
    rig, w, key = world

    async def scenario() -> None:
        ledger = rig.ledger
        assert isinstance(ledger, PostgresLedger)
        with (
            psycopg.connect(rig.location) as busy,
            psycopg.connect(rig.location, autocommit=True) as watch,
        ):
            busy.execute("SELECT id FROM keys WHERE id = %s FOR UPDATE", (key.id,))
            calls = (
                ledger.hold(rig.request(w, "in-session", "1", key=key, session="s")),
                ledger.set_key_policy(key, actor="a", now=T0),
                ledger.hold(rig.request(w, "plain", "1", key=key)),
            )
            tasks = []
            for n, call in enumerate(calls, start=1):
                tasks.append(asyncio.create_task(_done(call)))
                await _waiting(watch, n)
            busy.rollback()
            first, _, last = await asyncio.gather(*tasks)
        assert isinstance(first, Held) and isinstance(last, Held)
        assert ledger.stats.by_sqlstate["40P01"] == 0

    try:
        rig.run(scenario())
    finally:
        rig.close()


async def _done(call: Awaitable[object]) -> object:
    return await call


async def _waiting(watch: "psycopg.Connection[tuple[object, ...]]", sessions: int) -> None:
    for _ in range(100_000):
        found = watch.execute(
            "SELECT count(DISTINCT l.pid) FROM pg_locks l JOIN pg_locks r ON r.pid = l.pid "
            "WHERE NOT l.granted AND r.granted AND r.relation = 'keys'::regclass"
        ).fetchone()
        if found == (sessions,):
            return
        await asyncio.sleep(0)
    raise AssertionError(f"{sessions} sessions never waited for the key")


def _schema(rig: Rig) -> str:
    with psycopg.connect(rig.location) as conn:
        row = conn.execute("SELECT current_schema()").fetchone()
    assert row is not None
    return str(row[0])
