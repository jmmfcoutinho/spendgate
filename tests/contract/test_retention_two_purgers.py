"""T-ADM-21: every gateway runs retention, and two that run it at once do not fail each other.

The reservations to delete were chosen twice, once for their items and once for themselves, and what
another process did in between could change the choice: a foreign key then failed the batch, and
with it everything after it, sessions included.
"""

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path

import psycopg
import pytest

from spendgate.core.sessions import SessionDefaults
from spendgate.ledger import usage_flow
from spendgate.ledger.postgres import PostgresLedger
from spendgate.ledger.sql import Flow, Row
from spendgate.ledger.usage import DAY_MS, RetentionResult
from tests.contract.rig import CURRENCY, T0, Rig, workdir_location

pytestmark = pytest.mark.postgres
NOW = T0 + 200 * DAY_MS
OVER = SessionDefaults(idle_seconds=60)


@pytest.fixture
def pg(postgres_url: str, tmp_path: Path, new_id: Callable[[], str]) -> Iterator[Rig]:
    assert postgres_url
    rig = Rig("postgres", workdir_location("postgres", tmp_path), new_id)
    yield rig
    rig.close()


def left(rig: Rig) -> dict[str, int]:
    tables = ("calls", "reservations", "reservation_items")
    with psycopg.connect(rig.location) as conn:
        rows = [(t, conn.execute(f"SELECT count(*) FROM {t}").fetchone()) for t in tables]  # noqa: S608
        sessions = "SELECT count(*) FROM scopes WHERE kind = 'session'"
        rows.append(("sessions", conn.execute(sessions).fetchone()))
    return {table: int(row[0]) for table, row in rows if row is not None}


def test_t_adm_21_what_is_deleted_is_chosen_once(pg: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """An older reservation ends between the two deletes of a batch."""
    w = pg.world("100")
    for rid in ("first", "late"):
        pg.hold_ok(w, rid, "1")
    pg.settle("first", "1")
    real, done = usage_flow.reservations_batch_flow, list[int]()

    def between(boundary: int, n: int) -> Flow[int]:
        flow = real(boundary, n)
        step = next(flow)
        try:
            while True:
                rows: list[Row] = yield step
                if not done:
                    done.append(1)
                    with psycopg.connect(pg.location) as other:
                        other.execute(
                            "UPDATE reservations SET state = 'released', outcome = 'throttled', "
                            "charged_nano = 0, finished_at = 1 WHERE id = 'late'"
                        )
                step = flow.send(rows)
        except StopIteration as end:
            value: int = end.value
            return value

    monkeypatch.setattr(usage_flow, "reservations_batch_flow", between)
    result = pg.run(pg.ledger.delete_calls_older_than(90, NOW, 1))
    assert result.reservations == 2 and done
    assert left(pg)["reservations"] == left(pg)["reservation_items"] == 0


def test_t_adm_21_two_purgers_share_the_work(pg: Rig) -> None:
    w = pg.world("1000", session_defaults=OVER)
    for n in range(40):
        pg.hold_ok(w, f"r{n}", "1", session=f"s{n}")
        pg.settle(f"r{n}", "1")

    async def both() -> list[RetentionResult]:
        others = [await PostgresLedger.open(pg.location, currency=CURRENCY) for _ in range(4)]
        try:
            return await asyncio.gather(*(o.delete_calls_older_than(90, NOW, 3) for o in others))
        finally:
            for o in others:
                await o.aclose()

    results = pg.run(both())
    pg.run(pg.ledger.delete_calls_older_than(90, NOW, 1_000))  # what one left to another
    assert left(pg) == {"calls": 0, "reservations": 0, "reservation_items": 0, "sessions": 0}
    assert sum(r.sessions for r in results) <= 40


def test_t_adm_21_a_session_another_purger_or_a_call_has_is_passed_by(pg: Rig) -> None:
    w = pg.world("1000", session_defaults=OVER)
    ids = []
    for name in ("a", "b"):
        ids.append(pg.hold_ok(w, name, "1", session=name).session_scope_id)
        pg.settle(name, "1")
    with psycopg.connect(pg.location) as other:
        other.execute("SELECT id FROM scopes WHERE id = %s FOR UPDATE", (ids[0],))
        assert pg.run(pg.ledger.delete_calls_older_than(90, NOW)).sessions == 1
    assert pg.run(pg.ledger.delete_calls_older_than(90, NOW)).sessions == 1


def test_t_adm_21_a_reservation_someone_has_is_passed_by(pg: Rig) -> None:
    """A late settle may have it: the batch neither waits for it nor fails."""
    w = pg.world("1000")
    for rid in ("a", "b"):
        pg.hold_ok(w, rid, "1")
        pg.settle(rid, "1")
    with psycopg.connect(pg.location) as other:
        other.execute("SELECT id FROM reservations WHERE id = 'a' FOR UPDATE")
        assert pg.run(pg.ledger.delete_calls_older_than(90, NOW)).reservations == 1
    assert pg.run(pg.ledger.delete_calls_older_than(90, NOW)).reservations == 1
