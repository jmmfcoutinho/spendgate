"""T-ADM-18: what a report does with a small pool, when the reports' way to the ledger is taken, and
when it breaks (ADR-0046). Each costs the report, never more than that, except with a pool of one.
"""

import asyncio
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from spendgate.ledger.port import Held, LedgerUnavailable
from spendgate.ledger.postgres import PostgresLedger
from spendgate.ledger.sql import Flow, q
from spendgate.ledger.sqlite import SqliteLedger
from tests.contract.rig import T0, Rig, World, workdir_location
from tests.contract.test_reports_hold_up_no_call import GUARD_S, STOP_S, Gate, begun, schema_of

# Advisory locks are the server's, not a schema's: each run of these tests has its own.
LOCK = secrets.randbelow(2**31 - 2) + 1
WAITING = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND objid = "
WAITING += str(LOCK)


def blocked() -> Flow[None]:
    """A report that runs until the test lets it go."""
    yield q(f"SELECT CAST(pg_advisory_lock_shared({LOCK}) AS TEXT) AS x")
    yield q(f"SELECT pg_advisory_unlock_shared({LOCK})")


def broken() -> Flow[None]:
    yield q("SELECT no_such_column FROM scopes")


@pytest.fixture
def pg(postgres_url: str, tmp_path: Path, new_id: Callable[[], str]) -> Iterator[Rig]:
    assert postgres_url
    rig = Rig("postgres", workdir_location("postgres", tmp_path), new_id)
    yield rig
    rig.close()


async def pool_of(rig: Rig, size: int) -> PostgresLedger:
    unbounded = f"-c search_path={schema_of(rig)} -c lock_timeout=0 -c statement_timeout=0"
    dsn = make_conninfo(rig.location, options=unbounded)
    return await PostgresLedger.open(dsn, currency="EUR", min_size=0, max_size=size, pool_timeout=1)


async def until_waiting(watch: psycopg.Connection[tuple[int]], n: int) -> None:
    async with asyncio.timeout(GUARD_S):
        while watch.execute(WAITING).fetchone() != (n,):
            await asyncio.sleep(0.01)


async def waiting_pid(watch: psycopg.Connection[tuple[int]], other_than: int | None) -> int:
    """The server process of the report that waits for the lock, once it is not `other_than`."""
    query = WAITING.replace("count(*)", "pid")
    async with asyncio.timeout(GUARD_S):
        while (row := watch.execute(query).fetchone()) is None or row[0] == other_than:
            await asyncio.sleep(0.01)
    return row[0]


def scenario(rig: Rig, size: int, body: Callable[..., object]) -> None:
    w = rig.world("10")

    async def run() -> None:
        ledger = await pool_of(rig, size)
        try:
            with (
                psycopg.connect(rig.location, autocommit=True) as holder,
                psycopg.connect(rig.location, autocommit=True) as watch,
            ):
                holder.execute(f"SELECT pg_advisory_lock({LOCK})")
                try:
                    await body(ledger, w, holder, watch)  # type: ignore[misc]
                finally:
                    holder.execute("SELECT pg_advisory_unlock_all()")
        finally:
            await ledger.aclose()

    rig.run(run())


def test_t_adm_18_with_a_pool_of_one_a_report_holds_up_the_calls(pg: Rig) -> None:
    """The one connection is the reports' too: a call waits for it and, after
    `pool_timeout_seconds`, is refused as when the ledger is away. It goes through once it ends."""

    async def body(
        ledger: PostgresLedger,
        w: World,
        holder: psycopg.Connection[object],
        watch: psycopg.Connection[tuple[int]],
    ) -> None:
        report = asyncio.create_task(ledger._run(blocked, write=False, slow=True))
        await until_waiting(watch, 1)
        with pytest.raises(LedgerUnavailable):
            await ledger.hold(pg.request(w, "early", "1"))
        holder.execute(f"SELECT pg_advisory_unlock({LOCK})")
        await report
        assert isinstance(await ledger.hold(pg.request(w, "late", "1")), Held)

    scenario(pg, 1, body)


def test_t_adm_18_with_a_pool_of_two_a_call_passes_and_a_second_report_is_turned_away(
    pg: Rig,
) -> None:
    """One place for reports: the next one waits as long as for a connection, then is refused."""

    async def body(
        ledger: PostgresLedger,
        w: World,
        holder: psycopg.Connection[object],
        watch: psycopg.Connection[tuple[int]],
    ) -> None:
        report = asyncio.create_task(ledger._run(blocked, write=False, slow=True))
        await until_waiting(watch, 1)
        async with asyncio.timeout(10):
            assert isinstance(await ledger.hold(pg.request(w, "call", "1")), Held)
        with pytest.raises(LedgerUnavailable, match="too many reports"):
            await ledger.list_scopes(kind=None, parent_id=None, after="", limit=1)
        holder.execute(f"SELECT pg_advisory_unlock({LOCK})")
        await report
        assert await ledger.list_scopes(kind=None, parent_id=None, after="", limit=1)

    scenario(pg, 2, body)


def test_t_adm_18_a_report_whose_connection_breaks_gives_its_place_back(pg: Rig) -> None:
    """A failed statement costs that report only, and its place is free at once. A connection that
    the server ends is replaced, and the report run again."""

    async def body(
        ledger: PostgresLedger,
        w: World,
        holder: psycopg.Connection[object],
        watch: psycopg.Connection[tuple[int]],
    ) -> None:
        with pytest.raises(LedgerUnavailable, match="no_such_column"):
            await ledger._run(broken, write=False, slow=True)
        report = asyncio.create_task(ledger._run(blocked, write=False, slow=True))
        first = await waiting_pid(watch, None)
        watch.execute("SELECT pg_terminate_backend(%s)", (first,))
        await waiting_pid(watch, first)
        holder.execute(f"SELECT pg_advisory_unlock({LOCK})")
        async with asyncio.timeout(10):
            await report
            assert await ledger.list_scopes(kind=None, parent_id=None, after="", limit=1)
            assert isinstance(await ledger.hold(pg.request(w, "call", "1")), Held)

    scenario(pg, 2, body)


@pytest.fixture
def lite(tmp_path: Path, new_id: Callable[[], str]) -> Iterator[Rig]:
    rig = Rig("sqlite", workdir_location("sqlite", tmp_path), new_id)
    yield rig
    rig.close()


def test_t_adm_18_a_report_connection_sqlite_cannot_open_costs_that_report_only(
    lite: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    w, ledger = lite.world("10"), lite.ledger
    assert isinstance(ledger, SqliteLedger)

    def refused(*_: object, **__: object) -> sqlite3.Connection:
        raise sqlite3.OperationalError("unable to open database file")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", refused)  # the reports' module opens its own
        with pytest.raises(LedgerUnavailable, match="unable to open"):
            lite.run(ledger.list_scopes(kind=None, parent_id=None, after="", limit=9))
        assert isinstance(lite.hold_ok(w, "call", "1"), Held)
    assert len(lite.run(ledger.list_scopes(kind=None, parent_id=None, after="", limit=9))) == 2


@pytest.mark.serial  # a time limit on each hold
def test_t_adm_18_a_reader_elsewhere_holds_up_neither_a_report_nor_a_call(lite: Rig) -> None:
    """Another connection keeps its snapshot (a `--local` report, a second process, a backup)
    while the log is past its limit. A checkpoint that waited for it held the writer's lock: every
    hold stopped until that reader ended, or for as long as the checkpoint waited."""
    w, ledger = lite.world("1000"), lite.ledger
    assert isinstance(ledger, SqliteLedger)
    vars(ledger.reports)["wal_limit_bytes"] = 1  # past any size a report might checkpoint at
    for n in range(20):
        lite.hold_ok(w, f"r{n}", "0.001")
    reader = sqlite3.connect(lite.location, isolation_level=None)
    try:
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM scopes").fetchone() == (2,)  # its snapshot

        async def scenario() -> None:
            async with asyncio.timeout(STOP_S):
                report = asyncio.create_task(
                    ledger.list_scopes(kind=None, parent_id=None, after="", limit=9)
                )
                slowest, n = 0.0, 0
                while n == 0 or not report.done():  # holds while the report and what follows run
                    began = time.monotonic()
                    await ledger.hold(lite.request(w, f"c{n}", "0.001"))
                    await ledger.release(f"c{n}", (), T0)
                    slowest, n = max(slowest, time.monotonic() - began), n + 1
                assert len(await report) == 2
            assert slowest < 1, slowest  # some milliseconds; behind a checkpoint, its whole wait

        lite.run(scenario())
    finally:
        reader.close()


def test_t_adm_18_a_report_waits_its_turn_as_long_as_for_a_connection(lite: Rig) -> None:
    """Then it is refused; one that has begun is never given up."""
    lite.world("10")
    gate, ledger = Gate(), lite.ledger
    assert isinstance(ledger, SqliteLedger)
    ledger.reports.wait_s = 0.2

    async def scenario() -> None:
        first = asyncio.create_task(ledger._run(gate.flow, write=False, slow=True))
        try:
            await begun(gate)
            with pytest.raises(LedgerUnavailable, match="too many reports"):
                await ledger.list_scopes(kind=None, parent_id=None, after="", limit=1)
            assert not first.done()  # and past its own wait, which began before the other's
        finally:
            gate.go.set()
        assert await first == 2
        assert len(await ledger.list_scopes(kind=None, parent_id=None, after="", limit=9)) == 2

    lite.run(scenario())
