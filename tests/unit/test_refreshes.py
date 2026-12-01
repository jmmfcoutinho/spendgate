"""`providers.refresh`: the bounds on refreshes and replacements, on an injected clock."""

import asyncio
import threading

import pytest

from spendgate.providers.refresh import PAUSE_SECONDS, Refreshes

pytestmark = pytest.mark.anyio


class Work:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls, self.fail = 0, fail

    def __call__(self) -> None:
        self.calls += 1
        if self.fail:
            raise ConnectionError("the identity provider is down")


async def landed(refreshes: Refreshes) -> None:
    while flights := set(refreshes._flights.values()):
        await asyncio.wait(flights)
        await asyncio.sleep(0)  # their callbacks run


@pytest.mark.parametrize("moved", [PAUSE_SECONDS, -1], ids=["later", "clock_set_back"])
async def test_a_replacement_runs_once_per_pause_and_a_clock_set_back_does_not_block_the_next(
    moved: int,
) -> None:
    now = [1000.0]
    refreshes, work = Refreshes(lambda: now[0]), Work()
    for _ in range(50):
        refreshes.replace("k", work)
        await landed(refreshes)
    assert work.calls == 1
    now[0] += moved
    refreshes.replace("k", work)
    await landed(refreshes)
    assert work.calls == 2


async def test_each_credential_has_its_own_pause() -> None:
    refreshes, work = Refreshes(lambda: 0.0), Work()
    refreshes.replace("a", work)
    refreshes.replace("b", work)
    await landed(refreshes)
    assert work.calls == 2


async def test_t_idn_09_a_failed_refresh_is_tried_once_per_pause_while_the_old_one_is_usable() -> (
    None
):
    now, usable = [0.0], [True]
    refreshes, work = Refreshes(lambda: now[0]), Work(fail=True)

    async def call() -> None:
        await refreshes.ensure("k", lambda: True, work, lambda: usable[0])

    for _ in range(20):
        await call()
    assert work.calls == 1
    now[0] += PAUSE_SECONDS
    await call()
    assert work.calls == 2
    usable[0] = False
    with pytest.raises(ConnectionError):  # nothing to send: asked at once, and failed closed
        await call()
    assert work.calls == 3


async def test_a_refresh_and_a_replacement_of_one_credential_do_not_wait_for_each_other() -> None:
    refreshes, refresh, renew = Refreshes(lambda: 0.0), Work(), Work(fail=True)
    refreshes.replace("k", renew)
    await refreshes.ensure("k", lambda: True, refresh)  # neither joins it nor fails with it
    await landed(refreshes)
    assert (refresh.calls, renew.calls) == (1, 1)


async def test_a_success_ends_the_pause_after_a_failure() -> None:
    refreshes, work = Refreshes(lambda: 0.0), Work(fail=True)

    async def call(*, usable: bool) -> None:
        await refreshes.ensure("k", lambda: True, work, lambda: usable)

    await call(usable=True)
    work.fail = False
    await call(usable=False)  # nothing to send: asked at once, and it works again
    await call(usable=True)
    assert work.calls == 3


def test_a_flight_left_by_a_closed_loop_does_not_block_the_next_loop() -> None:
    refreshes, work = Refreshes(lambda: 0.0), Work()

    async def call() -> None:
        await refreshes.ensure("k", lambda: True, work)

    async def stuck() -> None:
        refreshes._flights["k"] = asyncio.get_running_loop().create_future()

    asyncio.run(stuck())
    asyncio.run(asyncio.wait_for(call(), 5))
    assert work.calls == 1


@pytest.mark.parametrize("raised", [SystemExit, KeyboardInterrupt, asyncio.CancelledError])
async def test_whatever_a_replacement_raises_the_next_ones_still_run(
    raised: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    def dies() -> None:
        raise raised

    monkeypatch.setattr(threading, "excepthook", lambda died: None)
    now = [0.0]
    refreshes, work = Refreshes(lambda: now[0]), Work()
    refreshes.replace("k", dies)
    refreshes.replace("other", work)
    await asyncio.wait_for(landed(refreshes), 5)
    now[0] += PAUSE_SECONDS
    refreshes.replace("k", work)
    await asyncio.wait_for(landed(refreshes), 5)
    assert work.calls == 2


async def test_a_replacement_whose_thread_cannot_start_is_not_made_and_the_next_one_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_thread(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    now = [0.0]
    refreshes, work = Refreshes(lambda: now[0]), Work()
    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", no_thread)
        refreshes.replace("k", work)  # does not raise: it runs while an answer is mapped
    await asyncio.wait_for(landed(refreshes), 5)
    assert work.calls == 0
    now[0] += PAUSE_SECONDS
    refreshes.replace("k", work)
    await asyncio.wait_for(landed(refreshes), 5)
    assert work.calls == 1  # the new one, and not the one given up


async def test_replacements_share_one_thread() -> None:
    refreshes, names = Refreshes(lambda: 0.0), set[int]()
    first, rest = threading.Event(), threading.Event()

    def hung() -> None:
        first.set()
        assert rest.wait(5)

    refreshes.replace("a", hung)
    assert await asyncio.to_thread(first.wait, 5)
    for key in "bcd":
        refreshes.replace(key, lambda: names.add(threading.get_ident()))
    mine = [t for t in threading.enumerate() if t.name == "spendgate-replace"]
    assert len(mine) == 1 and not names
    rest.set()
    await asyncio.wait_for(landed(refreshes), 5)
    assert names == {mine[0].ident}
