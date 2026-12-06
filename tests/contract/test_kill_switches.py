"""A stop that is accepted is applied, or it is refused (M-29, M-30, TH-25, ADR-0045).

On every ledger: a kill switch or `disable_scope` on a session stops that session, also across an
idle restart and retention; one that could stop nothing is refused; and one that committed while a
hold waited for a lock stops that hold.
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from spendgate.core.errors import ErrorCode
from spendgate.core.outcomes import Outcome
from spendgate.core.policy import KillSwitch, KillTarget
from spendgate.core.sessions import SessionDefaults
from spendgate.ledger import hold_flow, sql, sql_retention, sql_stops
from spendgate.ledger.admin_flow import (
    disable_scope_flow,
    engage_kill_switch_flow,
    lift_kill_switch_flow,
)
from spendgate.ledger.common import Ctx
from spendgate.ledger.port import Held, LedgerUnavailable, NotFoundError, Refused
from spendgate.ledger.postgres import PostgresLedger
from spendgate.ledger.sql import Batch, Flow, Row, Stmt, Tx, q
from spendgate.ledger.sqlite import SqliteLedger
from tests.contract.rig import CURRENCY, SECOND, T0, Rig, World, attempt, workdir_location

IDLE = SessionDefaults(idle_seconds=60, max_steps=5)
DAY = 86_400 * SECOND
type Stop = Callable[[Rig, str], object]


def engage(rig: Rig, kind: KillTarget, ref: str = "") -> str:
    switch = KillSwitch(kind, ref)
    return rig.run(rig.ledger.engage_kill_switch(switch, actor="ops", reason="r", now=T0))


def kill_scope(rig: Rig, scope_id: str) -> object:
    return engage(rig, KillTarget.SCOPE, scope_id)


def disable(rig: Rig, scope_id: str) -> object:
    return rig.run(rig.ledger.disable_scope(scope_id, actor="ops", now=T0))


STOPS = [pytest.param(kill_scope, id="switch"), pytest.param(disable, id="disable")]


def refused_as(result: Held | Refused) -> str:
    assert isinstance(result, Refused), result
    assert result.refusal.code in {ErrorCode.KILL_SWITCH, ErrorCode.FORBIDDEN}
    return str(result.refusal.details.get("reason", result.refusal.code.value))


def in_session(rig: Rig) -> tuple[World, str]:
    """A world with one settled call in session `s`, and that session's scope id."""
    w = rig.world("10", session_defaults=IDLE)
    held = rig.hold_ok(w, "A", "1", session="s")
    rig.settle("A", "1")
    assert held.session_scope_id is not None
    return w, held.session_scope_id


# --- T-KIL-01, T-KIL-02: a stop on a session --------------------------------------------------


@pytest.mark.parametrize(
    ("stop", "why"), [(kill_scope, "kill_switch"), (disable, "scope_disabled")]
)
def test_t_kil_01_m29_a_stop_on_a_session_refuses_its_next_call(
    rig: Rig, stop: Stop, why: str
) -> None:
    w, session_id = in_session(rig)
    before = rig.totals(w)
    stop(rig, session_id)
    assert refused_as(rig.hold(w, "B", "1", T0 + 1, session="s")) == why
    assert rig.totals(w) == before  # nothing held, and no step taken
    scope = rig.run(rig.ledger.get_scope(session_id))
    assert scope is not None and scope.step_count == 1
    assert isinstance(rig.hold(w, "C", "1", T0 + 1, session="other"), Held)
    assert isinstance(rig.hold(w, "D", "1", T0 + 1), Held)


def test_t_kil_01_lifting_the_switch_lets_the_session_go_on(rig: Rig) -> None:
    w, session_id = in_session(rig)
    switch = engage(rig, KillTarget.SCOPE, session_id)
    assert refused_as(rig.hold(w, "B", "1", T0 + 1, session="s")) == "kill_switch"
    rig.run(rig.ledger.lift_kill_switch(switch, actor="ops", now=T0 + 2))
    again = rig.hold_ok(w, "C", "1", T0 + 3, session="s")
    assert again.session_scope_id == session_id


@pytest.mark.parametrize("stop", STOPS)
def test_t_kil_02_m29_a_stopped_session_never_restarts_out_of_its_stop(
    rig: Rig, stop: Stop
) -> None:
    w, session_id = in_session(rig)
    stop(rig, session_id)
    refused_as(rig.hold(w, "B", "1", T0 + 61 * SECOND, session="s"))  # idle: it would restart
    refused_as(rig.hold(w, "C", "1", T0 + DAY, session="s"))
    scope = rig.run(rig.ledger.get_scope(session_id))
    assert scope is not None and "#" not in scope.path and scope.closed_at is None


def test_t_kil_02_a_stopped_session_says_so_even_when_a_limit_has_closed_it(rig: Rig) -> None:
    w, session_id = in_session(rig)
    for n in range(4):
        rig.hold_ok(w, f"B{n}", "1", session="s")
        rig.settle(f"B{n}", "1")
    late = rig.hold(w, "C", "1", session="s")
    assert isinstance(late, Refused) and late.refusal.code is ErrorCode.SESSION_LIMIT_REACHED
    kill_scope(rig, session_id)
    assert refused_as(rig.hold(w, "D", "1", session="s")) == "kill_switch"


def _closed_long_ago(rig: Rig) -> tuple[World, str]:
    w, session_id = in_session(rig)
    for n in range(4):
        rig.hold_ok(w, f"B{n}", "1", session="s")
        rig.settle(f"B{n}", "1")
    rig.hold(w, "C", "1", session="s")  # closes it: no step is left
    return w, session_id


@pytest.mark.parametrize("stop", STOPS)
def test_t_kil_03_m29_retention_keeps_a_stopped_session_so_its_name_stays_stopped(
    rig: Rig, stop: Stop
) -> None:
    w, session_id = _closed_long_ago(rig)
    stop(rig, session_id)
    rig.run(rig.ledger.delete_calls_older_than(30, T0 + 400 * DAY))
    assert rig.run(rig.ledger.get_scope(session_id)) is not None
    refused_as(rig.hold(w, "D", "1", T0 + 400 * DAY, session="s"))


def test_t_kil_03_a_session_whose_switch_was_lifted_is_deleted_as_before(rig: Rig) -> None:
    _, session_id = _closed_long_ago(rig)
    switch = engage(rig, KillTarget.SCOPE, session_id)
    rig.run(rig.ledger.lift_kill_switch(switch, actor="ops", now=T0))
    rig.run(rig.ledger.delete_calls_older_than(30, T0 + 400 * DAY))
    assert rig.run(rig.ledger.get_scope(session_id)) is None


# --- T-KIL-04: what could stop nothing is refused ---------------------------------------------


@pytest.mark.parametrize("stop", STOPS)
def test_t_kil_04_m30_a_stop_on_a_session_that_was_restarted_is_refused(
    rig: Rig, stop: Stop
) -> None:
    w, old = in_session(rig)
    new = rig.hold_ok(w, "B", "1", T0 + 61 * SECOND, session="s").session_scope_id
    assert new is not None and new != old
    with pytest.raises(ValueError, match="restarted"):
        stop(rig, old)
    assert rig.run(rig.ledger.active_kill_switches((old,))) == ()
    stop(rig, new)
    refused_as(rig.hold(w, "C", "1", T0 + 62 * SECOND, session="s"))


def test_t_kil_04_m30_a_stop_on_something_unknown_is_refused(rig: Rig) -> None:
    rig.world("10")
    for kind in (KillTarget.SCOPE, KillTarget.KEY):
        with pytest.raises(NotFoundError):
            engage(rig, kind, "no-such-id")
    with pytest.raises(NotFoundError):
        disable(rig, "no-such-id")
    assert rig.run(rig.ledger.list_kill_switches()) == ()
    rows = rig.run(rig.ledger.list_audit(since=0, until=None, actor=None, before=None, limit=50))
    assert not [r for r in rows if r.action in {"kill.set", "scope.disable"}]


def test_t_kil_05_m29_a_disabled_scope_stops_a_hold_dated_before_it(rig: Rig) -> None:
    """The caller's clock may be behind, and a hold is dated when it starts to wait."""
    w = rig.world("10")
    rig.run(rig.ledger.disable_scope(w.parent.id, actor="ops", now=T0 + 10))
    assert refused_as(rig.hold(w, "A", "1", T0 + 9)) == "scope_disabled"


def test_t_kil_06_m31_a_hold_reports_the_chain_it_was_admitted_on(rig: Rig) -> None:
    w, session_id = in_session(rig)
    held = rig.hold_ok(w, "B", "1", session="s")
    assert held.scope_ids == (session_id, w.scope.id, w.parent.id)
    assert rig.hold_ok(w, "C", "1").scope_ids == (w.scope.id, w.parent.id)


def test_t_kil_06_m31_a_disabled_scope_is_read_as_a_switch_on_it(rig: Rig) -> None:
    w = rig.world("10")
    rig.run(rig.ledger.disable_scope(w.parent.id, actor="ops", now=T0))
    stop = KillSwitch(KillTarget.SCOPE, w.parent.id)
    assert rig.run(rig.ledger.active_kill_switches((w.scope.id, w.parent.id))) == (stop,)
    assert rig.run(rig.ledger.active_kill_switches((w.scope.id,))) == ()
    assert rig.run(rig.ledger.active_kill_switches()) == ()


# --- T-KIL-07, T-KIL-08: a stop that commits while a hold waits -------------------------------


def second(rig: Rig) -> SqliteLedger | PostgresLedger:
    """Another process's ledger on the same store (on Postgres, in the rig's loop)."""
    if rig.kind == "sqlite":
        return SqliteLedger.open(rig.location, currency=CURRENCY)
    return PostgresLedger(rig.location, CURRENCY, lambda: "other-id", max_size=2)


@contextmanager
def other_process(rig: Rig) -> Iterator[SqliteLedger | PostgresLedger]:
    other = second(rig)
    try:
        yield other
    finally:
        if isinstance(other, PostgresLedger):
            rig.run(other.aclose())
        else:
            other.close()


def _stop_by(ledger: SqliteLedger | PostgresLedger, w: World, kind: str) -> Awaitable[object]:
    if kind == "disable":
        return ledger.disable_scope(w.parent.id, actor="ops", now=T0 + 1)
    switch = {
        "global": KillSwitch(KillTarget.GLOBAL),
        "scope": KillSwitch(KillTarget.SCOPE, w.parent.id),
        "key": KillSwitch(KillTarget.KEY, w.key.id),
        "model": KillSwitch(KillTarget.MODEL, "gpt"),
        "provider": KillSwitch(KillTarget.PROVIDER, "p1"),
    }[kind]
    return ledger.engage_kill_switch(switch, actor="ops", reason="r", now=T0 + 1)


async def _stopping(ledger: PostgresLedger, w: World, kind: str) -> None:
    await _stop_by(ledger, w, kind)


def _options(dsn: str) -> str:
    return str(conninfo_to_dict(dsn)["options"])


KINDS = ["global", "scope", "key", "model", "provider", "disable"]


_WAITING = """WITH RECURSIVE w(pid) AS (SELECT %(pid)s::int UNION
  SELECT a.pid FROM pg_stat_activity a JOIN w ON w.pid = ANY(pg_blocking_pids(a.pid)))
  SELECT count(*) - 1 FROM w"""


class Blocked:
    """A Postgres session that holds a lock, and sees who waits."""

    def __init__(self, rig: Rig) -> None:
        self._conn = psycopg.connect(rig.location, autocommit=True)
        self._watch = psycopg.connect(rig.location, autocommit=True)
        self._pid = self._conn.info.backend_pid
        self._conn.execute("BEGIN")

    def run(self, statement: str, *args: object) -> None:
        self._conn.execute(statement.encode(), args)

    async def waiting(
        self, sessions: int = 1, unless: asyncio.Future[object] | None = None
    ) -> None:
        """Until `sessions` others wait: on this one's lock, or behind one that does; or until
        `unless` is done, which then waited for nothing."""
        for _ in range(4000):
            if unless is not None and unless.done():
                return
            row = self._watch.execute(_WAITING, {"pid": self._pid}).fetchone()
            if row is not None and row[0] >= sessions:
                return
            await asyncio.sleep(0.001)  # polls a state, bounded: no pause of some length
        raise AssertionError("nobody waits")

    def close(self) -> None:
        self._conn.close()
        self._watch.close()


@pytest.fixture
def pg(postgres_url: str, tmp_path: Path, new_id: Callable[[], str]) -> Iterator[Rig]:
    made = Rig("postgres", workdir_location("postgres", tmp_path), new_id)
    yield made
    made.close()


@pytest.fixture
def blocked(pg: Rig) -> Iterator[Blocked]:
    made = Blocked(pg)
    yield made
    made.close()


@pytest.mark.postgres
@pytest.mark.parametrize("kind", KINDS)
def test_t_kil_07_m29_a_stop_that_commits_while_a_hold_waits_for_a_budget_stops_it(
    pg: Rig, blocked: Blocked, kind: str
) -> None:
    w = pg.world("10")
    blocked.run("SELECT id FROM budgets WHERE id = %s FOR UPDATE", w.budget.id)

    async def race() -> Held | Refused:
        hold = asyncio.ensure_future(pg.ledger.hold(pg.request(w, "A", "1")))
        await blocked.waiting()
        await _stop_by(other, w, kind)  # committed: the operator reads "engaged"
        blocked.run("COMMIT")
        return await hold

    with other_process(pg) as other:
        refused_as(pg.run(race()))
    assert pg.totals(w).held_nano == 0 and pg.run(pg.ledger.get_reservation("A")) is None


@pytest.mark.postgres
@pytest.mark.parametrize("existing", [True, False], ids=["existing", "new"])
def test_t_kil_07_m29_a_stop_that_commits_while_a_session_hold_waits_stops_it(
    pg: Rig, blocked: Blocked, existing: bool
) -> None:
    w = pg.world("10", session_defaults=IDLE)
    if existing:
        pg.hold_ok(w, "warm", "1", session="s")
    blocked.run("SELECT id FROM keys WHERE id = %s FOR UPDATE", w.key.id)

    async def race() -> Held | Refused:
        hold = asyncio.ensure_future(pg.ledger.hold(pg.request(w, "A", "1", session="s")))
        await blocked.waiting()
        await _stop_by(other, w, "global")
        blocked.run("COMMIT")
        return await hold

    with other_process(pg) as other:
        assert refused_as(pg.run(race())) == "kill_switch"
    rows = pg.run(pg.ledger.list_scopes(kind=None, parent_id=w.scope.id, after="", limit=50))
    assert len(rows) == int(existing)  # a refused hold leaves no session row behind


@pytest.mark.postgres
@pytest.mark.parametrize("restarts", [True, False], ids=["restart", "continue"])
def test_t_kil_07_m29_a_switch_on_a_session_beats_the_call_waiting_for_its_row(
    pg: Rig, blocked: Blocked, restarts: bool
) -> None:
    w, session_id = in_session(pg)
    blocked.run("SELECT id FROM keys WHERE id = %s FOR UPDATE", w.key.id)
    at = T0 + (61 if restarts else 1) * SECOND

    async def race() -> Held | Refused:
        hold = asyncio.ensure_future(pg.ledger.hold(pg.request(w, "B", "1", at, session="s")))
        await blocked.waiting()
        switch = KillSwitch(KillTarget.SCOPE, session_id)
        await other.engage_kill_switch(switch, actor="ops", reason="r", now=T0)
        blocked.run("COMMIT")
        return await hold

    with other_process(pg) as other:
        assert refused_as(pg.run(race())) == "kill_switch"


@pytest.mark.postgres
@pytest.mark.serial  # advisory lock ids every test on the server shares
def test_t_kil_07_m30_a_switch_on_a_session_waits_for_the_call_that_restarts_it(
    pg: Rig, monkeypatch: pytest.MonkeyPatch, blocked: Blocked
) -> None:
    """The call has the session's row: the switch must see the restart and refuse, not be recorded
    on a row no call will ever use again."""
    w, session_id = in_session(pg)
    real = hold_flow._admit

    def paused(*args: object) -> Flow[Held]:
        yield q("SELECT pg_advisory_xact_lock(7140)")
        return (yield from real(*args))  # type: ignore[arg-type]

    monkeypatch.setattr(hold_flow, "_admit", paused)
    blocked.run("SELECT pg_advisory_xact_lock(7140)")

    async def race() -> tuple[object, object]:
        request = pg.request(w, "B", "1", T0 + 61 * SECOND, session="s")
        hold = asyncio.ensure_future(pg.ledger.hold(request))
        await blocked.waiting()
        switch = KillSwitch(KillTarget.SCOPE, session_id)
        made = other.engage_kill_switch(switch, actor="ops", reason="r", now=T0)
        engaging = asyncio.ensure_future(made)
        await blocked.waiting(2)
        assert not engaging.done()
        blocked.run("COMMIT")
        return tuple(await asyncio.gather(hold, engaging, return_exceptions=True))  # type: ignore[return-value]

    with other_process(pg) as other:
        held, engaged = pg.run(race())
    assert isinstance(held, Held) and held.session_scope_id != session_id
    assert isinstance(engaged, ValueError) and "restarted" in str(engaged)


@pytest.mark.postgres
@pytest.mark.parametrize("kind", ["switch", "disable"])
@pytest.mark.serial  # advisory lock ids every test on the server shares
def test_t_kil_07_m30_a_stop_between_the_switch_read_and_the_restart_waits_for_the_call(
    pg: Rig, monkeypatch: pytest.MonkeyPatch, blocked: Blocked, kind: str
) -> None:
    """The call has read the switches and the session's row, and has not renamed that row yet. A
    stop on the row in that window waits for the call's row lock and is then refused: it is never
    recorded on the row the restart leaves behind while the call runs on a new one."""
    w, session_id = in_session(pg)
    real = hold_flow._active

    def paused(*args: object) -> Flow[bool]:
        yield q("SELECT pg_advisory_xact_lock(7141)")
        return (yield from real(*args))  # type: ignore[arg-type]

    monkeypatch.setattr(hold_flow, "_active", paused)
    blocked.run("SELECT pg_advisory_xact_lock(7141)")

    async def stop() -> object:
        if kind == "disable":
            await other.disable_scope(session_id, actor="ops", now=T0)
            return None
        switch = KillSwitch(KillTarget.SCOPE, session_id)
        return await other.engage_kill_switch(switch, actor="ops", reason="r", now=T0)

    async def race() -> tuple[object, object]:
        request = pg.request(w, "B", "1", T0 + 61 * SECOND, session="s")
        hold = asyncio.ensure_future(pg.ledger.hold(request))
        await blocked.waiting()
        stopping = asyncio.ensure_future(stop())
        await blocked.waiting(2, unless=stopping)
        blocked.run("COMMIT")
        return tuple(await asyncio.gather(hold, stopping, return_exceptions=True))  # type: ignore[return-value]

    with other_process(pg) as other:
        held, answer = pg.run(race())
    if not isinstance(answer, BaseException):  # accepted: then it must stop this call and the next
        refused_as(held)  # type: ignore[arg-type]
        refused_as(pg.hold(w, "C", "1", T0 + 62 * SECOND, session="s"))
    assert isinstance(answer, ValueError) and "restarted" in str(answer)
    assert isinstance(held, Held) and held.session_scope_id != session_id


@pytest.mark.postgres
@pytest.mark.serial  # advisory lock ids every test on the server shares
def test_t_kil_07_m29_a_switch_that_takes_no_row_lock_stops_the_restart_it_races(
    pg: Rig, monkeypatch: pytest.MonkeyPatch, blocked: Blocked
) -> None:
    """A switch inserted in one statement (by hand, or by an instance of 0.6.1 or older) waits for
    no row lock, only for the fence. Committed on the session's row between the call's switch read
    and its restart, it stops that call behind the fence and every later one of the session."""
    w, session_id = in_session(pg)
    real = hold_flow._active

    def paused(*args: object) -> Flow[bool]:
        yield q("SELECT pg_advisory_xact_lock(7142)")
        return (yield from real(*args))  # type: ignore[arg-type]

    monkeypatch.setattr(hold_flow, "_active", paused)
    blocked.run("SELECT pg_advisory_xact_lock(7142)")

    async def race() -> Held | Refused:
        hold = asyncio.ensure_future(
            pg.ledger.hold(pg.request(w, "B", "1", T0 + 61 * SECOND, session="s"))
        )
        await blocked.waiting()
        with psycopg.connect(pg.location, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO kill_switches (id, target_kind, target_ref, reason, created_by, "
                "created_at) VALUES ('k', 'scope', %s, 'r', 'ops', 1)",
                (session_id,),
            )
        blocked.run("COMMIT")
        return await hold

    assert refused_as(pg.run(race())) == "kill_switch"
    assert refused_as(pg.hold(w, "C", "1", T0 + 62 * SECOND, session="s")) == "kill_switch"
    scope = pg.run(pg.ledger.get_scope(session_id))
    assert scope is not None and "#" not in scope.path  # the restart was rolled back


@pytest.mark.postgres
def test_t_kil_08_m29_no_hold_commits_past_a_switch_that_is_about_to(
    pg: Rig, blocked: Blocked
) -> None:
    """The switch is written and not committed: the hold must not slip in between."""
    w = pg.world("10")
    blocked.run(
        "INSERT INTO kill_switches (id, target_kind, target_ref, reason, created_by, created_at) "
        "VALUES ('k', 'global', '', 'r', 'ops', 1)"
    )

    async def race() -> Held | Refused:
        hold = asyncio.ensure_future(pg.ledger.hold(pg.request(w, "A", "1")))
        await blocked.waiting()
        assert not hold.done()
        blocked.run("COMMIT")
        return await hold

    assert refused_as(pg.run(race())) == "kill_switch"


@pytest.mark.postgres
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.serial  # advisory lock ids every test on the server shares
def test_t_kil_08_m29_a_stop_answers_only_after_the_holds_that_have_not_seen_it(
    pg: Rig, blocked: Blocked, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    w = pg.world("10")
    real = hold_flow._admit

    def paused(*args: object) -> Flow[Held]:  # behind the fence, before its writes
        yield q("SELECT pg_advisory_xact_lock(7141)")
        return (yield from real(*args))  # type: ignore[arg-type]

    monkeypatch.setattr(hold_flow, "_admit", paused)
    blocked.run("SELECT pg_advisory_xact_lock(7141)")
    order: list[str] = []

    async def race() -> None:
        async def hold() -> None:
            assert isinstance(await pg.ledger.hold(pg.request(w, "A", "1")), Held)
            order.append("held")

        async def stop() -> None:
            await _stop_by(other, w, kind)
            order.append("stopped")

        holding = asyncio.ensure_future(hold())
        await blocked.waiting()
        stopping = asyncio.ensure_future(stop())
        await blocked.waiting(2)
        assert order == []
        blocked.run("COMMIT")
        await asyncio.gather(holding, stopping)

    with other_process(pg) as other:
        pg.run(race())
        monkeypatch.undo()
        refused_as(pg.hold(w, "B", "1"))
    assert order == ["held", "stopped"]


@pytest.mark.postgres
def test_t_kil_08_m29_a_stop_that_cannot_pass_the_fence_fails_and_is_not_recorded(
    pg: Rig, blocked: Blocked
) -> None:
    """Refused with an error, after the ledger's own bound: never reported as engaged."""
    w = pg.world("10")
    blocked.run("LOCK TABLE kill_switches IN SHARE MODE")  # a hold that never ends
    # A short lock timeout, as the operator's DSN may set one: the default is 2 s.
    dsn = make_conninfo(pg.location, options=f"{_options(pg.location)} -c lock_timeout=50")
    for kind in ("global", "disable"):
        hasty = PostgresLedger(dsn, CURRENCY, lambda: "other-id", max_size=1)
        with pytest.raises(LedgerUnavailable):
            pg.run(_stopping(hasty, w, kind))
        pg.run(hasty.aclose())
    blocked.run("COMMIT")
    assert pg.run(pg.ledger.list_kill_switches()) == ()
    assert isinstance(pg.hold(w, "A", "1"), Held)


def test_t_kil_08_m29_on_sqlite_a_hold_waits_for_the_writer_that_engages(
    sqlite_path: Path, new_id: Callable[[], str]
) -> None:
    """One writer: the hold's transaction cannot start before the switch is in."""
    rig = Rig("sqlite", str(sqlite_path), new_id)
    try:
        w = rig.world("10")
        with other_process(rig) as other:
            assert isinstance(other, SqliteLedger)
            other._conn.execute("BEGIN IMMEDIATE")
            other._conn.execute(
                sql_stops.KILL_INSERT,
                {"id": "k", "kind": "global", "ref": "", "reason": "r", "actor": "o", "now": T0},
            )

            async def race() -> Held | Refused:
                hold = asyncio.ensure_future(rig.ledger.hold(rig.request(w, "A", "1")))
                await asyncio.wait({hold}, timeout=0.05)
                assert not hold.done()
                other._conn.execute("COMMIT")
                return await hold

            assert refused_as(rig.run(race())) == "kill_switch"
    finally:
        rig.close()


@pytest.mark.postgres
def test_t_kil_08_m29_stops_among_holds_never_deadlock_and_none_slips_past(pg: Rig) -> None:
    """Session and plain holds, settles and releases beside switches on every kind of target. The
    fence is last in the lock order on both sides, so nothing is ever retried for a deadlock; and
    whenever a stop has answered, no hold that starts then is admitted until it is lifted."""
    w = pg.world("1000", session_defaults=SessionDefaults(), org_cap="1000")
    held = pg.hold_ok(w, "warm", "0.001", session="s0").session_scope_id
    assert held is not None
    targets = [
        KillSwitch(KillTarget.GLOBAL),
        KillSwitch(KillTarget.SCOPE, w.parent.id),
        KillSwitch(KillTarget.SCOPE, w.scope.id),  # every hold checks a foreign key on this row
        KillSwitch(KillTarget.SCOPE, held),
        KillSwitch(KillTarget.KEY, w.key.id),
    ]
    admitted = refused = 0
    done = False

    async def spend(n: int) -> None:
        nonlocal admitted, refused
        turn = 0
        while not done:
            rid, session = f"r{n}-{turn}", f"s{n % 2}" if n % 3 else None
            turn += 1
            result = await pg.ledger.hold(pg.request(w, rid, "0.001", session=session))
            if isinstance(result, Refused):
                assert refused_as(result) == "kill_switch"
                refused += 1
            elif turn % 2:
                admitted += 1
                await pg.ledger.settle(rid, 1, (attempt(1, Outcome.OK, 1),), T0)
            else:
                admitted += 1
                await pg.ledger.release(rid, (), T0)

    async def operate() -> None:
        nonlocal done
        try:
            for n in range(40):
                switch = targets[n % len(targets)]
                made = await other.engage_kill_switch(switch, actor="ops", reason="r", now=T0)
                probe = pg.request(w, f"probe-{n}", "0.001", session="s0")
                assert refused_as(await pg.ledger.hold(probe)) == "kill_switch"
                await other.lift_kill_switch(made, actor="ops", now=T0)
        finally:
            done = True

    async def all_of_it() -> None:
        await asyncio.gather(operate(), *(spend(n) for n in range(6)))

    with other_process(pg) as other:
        assert isinstance(other, PostgresLedger) and isinstance(pg.ledger, PostgresLedger)
        ids = iter(range(10**6))
        other._ctx = replace(other._ctx, new_id=lambda: f"stop-{next(ids)}")
        pg.run(all_of_it())
        deadlocks = other.stats.by_sqlstate["40P01"] + pg.ledger.stats.by_sqlstate["40P01"]
    assert admitted > 0 and refused > 0 and deadlocks == 0


# --- what the fence costs the others ----------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("session", [None, "s"], ids=["plain", "session"])
def test_t_kil_08_m29_a_hold_that_waits_for_its_key_does_not_hold_the_fence(
    pg: Rig, blocked: Blocked, session: str | None
) -> None:
    """An admin change has the key row. Neither a stop nor another key's holds wait for it."""
    w = pg.world("10", session_defaults=IDLE)
    other_key = pg.add_key(w, "key-2")
    blocked.run("SELECT id FROM keys WHERE id = %s FOR UPDATE", w.key.id)

    async def race() -> Held | Refused:
        request = pg.request(w, "A", "1", session=session)
        hold = asyncio.ensure_future(pg.ledger.hold(request))
        await blocked.waiting()
        unrelated = await pg.ledger.hold(pg.request(w, "B", "1", key=other_key))
        assert isinstance(unrelated, Held) and not hold.done()
        await _stop_by(other, w, "global")
        assert not hold.done()  # it is still where it was: the stop did not wait for it
        blocked.run("COMMIT")
        return await hold

    with other_process(pg) as other:
        assert refused_as(pg.run(race())) == "kill_switch"


@pytest.mark.postgres
@pytest.mark.parametrize("change", ["revoke", "expiry", "rotate"])
def test_t_kil_08_an_admin_change_of_a_key_does_not_wait_for_the_holds_on_it(
    pg: Rig, blocked: Blocked, change: str
) -> None:
    """There is always one on a busy key: a lock they exclude would never be granted."""
    w = pg.world("10")
    blocked.run("SELECT id FROM keys WHERE id = %s FOR KEY SHARE", w.key.id)  # as a hold has it
    if change == "revoke":
        pg.run(pg.ledger.revoke_key(w.key.id, actor="op", now=T0))
    elif change == "expiry":
        pg.run(pg.ledger.set_key_expiry(w.key.id, T0 + DAY, actor="op", now=T0))
    else:
        pepper = b"fake-pepper-for-tests-only-000000"
        made = pg.ledger.rotate_key(w.key.id, grace_ms=0, pepper=pepper, actor="op", now=T0)
        assert pg.run(made).record.id == w.key.id  # in place (ADR-0056)
    blocked.run("COMMIT")


def _steps(flow: Flow[object], answers: list[list[Row]]) -> list[Stmt | Batch | Tx]:
    """What a flow sends, answering its reads in order."""
    sent: list[Stmt | Batch | Tx] = []
    step = next(flow)
    try:
        while True:
            sent.append(step)
            step = flow.send(answers.pop(0) if answers else [])
    except StopIteration:
        return sent


@pytest.mark.parametrize("kind", ["engage", "lift", "disable"])
def test_t_kil_08_m29_the_fence_is_taken_in_the_batch_that_commits(kind: str) -> None:
    """Every hold waits for whoever has it, so it is never held over a round trip to us."""
    ctx = Ctx(CURRENCY, lambda: "id")
    scope: list[Row] = [{"kind": "user", "name": "u"}]
    flow: Flow[object]
    if kind == "engage":
        flow = engage_kill_switch_flow(ctx, KillSwitch(KillTarget.SCOPE, "s"), "a", "r", T0)
    elif kind == "lift":
        flow, scope = lift_kill_switch_flow(ctx, "k", "a", T0), [{"id": "k"}]
    else:
        flow = disable_scope_flow(ctx, "s", "a", T0)
    *before, last = _steps(flow, [scope])
    assert isinstance(last, Batch) and last.last  # sent with the COMMIT
    assert sql_stops.STOP_FENCE_WRITE in [s.sql for s in last.stmts]
    for step in before:  # the audit row included: nothing that takes the fence
        assert isinstance(step, Stmt)
        writes = {
            sql_stops.KILL_INSERT,
            sql_stops.KILL_LIFT,
            sql.SCOPE_DISABLE,
            sql_stops.STOP_FENCE_WRITE,
        }
        assert step.sql not in writes


# --- retention beside a stop ------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("stop", ["switch", "disable"])
@pytest.mark.serial  # advisory lock ids every test on the server shares
def test_t_kil_03_m29_a_stop_made_after_retention_listed_the_session_keeps_it(
    pg: Rig, blocked: Blocked, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    w, session_id = _closed_long_ago(pg)
    real = sql_retention.SESSION_PURGE_LOCK
    paused = real.replace("FROM scopes", "FROM p, scopes")
    wait = "WITH p AS MATERIALIZED (SELECT pg_advisory_xact_lock(7142) AS x) "
    monkeypatch.setattr(sql_retention, "SESSION_PURGE_LOCK", wait + paused)
    blocked.run("SELECT pg_advisory_xact_lock(7142)")

    async def race() -> int:
        purge = pg.ledger.delete_calls_older_than(30, T0 + 400 * DAY)
        purging = asyncio.ensure_future(purge)
        await blocked.waiting()  # it has listed the session, not locked it yet
        if stop == "disable":
            await other.disable_scope(session_id, actor="ops", now=T0)
        else:
            switch = KillSwitch(KillTarget.SCOPE, session_id)
            await other.engage_kill_switch(switch, actor="ops", reason="r", now=T0)
        blocked.run("COMMIT")
        return (await purging).sessions

    with other_process(pg) as other:
        assert pg.run(race()) == 0
    refused_as(pg.hold(w, "D", "1", T0 + 400 * DAY, session="s"))


@pytest.mark.postgres
def test_t_kil_03_m29_retention_leaves_a_session_somebody_is_stopping(
    pg: Rig, blocked: Blocked
) -> None:
    """Its row is locked: retention goes on without waiting, and takes it at the next run."""
    w, session_id = _closed_long_ago(pg)
    blocked.run("SELECT id FROM scopes WHERE id = %s FOR NO KEY UPDATE", session_id)
    assert pg.run(pg.ledger.delete_calls_older_than(30, T0 + 400 * DAY)).sessions == 0
    blocked.run(
        "INSERT INTO kill_switches (id, target_kind, target_ref, reason, created_by, created_at) "
        "VALUES ('k', 'scope', %s, 'r', 'ops', 1)",
        session_id,
    )
    blocked.run("COMMIT")
    assert pg.run(pg.ledger.delete_calls_older_than(30, T0 + 400 * DAY)).sessions == 0
    refused_as(pg.hold(w, "D", "1", T0 + 400 * DAY, session="s"))


# --- a session from before an idle restart ----------------------------------------------------


@pytest.mark.parametrize("stop", STOPS)
def test_t_kil_06_m31_a_stop_on_a_session_reaches_its_rows_from_before_a_restart(
    rig: Rig, stop: Stop
) -> None:
    """A session restarts only once its calls are over (ADR-0050); its old row is stopped too."""
    w = rig.world("10", session_defaults=IDLE)

    def restarted(name: str, at: int) -> tuple[str, str]:
        ids = []
        for n in range(2):
            when = at + n * 61 * SECOND
            ids.append(rig.hold_ok(w, f"{name}{n}", "0.1", when, session=name).session_scope_id)
            rig.settle(f"{name}{n}", "0.1", when)
        assert ids[0] is not None and ids[1] is not None and ids[0] != ids[1]
        return ids[0], ids[1]

    old, new = restarted("a_b", T0)
    other_old, other_new = restarted("axb", T0)  # a name a pattern match would confuse with it
    longer_old, _ = restarted("a_b.c", T0)
    # A live session whose name is the other's and as many characters as a restart adds.
    lookalike = rig.hold_ok(w, "L", "0.1", T0, session=f"a_b.{T0}").session_scope_id
    assert lookalike is not None
    everything = (old, new, other_old, other_new, longer_old, lookalike)
    assert rig.run(rig.ledger.active_kill_switches(everything)) == ()
    stop(rig, new)
    found = rig.run(rig.ledger.active_kill_switches(everything))
    assert {s.target_ref for s in found} == {old, new}


def test_t_kil_06_m31_lifting_it_lets_them_go_on(rig: Rig) -> None:
    w = rig.world("10", session_defaults=IDLE)
    first = rig.hold_ok(w, "A", "1", T0, session="s").session_scope_id
    rig.settle("A", "1", T0)  # a session restarts only once its calls are over (ADR-0050)
    middle = rig.hold_ok(w, "B", "1", T0 + 61 * SECOND, session="s").session_scope_id
    rig.settle("B", "1", T0 + 61 * SECOND)
    last = rig.hold_ok(w, "C", "1", T0 + 122 * SECOND, session="s").session_scope_id
    assert first and middle and last and len({first, middle, last}) == 3
    switch = engage(rig, KillTarget.SCOPE, last)
    found = rig.run(rig.ledger.active_kill_switches((first, middle)))
    assert {s.target_ref for s in found} == {first, middle, last}
    rig.run(rig.ledger.lift_kill_switch(switch, actor="ops", now=T0))
    assert rig.run(rig.ledger.active_kill_switches((first, middle))) == ()
