"""A half-open probe always ends, whatever ends the call that holds it (ADR-0043, TH-22, C-28).

Through the whole gateway. `tests/unit/test_breaker_endings.py` enumerates every ending, every point
to stop at and every state; here are the ones a caller or a slow network really causes.
"""

import asyncio
from pathlib import Path

import pytest

from spendgate.core.errors import ErrorCode
from spendgate.core.policy import KillSwitch, KillTarget
from tests.fakes import Script
from tests.integration.harness import CHAT, Stack, async_test, open_stack, wait_until
from tests.integration.uploads import second_key

MSG = [{"role": "user", "content": "hi"}]
BREAKER_TRIPS = 5  # `routing.min_requests`
HANG = Script(hang=True)


async def ask(s: Stack, key: str, model: str = "alpha-one", **extra: object) -> int:
    body = {"model": model, "messages": MSG, "max_tokens": 16} | extra
    return (await s.post(CHAT, body, key=key)).status_code


async def half_open(s: Stack, model: str = "alpha-one") -> None:
    for _ in range(BREAKER_TRIPS):
        s.fake.enqueue(Script(status=500))
        assert await ask(s, s.secret, model) == 502
    assert await ask(s, s.secret, model) == 503
    s.clock.advance(seconds=6)  # the provider is healthy again from here on


async def cancel(s: Stack, call: "asyncio.Future[int]", sent: int) -> None:
    await wait_until(lambda: s.fake.calls == sent + 1)
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    await s.pipeline.drain()


@pytest.mark.parametrize("model", ["gemini", "bedrock-haiku"])
@async_test
async def test_t_brk_01_an_untranslatable_probe_does_not_take_the_deployment_away(
    tmp_path: Path, model: str
) -> None:
    async with open_stack(tmp_path) as s:
        victim = await second_key(s)
        await half_open(s, model)
        spent = await s.totals()
        assert await ask(s, s.secret, model, seed=1) == 400
        assert await s.totals() == spent  # never sent: free, as before
        assert await ask(s, victim, model) == 200


@async_test
async def test_t_brk_01_a_cancelled_probe_does_not_take_the_deployment_away(tmp_path: Path) -> None:
    async with open_stack(tmp_path) as s:
        victim = await second_key(s)
        await half_open(s)
        s.fake.enqueue(HANG)
        spent, sent = (await s.totals())[0], s.fake.calls
        await cancel(s, asyncio.ensure_future(ask(s, s.secret)), sent)
        assert await ask(s, victim) == 200
        hold = s.observer.held[-2].hold.nano
        assert (await s.totals())[0] == spent + hold + 3500  # the cancel is charged in full (M-13)


@async_test
async def test_t_brk_01_a_probe_that_meets_the_deadline_does_not_take_the_deployment_away(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path, pipeline_kwargs={"max_request_seconds": 0.2}) as s:
        victim = await second_key(s)
        await half_open(s)
        s.fake.enqueue(HANG)
        assert await ask(s, s.secret) == 504
        assert await ask(s, victim) == 200


@async_test
async def test_t_brk_01_a_shutdown_that_cuts_a_probe_leaves_a_working_breaker(
    tmp_path: Path,
) -> None:
    """Library mode closes a pipeline's calls and may go on using it: the place is free."""
    async with open_stack(tmp_path) as s:
        await half_open(s)
        s.fake.enqueue(HANG)
        sent = s.fake.calls
        call = asyncio.ensure_future(ask(s, s.secret))
        await cancel(s, call, sent)
        await s.pipeline.aclose()
        assert await ask(s, s.secret) == 200


@async_test
async def test_t_brk_01_a_probe_nobody_ends_is_outlived_by_the_backstop(tmp_path: Path) -> None:
    """A provider that never answers: the others wait for one cooldown, not for the deadline."""
    async with open_stack(tmp_path) as s:
        victim = await second_key(s)
        await half_open(s)
        s.fake.enqueue(HANG)
        sent = s.fake.calls
        stuck = asyncio.ensure_future(ask(s, s.secret))
        await wait_until(lambda: s.fake.calls == sent + 1)
        assert await ask(s, victim) == 503
        s.clock.advance(seconds=5)
        assert await ask(s, victim) == 200
        await cancel(s, stuck, s.fake.calls - 1)


@async_test
async def test_t_brk_01_a_kill_switch_met_by_a_probe_takes_no_place(tmp_path: Path) -> None:
    """A switch refuses at the hold, before a deployment is picked: there is no probe to end."""
    async with open_stack(tmp_path) as s:
        await half_open(s)
        switch = KillSwitch(KillTarget.GLOBAL)
        sid = await s.ledger.engage_kill_switch(switch, actor="t", reason="t", now=s.clock.now())
        assert await ask(s, s.secret) == 503
        assert s.observer.refused[-1].code is ErrorCode.KILL_SWITCH
        await s.ledger.lift_kill_switch(sid, actor="t", now=s.clock.now())
        assert await ask(s, s.secret) == 200


@async_test
async def test_t_brk_01_a_failed_probe_still_reopens_the_breaker(tmp_path: Path) -> None:
    async with open_stack(tmp_path) as s:
        victim = await second_key(s)
        await half_open(s)
        s.fake.enqueue(Script(status=500))
        assert await ask(s, s.secret) == 502
        assert await ask(s, victim) == 503
        s.clock.advance(seconds=6)
        assert await ask(s, victim) == 200


@async_test
async def test_connection_failures_still_open_the_breaker(tmp_path: Path) -> None:
    async with open_stack(tmp_path) as s:
        s.fake.enqueue(*[Script(refuse_connection=True)] * 6)  # each call tries twice
        for _ in range(3):
            assert await ask(s, s.secret) == 502
        assert await ask(s, await second_key(s)) == 503


@pytest.mark.parametrize("model", ["gemini", "bedrock-haiku"])
@async_test
async def test_t_brk_07_free_calls_do_not_use_up_the_places_beside_a_slow_probe(
    tmp_path: Path, model: str
) -> None:
    """One slow call is the probe; ten calls a second that the real adapter refuses cost nothing."""
    async with open_stack(tmp_path) as s:
        victim = await second_key(s)
        await half_open(s, model)
        s.fake.enqueue(HANG)
        spent, sent = (await s.totals())[0], s.fake.calls
        slow = asyncio.ensure_future(ask(s, s.secret, model))
        await wait_until(lambda: s.fake.calls == sent + 1)
        answers = []
        for _ in range(6):
            for _ in range(10):
                s.clock.advance(ms=100)
                assert await ask(s, s.secret, model, seed=1) in {400, 503}
            answers.append(await ask(s, victim, model))
        assert answers[:4] == [503] * 4 and answers[4:] == [200] * 2  # at the first cooldown
        assert (await s.totals())[0] > spent  # only the victim's two
        await cancel(s, slow, s.fake.calls - 1)
