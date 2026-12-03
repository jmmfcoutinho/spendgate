"""T-ADM-18: a report, however long it runs and however many wait behind it, holds up no call.

On SQLite every transaction shared one connection, so each report stopped every hold until it had
ended; on Postgres the reports of two keys could have every connection of the pool.
"""

import asyncio
import secrets
import threading
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from spendgate.ledger.admin_port import CallFilters, KeyFilters
from spendgate.ledger.engine import LedgerEngine
from spendgate.ledger.port import Held, LedgerUnavailable
from spendgate.ledger.postgres import PostgresLedger
from spendgate.ledger.sql import Flow, q
from spendgate.ledger.sqlite import WAL_LIMIT_BYTES, SqliteLedger
from spendgate.ledger.usage import UsageQuery
from tests.contract.rig import T0, Rig, World, workdir_location

# Advisory locks are the server's, not a schema's: each run of these tests has its own.
LOCK = secrets.randbelow(2**31 - 2) + 1
GUARD_S = 60  # only so that a regression fails instead of hanging
STOP_S = 10  # closing ends a running report at once; waiting for it would be for ever
MANY = 100  # far more than the default thread pool, or any Postgres pool, has room for


def reports(rig: Rig) -> list[Callable[[], Awaitable[object]]]:
    """Every read the admin API makes whose cost grows with what callers or operators create."""
    led = rig.ledger
    return [
        lambda: led.budget_alert_candidates(T0, 10),
        lambda: led.list_keys_page(KeyFilters(), offset=0, limit=10),
        lambda: led.list_scopes(kind=None, parent_id=None, after="", limit=10),
        lambda: led.usage(UsageQuery(("session",)), now=T0),
        lambda: led.list_calls(CallFilters(), before=None, limit=10),
        lambda: led.list_audit(since=0, until=None, actor=None, before=None, limit=10),
    ]


class Gate:
    """A report that has begun and does not end until it is let go."""

    def __init__(self) -> None:
        self.began, self.go = threading.Event(), threading.Event()

    def flow(self) -> Flow[int]:
        rows = yield q("SELECT COUNT(*) AS n FROM scopes")
        self.began.set()
        assert self.go.wait(GUARD_S)
        n = rows[0]["n"]
        assert isinstance(n, int)
        return n


@pytest.fixture
def lite(tmp_path: Path, new_id: Callable[[], str]) -> Iterator[Rig]:
    rig = Rig("sqlite", workdir_location("sqlite", tmp_path), new_id)
    yield rig
    rig.close()


async def begun(gate: Gate) -> None:
    while not gate.began.is_set():
        await asyncio.sleep(0)


@pytest.mark.parametrize("waiting", [0, MANY])
def test_t_adm_18_a_hold_does_not_wait_for_a_report_that_runs(lite: Rig, waiting: int) -> None:
    w, gate, ledger = lite.world("10"), Gate(), lite.ledger
    assert isinstance(ledger, SqliteLedger)

    async def scenario() -> None:
        first = asyncio.create_task(ledger._run(gate.flow, write=False, slow=True))
        try:
            async with asyncio.timeout(GUARD_S):
                await begun(gate)
            line = [asyncio.create_task(ledger.list_scopes(
                kind=None, parent_id=None, after="", limit=1
            )) for _ in range(waiting)]  # fmt: skip
            async with asyncio.timeout(10):
                held = await ledger.hold(lite.request(w, "call", "1"))
                await ledger.release("call", (), T0)
        finally:
            gate.go.set()
        assert isinstance(held, Held) and await first == 2
        await asyncio.gather(*line)

    lite.run(scenario())


def test_t_adm_18_every_growing_report_is_one_of_those(lite: Rig) -> None:
    """Driven for real: while the place for reports is taken, none of them gets through."""
    gate, ledger = Gate(), lite.ledger
    assert isinstance(ledger, LedgerEngine)

    async def scenario() -> None:
        first = asyncio.create_task(ledger._run(gate.flow, write=False, slow=True))
        try:
            await begun(gate)
            line = [asyncio.ensure_future(report()) for report in reports(lite)]
            for _ in range(50):
                await ledger.get_scope("x")  # time for any of them that can to finish
            assert [task.done() for task in line] == [False] * len(line)
        finally:
            gate.go.set()
        await asyncio.gather(first, *line)

    lite.run(scenario())


def test_t_adm_18_a_report_sees_what_was_committed_and_writes_nothing(lite: Rig) -> None:
    w, ledger = lite.world("10"), lite.ledger
    assert isinstance(ledger, SqliteLedger)
    lite.hold_ok(w, "one", "1")
    scopes = lite.run(ledger.list_scopes(kind=None, parent_id=None, after="", limit=9))
    assert {s.id for s in scopes} == {w.parent.id, w.scope.id}

    def writes() -> Flow[None]:
        yield q("UPDATE scopes SET display_name = 'x'")

    with pytest.raises(LedgerUnavailable, match="readonly"):
        lite.run(ledger._run(writes, write=False, slow=True))
    assert len(lite.run(ledger.list_scopes(kind=None, parent_id=None, after="", limit=9))) == 2


def test_t_adm_18_closing_ends_a_report_instead_of_waiting_for_it(lite: Rig) -> None:
    ledger = lite.ledger
    assert isinstance(ledger, SqliteLedger)
    forever = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) "
    forever += "SELECT COUNT(*) FROM n"
    began = threading.Event()

    def endless() -> Flow[None]:
        yield q("SELECT 1 AS x")
        began.set()
        yield q(forever)

    async def scenario() -> None:
        task = asyncio.create_task(ledger._run(endless, write=False, slow=True))
        while not began.is_set():
            await asyncio.sleep(0)
        try:
            await asyncio.wait_for(asyncio.to_thread(ledger.close), STOP_S)
        except TimeoutError:
            assert ledger.reports._conn is not None
            ledger.reports._conn.interrupt()  # only so that a regression fails instead of hanging
            raise
        with pytest.raises(LedgerUnavailable):
            await task

    lite.run(scenario())


def test_t_adm_18_reports_do_not_keep_the_write_ahead_log_growing(
    lite: Rig, tmp_path: Path
) -> None:
    """SQLite starts its log over at a write once no reader needs it, and reports may follow each
    other without a pause. The calls' checkpoints keep it short all the same, and a log that a long
    report let grow is cut back when it starts over."""
    w, ledger = lite.world("100000"), lite.ledger
    assert isinstance(ledger, SqliteLedger)
    assert tuple(ledger._conn.execute("PRAGMA journal_size_limit").fetchone()) == (WAL_LIMIT_BYTES,)
    ledger._conn.execute("PRAGMA wal_autocheckpoint = 20")  # pages: a log short enough to watch
    wal = tmp_path / "ledger.db-wal"

    async def scenario() -> int:
        done, peak = False, 0

        async def reports() -> None:
            while not done:
                await ledger.list_scopes(kind=None, parent_id=None, after="", limit=9)

        line = asyncio.create_task(reports())
        try:
            for n in range(400):
                await ledger.hold(lite.request(w, f"r{n}", "0.001"))
                await ledger.release(f"r{n}", (), T0)
                peak = max(peak, wal.stat().st_size)
        finally:
            done = True
            await line
        return peak

    # 20 pages, some times over; it grew to megabytes. At the default 1,000 pages and with reports
    # that never pause, the log stays near its 64 MiB limit instead.
    assert lite.run(scenario()) <= 1_000_000


@pytest.mark.postgres
def test_t_adm_18_reports_never_have_every_connection_of_the_pool(
    postgres_url: str, tmp_path: Path, new_id: Callable[[], str]
) -> None:
    assert postgres_url
    rig = Rig("postgres", workdir_location("postgres", tmp_path), new_id)
    try:
        w = rig.world("10")
        rig.run(_postgres_scenario(rig, w))
    finally:
        rig.close()


def schema_of(rig: Rig) -> str:
    with psycopg.connect(rig.location) as conn:
        row = conn.execute("SELECT current_schema()").fetchone()
    assert row is not None
    return str(row[0])


async def _postgres_scenario(rig: Rig, w: World) -> None:
    unbounded = f"-c search_path={schema_of(rig)} -c lock_timeout=0 -c statement_timeout=0"
    dsn = make_conninfo(rig.location, options=unbounded)
    ledger = await PostgresLedger.open(dsn, currency="EUR", max_size=4, pool_timeout=30)

    def waits() -> Flow[None]:
        yield q(f"SELECT CAST(pg_advisory_lock_shared({LOCK}) AS TEXT) AS x")
        yield q(f"SELECT pg_advisory_unlock_shared({LOCK})")

    try:
        with (
            psycopg.connect(rig.location, autocommit=True) as holder,
            psycopg.connect(rig.location, autocommit=True) as watch,
        ):
            holder.execute(f"SELECT pg_advisory_lock({LOCK})")
            line = [
                asyncio.create_task(ledger._run(waits, write=False, slow=True)) for _ in range(20)
            ]
            query = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
            query += f"AND objid = {LOCK}"
            async with asyncio.timeout(GUARD_S):
                while watch.execute(query).fetchone() != (2,):  # half of the four
                    await asyncio.sleep(0)
            try:
                async with asyncio.timeout(10):
                    held = await asyncio.gather(
                        *(ledger.hold(rig.request(w, f"c{n}", "1")) for n in range(5))
                    )
                assert all(isinstance(h, Held) for h in held)
                assert watch.execute(query).fetchone() == (2,)
            finally:
                holder.execute(f"SELECT pg_advisory_unlock({LOCK})")
                await asyncio.gather(*line)
    finally:
        await ledger.aclose()
