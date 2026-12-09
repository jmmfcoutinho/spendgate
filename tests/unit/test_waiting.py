"""`Waiting`: what stopping a call that has no open stream yet does to the task that sends it."""

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from spendgate.core.failures import StopReason
from spendgate.core.money import Money
from spendgate.core.outcomes import Outcome
from spendgate.core.policy import KeyPolicy
from spendgate.pipeline import answers
from spendgate.pipeline.settle import Book, Flight, Pricing, decide
from spendgate.pipeline.waiting import Stopped, Waiting
from spendgate.pipeline.watch import StreamFacts
from tests.unit.test_pipeline_settle import NOW, catalog

FACTS = StreamFacts(
    KeyPolicy("key-1", "scope-1"), ("scope-1",), "openai/gpt-6-luna", "openai", None, route_keys=()
)
FLIGHT = Flight(1, "openai", "alpha/0", 0)
KILL = StopReason.KILL_SWITCH
HOLD = Money.from_amount("1", "USD")


def book(*, sent: bool) -> Book:
    entry = catalog().lookup("openai", "gpt-6-luna", NOW)
    return Book(Pricing(entry, 10**9, HOLD), "alpha/0", flight=FLIGHT if sent else None)


def waiting(*, sent: bool, stream: bool) -> Waiting:
    return Waiting(book(sent=sent), FACTS, stream=stream)


async def run(
    call: Waiting, body: Callable[[], Awaitable[str]], act: Callable[["asyncio.Task[str]"], None]
) -> str:
    """Send under `call`; `act` happens while the send waits."""

    async def send() -> str:
        with call:
            return await body()

    task = asyncio.ensure_future(send())
    await asyncio.sleep(0)
    act(task)
    return await bounded(task)


async def bounded(task: "asyncio.Task[str]") -> str:
    """The task's result; one that never ends is a failure, not a hang."""
    done, _ = await asyncio.wait({task}, timeout=5)
    if not done:
        task.cancel()
        await asyncio.wait({task}, timeout=5)
        raise AssertionError("the call was never stopped")
    return await task


async def forever() -> str:
    await asyncio.Event().wait()
    return "unreachable"


@pytest.mark.parametrize(("sent", "stream"), [(False, False), (False, True), (True, True)])
def test_t_kil_09_m31_a_stop_ends_an_unsent_call_and_a_stream_that_waits(
    sent: bool, stream: bool
) -> None:
    call = waiting(sent=sent, stream=stream)
    with pytest.raises(Stopped) as stopped:
        asyncio.run(run(call, forever, lambda _t: call.abort(KILL)))
    assert stopped.value.reason is KILL


def test_t_kil_12_m31_a_stop_leaves_a_sent_buffered_call_alone_but_not_its_next_attempt() -> None:
    call, gate = waiting(sent=True, stream=False), asyncio.Event()

    async def answer() -> str:
        await gate.wait()
        return "answered"

    def stop(_task: "asyncio.Task[str]") -> None:
        call.abort(KILL)
        gate.set()

    assert asyncio.run(run(call, answer, stop)) == "answered"
    with pytest.raises(Stopped):
        call.check()


def test_the_first_reason_is_the_one_that_counts() -> None:
    call = waiting(sent=False, stream=True)

    def stop(_task: "asyncio.Task[str]") -> None:
        call.abort(KILL)
        call.abort(StopReason.LEASE_LOST)

    with pytest.raises(Stopped) as stopped:
        asyncio.run(run(call, forever, stop))
    assert stopped.value.reason is KILL


def test_a_client_that_leaves_at_the_same_moment_is_still_a_cancel() -> None:
    call = waiting(sent=True, stream=True)

    def both(task: "asyncio.Task[str]") -> None:
        call.abort(KILL)
        task.cancel()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(call, forever, both))


def test_a_stop_outside_the_send_cancels_nothing_and_is_found_by_the_next_check() -> None:
    call = waiting(sent=False, stream=True)

    async def main() -> str:
        call.abort(KILL)  # between the hold and the send
        await asyncio.sleep(0)
        with call, pytest.raises(Stopped):
            call.check()
        call.abort(KILL)  # and after it
        await asyncio.sleep(0)
        return "not cancelled"

    assert asyncio.run(main()) == "not cancelled"


@pytest.mark.parametrize("raises", [False, True])
def test_a_send_that_ends_in_spite_of_the_stop_leaves_no_cancel_behind(raises: bool) -> None:
    """Its head had arrived: the stream that opens is stopped by the reason kept here. What is
    counted is the sending task's own cancels."""
    call = waiting(sent=True, stream=True)

    left: list[int] = []

    async def swallows() -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if raises:
                raise ValueError("the adapter failed") from None
        return "head"

    async def send() -> str:
        task = asyncio.current_task()
        assert task is not None
        try:
            with call:
                return await swallows()
        finally:
            left.append(task.cancelling())

    async def main() -> str:
        task = asyncio.ensure_future(send())
        await asyncio.sleep(0)
        call.abort(KILL)
        return await bounded(task)

    if raises:
        with pytest.raises(ValueError, match="adapter"):
            asyncio.run(main())
    else:
        assert asyncio.run(main()) == "head"
    assert left == [0]
    assert call.reason is KILL


@pytest.mark.parametrize("reason", list(StopReason))
def test_m13_a_stopped_call_is_charged_the_full_hold_if_sent_and_nothing_if_not(
    reason: StopReason,
) -> None:
    for sent in (True, False):
        b = book(sent=sent)
        outcome, failed = answers.stopped(b, reason)
        decision = decide(b, outcome, now=5)
        assert decision.release is not sent
        assert decision.charge == (HOLD if sent else Money.zero("USD"))
        assert [a.error_code for a in decision.attempts] == ([reason] if sent else [])
        assert decision.outcome is (Outcome.STREAM_BROKEN if sent else Outcome.CANCELLED)
        assert failed.status == {
            StopReason.KILL_SWITCH: 503, StopReason.SESSION_TIME: 402,
        }.get(reason, 502 if sent else 503)  # fmt: skip
        assert failed.should_retry is (failed.refusal.code.value == "ledger_unavailable")
