"""SQLite ledger: one writer at a time, WAL, `BEGIN IMMEDIATE` for every money transaction.

Threading: one connection guarded by a lock, used from `asyncio.to_thread`. SQLite allows a
single writer anyway, so a lock in front of one connection costs nothing and keeps writers in
this process from fighting over the file lock (busy-wait polling is not fair); other processes
are serialised by `BEGIN IMMEDIATE` plus `busy_timeout`. A per-thread connection pool would
only add connections that wait on each other. Reports have a second, read-only connection and
thread (`sqlite_reports`): they may be long, and a call must not wait for them.
"""

import asyncio
import contextlib
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Literal, Self

from spendgate.ledger import migrations
from spendgate.ledger.admin_flow import currency_flow
from spendgate.ledger.engine import LedgerEngine
from spendgate.ledger.ids import new_id as default_new_id
from spendgate.ledger.port import LedgerError, LedgerUnavailable, NumberTooLarge
from spendgate.ledger.sql import SQLITE, Batch, Flow, Row, Stmt, Tx, end_of, render
from spendgate.ledger.sqlite_reports import Reports

_MODE = 0o600
# The log is cut back to this when it is started over: a long report may have let it grow.
WAL_LIMIT_BYTES = 64 * 1024 * 1024


class LedgerFileModeError(LedgerUnavailable):
    """The ledger file is readable or writable by someone else (T-LED-02): refuse to start."""


def _prepare_file(path: Path) -> None:
    """Create the file 0600 or refuse an existing one that is not 0600 and ours."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, _MODE)
    except FileExistsError:
        info = path.stat()
        if stat.S_IMODE(info.st_mode) != _MODE or info.st_uid != os.geteuid():
            raise LedgerFileModeError(
                f"{path} must be mode 0600 and owned by this user, found "
                f"{stat.S_IMODE(info.st_mode):04o}"
            ) from None
    else:
        os.fchmod(fd, _MODE)  # the umask may have taken bits away
        os.close(fd)


def _enable_wal(conn: sqlite3.Connection, patience_s: float) -> None:
    """Switch to WAL, retrying while another process holds the file.

    Changing the journal mode takes a lock that `busy_timeout` does not wait for, so several
    processes opening one brand-new file at once would otherwise fail here. WAL persists in
    the file, so only first openers ever contend.
    """
    deadline = time.monotonic() + patience_s
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def _statements(script: str) -> list[str]:
    """Split a migration into statements (triggers and quoted `;` stay whole)."""
    found: list[str] = []
    pending = ""
    for piece in script.split(";"):
        pending += piece + ";"
        if sqlite3.complete_statement(pending):
            if pending.strip(" \n;"):
                found.append(pending)
            pending = ""
    if pending.strip(" \n;"):
        raise LedgerUnavailable("a migration ends inside a statement")
    return found


_BOOKKEEPING = (
    "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, "
    "name TEXT NOT NULL, checksum TEXT NOT NULL, applied_at BIGINT NOT NULL, "
    "compatible INTEGER NOT NULL DEFAULT 0 CHECK (compatible IN (0, 1)))"
)


def _applied(conn: sqlite3.Connection) -> dict[int, migrations.Applied]:
    """The recorded migrations; none when the table does not exist yet (a new file)."""
    found = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if found is None:
        return {}
    return migrations.recorded(dict(r) for r in conn.execute("SELECT * FROM schema_migrations"))


def _ensure_bookkeeping(conn: sqlite3.Connection) -> None:
    conn.execute(_BOOKKEEPING)
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(schema_migrations)")}
    if "compatible" not in columns:
        conn.execute(
            "ALTER TABLE schema_migrations ADD COLUMN compatible INTEGER NOT NULL DEFAULT 0 "
            "CHECK (compatible IN (0, 1))"
        )


def _migrate(conn: sqlite3.Connection, clock: Callable[[], int], *, apply: bool) -> None:
    """Apply pending migrations in one write transaction, or (`apply` False) only check.

    The applied-version check happens after `BEGIN IMMEDIATE`, so a second process opening the
    same new file waits for the first, then finds everything applied and does nothing.
    """
    conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
    try:
        applied = _applied(conn)
        packaged = migrations.load("sqlite")
        todo = migrations.pending_migrations(applied, packaged)
        if not apply:
            migrations.require_current(todo, applied)
        else:
            _ensure_bookkeeping(conn)
        for migration in todo:
            for statement in _statements(migration.sql):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, checksum, applied_at, compatible) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    migration.version,
                    migration.name,
                    migration.checksum,
                    clock(),
                    int(migration.compatible),
                ),
            )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


class SqliteLedger(LedgerEngine):
    def __init__(
        self,
        conn: sqlite3.Connection,
        file: Path,
        currency: str,
        new_id: Callable[[], str],
        report_wait_s: float = 10.0,
    ) -> None:
        super().__init__(currency, new_id)
        self._conn = conn
        self._lock = threading.Lock()
        self._closing = False  # set first by `close`: a try still waiting for the lock gives up
        self.reports = Reports(str(file), wait_s=report_wait_s)

    @classmethod
    def open(  # noqa: PLR0913 - connection tuning knobs
        cls,
        path: str | Path,
        *,
        currency: str = "USD",
        new_id: Callable[[], str] = default_new_id,
        synchronous: Literal["FULL", "NORMAL", "OFF"] = "FULL",
        busy_timeout_ms: int = 30_000,
        clock: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        migrate: bool = True,
        report_wait_s: float = 10.0,
    ) -> Self:
        """Open (creating it 0600) and migrate, or with `migrate` False refuse a schema that is
        behind (`SchemaBehind`). Never touches a reservation. A report waits `report_wait_s` at
        most for the ones before it."""
        file = Path(path)
        if not migrate and not file.exists():  # refuse before creating an empty file
            migrations.require_current(migrations.load("sqlite"), {})
        _prepare_file(file)
        try:
            conn = sqlite3.connect(
                file, isolation_level=None, check_same_thread=False, timeout=busy_timeout_ms / 1000
            )
        except sqlite3.Error as exc:
            raise LedgerUnavailable(f"cannot open ledger {file}: {exc}") from exc
        try:
            conn.row_factory = sqlite3.Row
            _enable_wal(conn, busy_timeout_ms / 1000)
            conn.execute(f"PRAGMA synchronous = {synchronous}")
            conn.execute(f"PRAGMA journal_size_limit = {WAL_LIMIT_BYTES}")
            conn.execute("PRAGMA foreign_keys = ON")
            _migrate(conn, clock, apply=migrate)
        except (sqlite3.Error, LedgerUnavailable) as exc:
            conn.close()
            if isinstance(exc, LedgerUnavailable):
                raise
            raise LedgerUnavailable(f"cannot open ledger {file}: {exc}") from exc
        ledger = cls(conn, file, currency, new_id, report_wait_s)
        try:
            ledger._drive(partial(currency_flow, currency), True)
        except LedgerError:
            conn.close()
            raise
        return ledger

    async def db_now_ms(self) -> int:
        """SQLite has no clock of its own: the file lives on this host, so local time is the
        database time and the skew warning cannot fire (T-CLK-03 matters for Postgres)."""
        return time.time_ns() // 1_000_000

    def close(self) -> None:
        """Waits for the try that holds the connection (up to the busy timeout), not for the ones
        queued behind it: they give up without starting."""
        self._closing = True
        self.reports.close()
        with self._lock:
            self._conn.close()

    async def _run[T](
        self, make_flow: Callable[[], Flow[T]], *, write: bool = True, slow: bool = False
    ) -> T:
        if slow and not write:  # a report: not on the connection and the threads of the calls
            return await self.reports.run(lambda conn: _drive(conn, make_flow, write=False))
        return await asyncio.to_thread(self._drive, make_flow, write)

    def _drive[T](self, make_flow: Callable[[], Flow[T]], write: bool) -> T:
        with self._lock:
            if self._closing:
                raise LedgerUnavailable("the ledger is closing")
            return _drive(self._conn, make_flow, write=write)


def _drive[T](conn: sqlite3.Connection, make_flow: Callable[[], Flow[T]], *, write: bool) -> T:
    flow = make_flow()
    try:
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        result = _step_through(conn, flow)
        if conn.in_transaction:
            conn.execute("COMMIT")
        return result
    except (sqlite3.Error, OverflowError) as exc:
        _rollback(conn)
        # OverflowError: the driver cannot bind it. SUM has a message, but no error code.
        if isinstance(exc, OverflowError) or str(exc) == "integer overflow":
            raise NumberTooLarge(f"ledger error: {exc}") from exc
        raise LedgerUnavailable(f"ledger error: {exc}") from exc
    except BaseException:
        _rollback(conn)
        raise
    finally:
        flow.close()


def _rollback(conn: sqlite3.Connection) -> None:
    with contextlib.suppress(sqlite3.Error):  # connection gone: the original error is reported
        if conn.in_transaction:
            conn.execute("ROLLBACK")


def _step_through[T](conn: sqlite3.Connection, flow: Flow[T]) -> T:
    try:
        step = next(flow)
        while not (isinstance(step, Batch) and step.last):
            step = flow.send(_apply(conn, step))
    except StopIteration as done:
        result: T = done.value
        return result
    result = end_of(flow)  # as on Postgres: the last writes go out once the flow has finished
    _apply(conn, step)
    return result


def _apply(conn: sqlite3.Connection, step: Stmt | Batch | Tx) -> list[Row]:
    if isinstance(step, Tx):
        conn.execute("BEGIN IMMEDIATE" if step is Tx.BEGIN else step.value.upper())
        return []
    if isinstance(step, Batch):  # no round trips to save in process: one after the other
        step.results.extend(_apply(conn, stmt) for stmt in step.stmts)
        return []
    cursor = conn.execute(render(step.sql, SQLITE), step.params)
    return [dict(row) for row in cursor.fetchall()]
