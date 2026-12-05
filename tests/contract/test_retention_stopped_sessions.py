"""Retention beside a stop (T-KIL-03, T-ADM-21): a session that is over but that no call closed is
kept while a kill switch or `disable_scope` stops it, as a closed one is, so its name stays stopped.
A stop that comes in after retention has read the list keeps it too.
"""

import asyncio

import pytest

from spendgate.core.policy import KeyPolicy, KillSwitch, KillTarget
from spendgate.core.sessions import SessionDefaults
from spendgate.ledger import sql_retention
from tests.contract.rig import T0, Rig, World
from tests.contract.test_kill_switches import (
    STOPS,
    Blocked,
    Stop,
    blocked,  # noqa: F401 - fixture
    engage,
    other_process,
    pg,  # noqa: F401 - fixture
    refused_as,
)
from tests.contract.test_retention_unclosed_sessions import NOW, exists, purge

IDLE = SessionDefaults(idle_seconds=60)


def left_over(rig: Rig) -> tuple[World, KeyPolicy, str]:
    """One settled call in a session long ago, which its idle limit has ended since."""
    w = rig.world("100")
    key = rig.add_key(w, "k0", IDLE)
    held = rig.hold_ok(w, "r0", "1", key=key, session="person.name")
    rig.settle("r0", "1")
    assert held.session_scope_id is not None
    return w, key, held.session_scope_id


@pytest.mark.parametrize("stop", STOPS)
def test_t_kil_03_t_adm_21_a_stopped_session_that_is_over_is_kept(rig: Rig, stop: Stop) -> None:
    w, key, session = left_over(rig)
    stop(rig, session)
    assert purge(rig) == 0 and exists(rig, session)
    refused_as(rig.hold(w, "again", "1", NOW, key=key, session="person.name"))


def test_t_kil_03_t_adm_21_one_whose_switch_was_lifted_is_deleted(rig: Rig) -> None:
    _, _, session = left_over(rig)
    switch = engage(rig, KillTarget.SCOPE, session)
    rig.run(rig.ledger.lift_kill_switch(switch, actor="ops", now=T0))
    assert purge(rig) == 1 and not exists(rig, session)


@pytest.mark.postgres
@pytest.mark.parametrize("stop", ["switch", "disable"])
@pytest.mark.serial  # advisory lock ids every test on the server shares
def test_t_kil_03_t_adm_21_a_stop_made_after_the_list_was_read_keeps_it(
    pg: Rig,  # noqa: F811 - fixture
    blocked: Blocked,  # noqa: F811 - fixture
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
) -> None:
    w, key, session = left_over(pg)
    real = sql_retention.SESSION_PURGE_LOCK
    paused = real.replace("FROM scopes", "FROM p, scopes")
    wait = "WITH p AS MATERIALIZED (SELECT pg_advisory_xact_lock(7143) AS x) "
    monkeypatch.setattr(sql_retention, "SESSION_PURGE_LOCK", wait + paused)
    blocked.run("SELECT pg_advisory_xact_lock(7143)")

    async def race() -> int:
        purging = asyncio.ensure_future(pg.ledger.delete_calls_older_than(90, NOW))
        await blocked.waiting()  # it has read the session as over, and not locked it yet
        if stop == "disable":
            await other.disable_scope(session, actor="ops", now=T0)
        else:
            switch = KillSwitch(KillTarget.SCOPE, session)
            await other.engage_kill_switch(switch, actor="ops", reason="r", now=T0)
        blocked.run("COMMIT")
        return (await purging).sessions

    with other_process(pg) as other:
        assert pg.run(race()) == 0
    assert exists(pg, session)
    refused_as(pg.hold(w, "again", "1", NOW, key=key, session="person.name"))
