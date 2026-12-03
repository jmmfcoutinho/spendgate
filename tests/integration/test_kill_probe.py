"""Whatever the heartbeat stops a half-open probe for, its place is free again (ADR-0043, ADR-0045).

Joint with the breaker: it needs the permit an attempt runs inside, and is skipped without it. What
this file holds on to is that a stop of any kind ends the call inside that permit's block.
"""

import asyncio
from pathlib import Path

import pytest

from spendgate.core import health
from spendgate.core.policy import KillSwitch, KillTarget
from spendgate.core.sessions import SessionDefaults
from spendgate.pipeline.candidates import Target
from tests.fakes import Script
from tests.integration.harness import CHAT, Stack, async_test, open_stack, wait_until
from tests.integration.stream_rig import AsgiCall
from tests.integration.test_gateway_stream_stops import SESSION, beat
from tests.integration.test_kill_in_flight import Beats, Unreadable, unreadable

pytestmark = pytest.mark.skipif(
    not hasattr(health, "Permit"), reason="joint test: needs the breaker's permit (ADR-0043)"
)
BODY: dict[str, object] = {
    "model": "alpha-one", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}],
}  # fmt: skip


async def half_open(s: Stack) -> None:
    """The deployment's breaker has tripped and cooled: the next call is its probe."""
    for _ in range(5):
        s.fake.enqueue(Script(status=500))
        assert (await s.post(CHAT, BODY)).status_code == 502
    assert (await s.post(CHAT, BODY)).status_code == 503
    s.clock.advance(seconds=6)


def holder(target: Target) -> object:
    """The permit that has the half-open place, if any."""
    return getattr(target.shared.health, "_probe")  # noqa: B009 - not on a branch without permits


async def by_kill_switch(s: Stack, _ledger: Unreadable) -> None:
    switch = KillSwitch(KillTarget.GLOBAL)
    made = await s.ledger.engage_kill_switch(switch, actor="t", reason="r", now=s.clock.now())
    await beat(s)
    await s.ledger.lift_kill_switch(made, actor="t", now=s.clock.now())


async def by_session_time(s: Stack, _ledger: Unreadable) -> None:
    s.clock.advance(seconds=31)
    await beat(s)


async def by_lost_lease(s: Stack, _ledger: Unreadable) -> None:
    assert len((await s.ledger.sweep_expired(s.clock.now() + 10**6)).expired) == 1
    await beat(s)


async def by_unreadable_switches(s: Stack, ledger: Unreadable) -> None:
    ledger.down = True
    await Beats(s).run(3)
    ledger.down = False


CUTS = [by_kill_switch, by_session_time, by_lost_lease, by_unreadable_switches]


@pytest.mark.parametrize("sent", [True, False], ids=["sent", "unsent"])
@pytest.mark.parametrize("cut", CUTS, ids=[c.__name__ for c in CUTS])
@async_test
async def test_t_brk_01_a_probe_the_heartbeat_stops_gives_its_place_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cut: object,
    sent: bool,
) -> None:
    made: list[Unreadable] = []
    defaults = SessionDefaults(max_seconds=90 if cut is by_unreadable_switches else 30)
    async with open_stack(tmp_path, wrap_ledger=unreadable(made), session_defaults=defaults) as s:
        await half_open(s)
        (target,) = s.pipeline._router.targets("alpha-one")
        waiting = asyncio.Event()

        async def prepare(_deployment: object) -> None:  # a token refresh that does not end
            waiting.set()
            await asyncio.Event().wait()

        calls = s.fake.calls
        if sent:
            s.fake.enqueue(Script(hang=True))
        else:
            monkeypatch.setattr(s.pipeline._providers["openai"], "prepare", prepare)
        probe = AsgiCall(s.app, CHAT, BODY | {"stream": True}, s.secret, SESSION)
        task = asyncio.ensure_future(probe.start())
        await wait_until(lambda: s.fake.calls == calls + 1 if sent else waiting.is_set())
        assert holder(target) is not None  # the call under test is the probe
        await cut(s, made[0])  # type: ignore[operator]
        call = await asyncio.wait_for(task, 5)
        await call.read_all()
        await call.finish()
        assert call.status in {402, 502, 503}
        assert holder(target) is None
        monkeypatch.undo()
        assert (await s.post(CHAT, BODY)).status_code == 200  # the next call is the next probe
        assert target.shared.health.state is health.HealthState.CLOSED
