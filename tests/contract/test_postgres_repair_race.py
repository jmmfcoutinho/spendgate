"""Repairs against the operations they race with, on Postgres (T-INT-05, M-22).

A repair adds `held` up from the pending holds and writes the whole period row back, `spent` too.
That is right only because its reads follow the budget lock. A PATCH repairs, and so does a settle,
a release, a late settle or the sweeper that meets a damaged `held`. Two gateways queue behind a
lock the test holds, so the second one really waits while the first one commits: had it read before
the lock it would write back what it read, a `held` without its hold and a `spent` without the
other's charge.

What each case can find. The second one of a pair is under test, and only if the first one changes
what it would have read:
- against a PATCH, only `op-first` with a damaged `held` tests the PATCH's reads; a hold and a
  release change no `spent`, so there only `held` can tell. `patch-first` (a PATCH changes no
  `spent`) and an undamaged `held` (nothing to repair) look for errors, deadlocks and a wrong final
  `held`;
- of two closes, a release that goes first changes no `spent`, and a release or a late settle reads
  with the settle's own statements; the sweeper has its own.
"""

import asyncio
import contextlib
import threading
import time
import uuid
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from spendgate.core.outcomes import Outcome
from spendgate.ledger.port import SweepResult
from spendgate.ledger.postgres import PostgresLedger
from tests.contract.rig import LEASE_MS, T0, E, Rig, World, attempt, open_ledger, workdir_location

pytestmark = pytest.mark.postgres

TOP = 2**63 - 1
LATER = T0 + LEASE_MS + 1
_GUARD_S = 60.0
OPS = ("settle", "overrun", "release", "expire", "late", "hold")
SPENT = {"settle": "1", "overrun": "5", "release": "0", "expire": "1", "late": "5", "hold": "0"}


class Race:
    """One budget, two gateways and an outside lock."""

    def __init__(self, directory: Path, new_id: Callable[[], str]) -> None:
        # Not derived from the test: another run on this server would count as ours.
        self.name = f"sg-race-{uuid.uuid4().hex}"
        location = workdir_location("postgres", directory)
        # The forced waits must not run into the 2 s lock_timeout on a busy machine.
        options = f"{conninfo_to_dict(location)['options']} -c lock_timeout=60s"
        options += " -c statement_timeout=60s -c idle_in_transaction_session_timeout=60s"
        location = make_conninfo(location, options=options, application_name=self.name)
        self.rig = Rig("postgres", location, new_id)
        self.other = open_ledger("postgres", location)
        # Not the gateways' application_name: these never count as waiters.
        self.sql = psycopg.connect(location, autocommit=True, application_name="sg-test")
        self.lock = psycopg.connect(location, application_name="sg-test")

    def close(self) -> None:
        assert isinstance(self.other, PostgresLedger)
        self.rig.run(self.other.aclose())
        self.sql.close()
        self.lock.close()
        self.rig.close()

    def waiting(self, count: int) -> None:
        """Return once exactly `count` gateway sessions wait for a lock, queued behind ours. No
        sleeping: each look is a query round trip; the deadline only turns a hang into a failure.

        Only this test's sessions carry its name; any more than expected means that something else
        does, and then nothing here proves that the operations waited.
        """
        deadline = time.monotonic() + _GUARD_S
        query = (
            "SELECT count(*), COALESCE(bool_or(%s = ANY (pg_blocking_pids(pid))), false) "
            "FROM pg_stat_activity WHERE application_name = %s AND wait_event_type = 'Lock'"
        )
        while time.monotonic() < deadline:
            row = self.sql.execute(query, (self.lock.info.backend_pid, self.name)).fetchone()
            assert row is not None
            seen, behind_ours = row
            assert seen <= count, f"{seen} sessions wait, {count} expected"
            if seen == count and behind_ours:
                return
        raise AssertionError(f"{count} waiting sessions never seen")

    def figures(self) -> tuple[int, int, int]:
        """(spent, held, the sum of the pending holds), read raw."""
        row = self.sql.execute(
            "SELECT p.spent_nano, p.held_nano, "
            "(SELECT CAST(COALESCE(SUM(i.held_nano), 0) AS BIGINT) FROM reservations r "
            "JOIN reservation_items i ON i.reservation_id = r.id WHERE r.state = 'pending') "
            "FROM budget_periods p"
        ).fetchone()
        assert row is not None
        return row

    def queued(
        self,
        w: World,
        first: Callable[[], Coroutine[Any, Any, object]],
        second: Callable[[], Coroutine[Any, Any, object]],
    ) -> list[object]:
        async def go() -> list[object]:
            self.lock.execute("SELECT 1 FROM budgets WHERE id = %s FOR UPDATE", (w.budget.id,))
            one = asyncio.ensure_future(first())
            await asyncio.to_thread(self.waiting, 1)
            two = asyncio.ensure_future(second())
            await asyncio.to_thread(self.waiting, 2)
            self.lock.commit()
            return list(await asyncio.gather(one, two))

        return self.rig.run(go())


@pytest.fixture
def race(postgres_url: str, tmp_path: Path, new_id: Callable[[], str]) -> Iterator[Race]:
    made = Race(tmp_path, new_id)
    yield made
    made.close()


type Op = Callable[[], Coroutine[Any, Any, object]]


def operation(  # noqa: PLR0913 - a test helper with defaults
    race: Race, w: World, op: str, now: int, rid: str = "A", *, other: bool = False
) -> Op:
    """`op` on the hold `rid` of 1 unit, from the first gateway or the other one."""
    ledger = race.other if other else race.rig.ledger
    charge = E("5") if op in {"overrun", "late"} else E("1")
    made = (attempt(1, Outcome.OK, charge, now),)
    free = (attempt(1, Outcome.THROTTLED, 0, now, True),)
    if op == "release":
        return lambda: ledger.release(rid, free, now)
    if op == "expire":
        return lambda: ledger.sweep_expired(now)
    if op == "hold":
        return lambda: ledger.hold(race.rig.request(w, "C", "3", now))
    return lambda: ledger.settle(rid, charge, made, now)


def clean(result: object) -> bool:
    """A sweep reports a row it could not process in its result: any other failure raises."""
    return not (isinstance(result, SweepResult) and result.failed)


@pytest.mark.parametrize("damage", [None, E("3") + 77, 0, TOP], ids=["ok", "high", "0", "top"])
@pytest.mark.parametrize("order", ["op-first", "patch-first"])
@pytest.mark.parametrize("op", OPS)
def test_t_int_05_m22_a_repair_never_loses_what_it_races_with(
    race: Race, op: str, order: str, damage: int | None
) -> None:
    rig = race.rig
    w = rig.world("1000000")
    rig.hold_ok(w, "A", "1")
    rig.hold_ok(w, "B", "2", lease_ms=10 * LEASE_MS)
    if op == "late":
        assert rig.sweep(LATER) == ("A",)
    now = LATER if op in {"expire", "late"} else T0
    if damage is not None:
        race.sql.execute("UPDATE budget_periods SET held_nano = %s", (damage,))

    def patch() -> Coroutine[Any, Any, object]:
        return race.other.update_budget(w.budget.id, actor="a", now=now, note="n")

    run = operation(race, w, op, now)
    both = (run, patch) if order == "op-first" else (patch, run)
    results = race.queued(w, *both)
    assert all(clean(r) for r in results)
    spent, held, pending = race.figures()
    blocked = op == "hold" and damage == TOP and order == "op-first"  # refused: unknown is closed
    assert pending == E("2") + (E("1") if op == "hold" else 0) + (
        E("3") if op == "hold" and not blocked else 0
    )
    assert held == pending
    assert spent == E(SPENT[op])


CLOSES = ("settle", "overrun", "release", "late", "expire")
PAIRS = [(a, b) for a in CLOSES for b in CLOSES if (a, b) != ("expire", "expire")]


@pytest.mark.parametrize("damage", [0, TOP], ids=["0", "top"])
@pytest.mark.parametrize(("first", "second"), PAIRS, ids=[f"{a}-{b}" for a, b in PAIRS])
def test_t_int_05_m22_two_closes_that_both_repair_lose_no_charge(
    race: Race, first: str, second: str, damage: int
) -> None:
    """The second one reads after the first one committed. A `held` of 0 is damage to a close that
    takes a hold off it; a late settle takes none off, so only `top` is damage to it."""
    rig = race.rig
    w = rig.world("1000000")
    rig.hold_ok(w, "keep", "2", lease_ms=100 * LEASE_MS)
    now = LATER + 10
    for rid, op in (("A", first), ("B", second)):
        # A late one is swept now (LATER), an expiring one only by the sweep under test (`now`).
        lease = {"late": LEASE_MS, "expire": LEASE_MS + 5}.get(op, 10 * LEASE_MS)
        rig.hold_ok(w, rid, "1", lease_ms=lease)
    swept = rig.sweep(LATER)
    assert swept == tuple(r for r, op in (("A", first), ("B", second)) if op == "late")
    race.sql.execute("UPDATE budget_periods SET held_nano = %s", (damage,))
    results = race.queued(
        w, operation(race, w, first, now, "A"), operation(race, w, second, now, "B", other=True)
    )
    assert all(clean(r) for r in results)
    spent, held, pending = race.figures()
    assert spent == E(SPENT[first]) + E(SPENT[second])
    assert pending == E("2")
    if not (first == second == "late" and damage == 0):  # no hold leaves: nothing could notice
        assert held == pending


@pytest.mark.parametrize("second", ["settle", "release", "expire"])
def test_t_int_05_m22_a_close_behind_a_hold_counts_that_hold_in_its_repair(
    race: Race, second: str
) -> None:
    """A hold small enough to leave the damage (a `held` of 0, then 0.5) goes first: the close takes
    1 off and repairs, so it must add up the pending holds after the lock, the new one included."""
    rig = race.rig
    w = rig.world("1000000")
    rig.hold_ok(w, "keep", "2", lease_ms=100 * LEASE_MS)
    rig.hold_ok(w, "B", "1", lease_ms=LEASE_MS if second == "expire" else 100 * LEASE_MS)
    race.sql.execute("UPDATE budget_periods SET held_nano = 0")
    small = rig.request(w, "C", "0.5", LATER, lease_ms=100 * LEASE_MS)
    results = race.queued(
        w, lambda: rig.ledger.hold(small), operation(race, w, second, LATER, "B", other=True)
    )
    assert all(clean(r) for r in results)
    spent, held, pending = race.figures()
    assert (spent, pending) == (E(SPENT[second]), E("2.5"))
    assert held == pending


def test_the_race_counts_only_its_own_waiting_sessions(race: Race, tmp_path: Path) -> None:
    """Guards the tests above: two foreign sessions of the same name that wait for a lock must not
    stand in for the operations, and another run must not take the same name."""
    location = make_conninfo(race.rig.location, application_name=race.name)
    key = race.sql.info.backend_pid  # no other run on this server takes this one
    race.sql.execute("SELECT pg_advisory_lock(%s)", (key,))
    foreign = [psycopg.connect(location, autocommit=True) for _ in range(2)]

    def wait_in_vain(c: psycopg.Connection[Any]) -> None:
        with contextlib.suppress(psycopg.Error):  # ended below
            c.execute("SELECT pg_advisory_lock(%s)", (key,))

    threads = [threading.Thread(target=wait_in_vain, args=(c,)) for c in foreign]
    for thread in threads:
        thread.start()
    pids = [c.info.backend_pid for c in foreign]
    query = "SELECT count(*) FROM pg_stat_activity WHERE pid = ANY(%s) AND wait_event_type = 'Lock'"
    deadline = time.monotonic() + _GUARD_S
    while race.sql.execute(query, (pids,)).fetchone() != (2,):
        assert time.monotonic() < deadline
    try:
        with pytest.raises(AssertionError, match="2 sessions wait, 1 expected"):
            race.waiting(1)
    finally:
        race.sql.execute("SELECT pg_advisory_unlock_all()")
        unlock = "SELECT pg_terminate_backend(pid) FROM unnest(%s::int[]) AS p(pid)"
        race.sql.execute(unlock, (pids,))  # ours alone, by pid: the two wait for each other
        for thread in threads:
            thread.join()
        for c in foreign:
            c.close()
    other = Race(tmp_path, lambda: "x")
    assert other.name != race.name
    other.close()
