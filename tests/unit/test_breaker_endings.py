"""However an attempt ends, its half-open place is given back, and it says only what it knows.

ADR-0043, threat-model TH-22 and C-28. The endings are enumerated from the code (every transport
failure, every status, every adapter step, every point where a call can be stopped, every call to a
collaborator that could raise) and met in every state of the breaker.
"""

import asyncio
import contextlib
import itertools
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from spendgate.config import Settings
from spendgate.core.health import HealthState
from spendgate.pipeline.forward_results import Answered, Failed
from spendgate.pipeline.transport import _CODES
from spendgate.providers.port import Untranslatable
from tests.unit.breaker_rig import COOLDOWN_MS, FAILING, TRIPS, Call, Rig, Script
from tests.unit.test_pipeline_steps import settings as make_settings

BROKEN, WORKING, SILENT, COOLS = "broken", "working", "silent", "cools"
STREAM_HEAD = Script(stream=True, body=(b'data: {"choices": []}\n\n',))
BIG = tuple([b"x" * (512 * 1024)] * 3)  # over the 1 MiB cap of an error answer to a stream
HUGE = tuple([b"\0" * (1024 * 1024)] * 65)  # over the 64 MiB cap of a buffered answer
REFUSED = Untranslatable("seed is not supported", "seed")
BUG = RuntimeError("a bug")


@pytest.fixture(scope="module")
def s(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    return make_settings(tmp_path_factory.mktemp("cfg"))


def made(kind: type[Exception]) -> Exception:
    if kind is httpx.TooManyRedirects:
        return kind("x", request=httpx.Request("POST", "https://x.test"))
    return kind("x")


# What a call that never reached the provider, or our own bug, says: nothing. A pool timeout is our
# own pool being full. Everything else on the wire failed at the provider or on the way to it.
WIRE = {
    f"send_{kind.__name__}": (
        Script(send=made(kind)),
        SILENT if kind is httpx.PoolTimeout else BROKEN,
    )
    for kind, _ in _CODES
}
MID_BODY = {
    f"read_{kind.__name__}_{'stream' if stream else 'buffered'}_{status}": (
        Script(stream=stream, status=status, body=(b"{",), read=made(kind)),
        BROKEN,
    )
    for kind in (httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.DecodingError)
    for stream, status in ((False, 200), (False, 400), (True, 400))
}
STATUSES = {
    f"status_{status}_{'stream' if stream else 'buffered'}": (
        Script(stream=stream, status=status, body=(b"{}",)),
        COOLS if status == 429
        else BROKEN if status < 400 or status >= 500 or status in {401, 408}
        else WORKING,
    )
    for status in range(300, 600)
    for stream in (False, True)
}  # fmt: skip
FAULTS = {
    code: (Script(status=status, body=(b'{"error":{"code":"%s"}}' % code.encode(),)), BROKEN)
    for code, status in (("invalid_api_key", 400), ("model_not_found", 404))
}
OURS = {
    "untranslatable": (Script(at="translate", raises=REFUSED), SILENT),
    "translate_raises": (Script(at="translate", raises=BUG), SILENT),
    "prepare_refuses": (Script(at="prepare", raises=REFUSED), SILENT),
    "prepare_raises": (Script(at="prepare", raises=BUG), SILENT),
    "httpx_cannot_build_the_request": (Script(unbuildable=True), SILENT),
    "send_raises_os_error": (Script(send=OSError("x")), BROKEN),
    "send_raises_a_surprise": (Script(send=BUG), BROKEN),
    "relay_raises": (Script(stream=True, at="relay", raises=BUG), SILENT),
    "usage_raises": (Script(at="usage", raises=BUG), SILENT),
    "response_raises": (Script(at="response", raises=BUG), WORKING),  # it had answered in full
    "error_raises_on_a_400": (Script(status=400, at="error", raises=BUG), SILENT),
    "error_raises_on_a_500": (Script(status=500, at="error", raises=BUG), BROKEN),
    "error_raises_on_a_401": (Script(status=401, at="error", raises=BUG), BROKEN),
    "answer_over_the_size_cap": (Script(body=HUGE), SILENT),
    "a_5xx_over_the_size_cap": (Script(status=500, body=HUGE), BROKEN),
    "a_4xx_to_a_stream_over_the_cap": (Script(stream=True, status=400, body=BIG), SILENT),
    "a_5xx_to_a_stream_over_the_cap": (Script(stream=True, status=503, body=BIG), BROKEN),
    "ok": (Script(), WORKING),
    "ok_without_usage": (Script(body=(b"not json",)), WORKING),
}
ENDINGS = WIRE | MID_BODY | STATUSES | FAULTS | OURS
GROUPS = {
    "wire": WIRE, "mid_body": MID_BODY, "statuses": STATUSES, "faults": FAULTS, "ours": OURS,
}  # fmt: skip


# --- the states a breaker can be in when an attempt is admitted, or while it runs -----------------


def closed(_rig: Rig) -> None:
    pass


def back_from_busy(rig: Rig) -> None:
    rig.run(Script(status=429, body=(b"{}",)))
    rig.clock.advance(ms=COOLDOWN_MS)


def half_open(rig: Rig) -> None:
    rig.open_breaker()
    rig.clock.advance(ms=COOLDOWN_MS)


def half_open_past_the_backstop(rig: Rig) -> None:
    half_open(rig)
    rig.start().step()  # a probe that is never heard of again
    rig.clock.advance(ms=COOLDOWN_MS)


STATES = [closed, back_from_busy, half_open, half_open_past_the_backstop]


def nothing_happens(_rig: Rig) -> None:
    pass


def the_breaker_opens(rig: Rig) -> None:
    for _ in range(TRIPS):
        rig.run(FAILING)


def the_breaker_goes_half_open(rig: Rig) -> None:
    the_breaker_opens(rig)
    rig.clock.advance(ms=COOLDOWN_MS)
    rig.run(Script(at="translate", raises=REFUSED))  # half-open starts when somebody asks


MEANWHILE = [nothing_happens, the_breaker_opens, the_breaker_goes_half_open]


def assert_no_probe_is_out(rig: Rig) -> None:
    """The next caller is served: now or, if the breaker is open, right after its cooldown. A
    refusal while half-open means that a place is held (the backstop must not be what frees it)."""
    rig.provider.tripwire = lambda: None
    if not rig.serves():
        assert all(t.shared.health.state is HealthState.OPEN for t in rig.targets)
        rig.clock.advance(ms=COOLDOWN_MS)
        assert rig.serves()


# --- every ending, every state --------------------------------------------------------------------


@pytest.mark.parametrize("group", GROUPS)
@pytest.mark.parametrize("state", STATES)
def test_t_brk_01_no_ending_leaves_a_probe_out(
    s: Settings, group: str, state: Callable[[Rig], None]
) -> None:
    for name, (script, _) in GROUPS[group].items():
        rig = Rig(s)
        state(rig)
        before = rig.sent
        rig.run(script)
        assert rig.sent > before or name in OURS or name in WIRE, f"{name} was not admitted"
        assert_no_probe_is_out(rig)


@pytest.mark.parametrize("group", GROUPS)
def test_t_brk_02_every_ending_says_only_what_it_knows_when_closed(s: Settings, group: str) -> None:
    """Five endings in a row open the breaker if, and only if, they would fail for every caller."""
    for name, (script, says) in GROUPS[group].items():
        if says is COOLS:
            continue
        rig = Rig(s)
        for _ in range(TRIPS):
            rig.run(script)
        assert rig.refuses() is (says is BROKEN), name


@pytest.mark.parametrize("group", GROUPS)
def test_t_brk_02_every_ending_says_only_what_it_knows_when_half_open(
    s: Settings, group: str
) -> None:
    """Broken reopens, working closes (two calls at once), silent does neither (one at a time)."""
    for name, (script, says) in GROUPS[group].items():
        rig = Rig(s)
        half_open(rig)
        rig.run(script)
        first, second = rig.start(), rig.start()
        first.step()
        second.step()
        admitted = [not call.done for call in (first, second)]
        expected = {
            BROKEN: [False, False], COOLS: [False, False],
            WORKING: [True, True], SILENT: [True, False],
        }  # fmt: skip
        assert admitted == expected[says], name
        for call in (first, second):
            if not call.done:
                call.stop(None)


def test_a_silent_ending_adds_nothing_to_the_failure_share(s: Settings) -> None:
    """Neither a failure nor a success: it must not dilute real failures below the threshold."""
    for name, (script, says) in ENDINGS.items():
        if says is SILENT and "over" not in name:
            rig = Rig(s)
            for _ in range(2 * TRIPS):
                rig.run(script)
            for _ in range(TRIPS):
                rig.run(FAILING)
            assert rig.refuses(), name


# --- stopped at any point -------------------------------------------------------------------------

STOPS: dict[str, BaseException | None] = {
    "client_cancel": asyncio.CancelledError(),  # also the deadline: asyncio.timeout cancels
    "loop_closed": None,  # GeneratorExit
    "interrupt": KeyboardInterrupt(),
    "surprise": RuntimeError("thrown in"),
}
STOPPABLE = {
    "ok": Script(),
    "stream_head": STREAM_HEAD,
    "stream_error": Script(stream=True, status=500, body=(b"{", b"}")),
    "throttled_then_again": Script(status=429, body=(b"{}",)),
    "unreachable_then_again": Script(send=httpx.ConnectError("x")),
}


@pytest.mark.parametrize("meanwhile", MEANWHILE)
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("script", STOPPABLE)
@pytest.mark.parametrize("stop", STOPS)
def test_t_brk_01_a_call_stopped_at_any_point_leaves_no_probe_out(
    s: Settings,
    stop: str,
    script: str,
    state: Callable[[Rig], None],
    meanwhile: Callable[[Rig], None],
) -> None:
    reached = 0
    for steps in itertools.count(1):
        rig = Rig(s)
        state(rig)
        call = rig.start(STOPPABLE[script])
        if any(call.step() for _ in range(steps)):
            break  # it ended by itself before this point: every earlier one was tried
        reached += 1
        meanwhile(rig)
        call.stop(STOPS[stop])
        assert_no_probe_is_out(rig)
    assert reached >= 2  # at least while it readies its credentials and while it sends


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("script", [*STOPPABLE, "bad_request", "untranslatable"])
def test_t_brk_01_a_collaborator_that_raises_anywhere_leaves_no_probe_out(
    s: Settings, script: str, state: Callable[[Rig], None]
) -> None:
    """The path nobody thought of: the n-th call into anything (clock, adapter, transport, body,
    observer) raises, whatever it is, and an error no `except Exception` sees."""
    extra = {
        "bad_request": Script(status=400, body=(b"{}",)),
        "untranslatable": Script(at="translate", raises=REFUSED),
    }
    for fault in (RuntimeError("injected"), KeyboardInterrupt()):
        for nth in itertools.count(1):
            rig = Rig(s)
            state(rig)
            countdown = itertools.count(nth, -1)

            def tripwire(
                fault: BaseException = fault, countdown: "itertools.count[int]" = countdown
            ) -> None:
                if next(countdown) == 1:
                    raise fault

            rig.provider.tripwire = tripwire
            call = rig.start((STOPPABLE | extra)[script])
            with contextlib.suppress(RuntimeError, KeyboardInterrupt):
                call.finish()
            fired = next(countdown) < 1
            assert_no_probe_is_out(rig)
            if not fired:
                assert nth > 3
                break


def test_t_brk_01_a_probe_nobody_ends_holds_its_place_for_one_cooldown(s: Settings) -> None:
    """A call that neither ends nor answers (a hung provider, a lost task) costs the others one
    cooldown; it can then still say what it learns."""
    rig = Rig(s)
    half_open(rig)
    stuck = rig.start()
    stuck.step()
    rig.clock.advance(ms=COOLDOWN_MS - 1)
    assert rig.refuses()
    rig.clock.advance(ms=1)
    assert rig.serves()
    assert isinstance(stuck.finish(), Answered)


def test_t_brk_05_a_slow_healthy_probe_is_not_undone_by_one_failure(s: Settings) -> None:
    for _ in range(20):
        rig = Rig(s)
        half_open(rig)
        slow = rig.start()
        slow.step()
        rig.clock.advance(ms=45_000)
        rig.run(FAILING)
        assert isinstance(slow.finish(), Answered)
        assert rig.targets[0].shared.health.state is HealthState.CLOSED


def test_two_instances_behave_independently(s: Settings) -> None:
    one, other = Rig(s), Rig(s)
    half_open(one)
    probe = one.start()
    probe.step()
    assert one.refuses() and other.serves()
    half_open(other)
    assert other.serves() and one.refuses()  # the other's success closed only its own


# --- the place beside a probe that has not ended, with other candidates and without --------------


def parked(rig: Rig, seconds: int) -> list[Call]:
    """One call a second while the first deployment is half-open and hangs; who waits on it?"""
    first = rig.targets[0]
    for _ in range(TRIPS):
        permit = first.shared.health.allow(rig.clock.now())
        assert permit is not None
        first.shared.health.record_failure(permit, rig.clock.now())
    rig.clock.advance(ms=COOLDOWN_MS)
    waiting: list[Call] = []
    for _ in range(seconds):
        call = rig.start()
        if not any(call.step() for _ in range(2)):  # at its send, or past it
            if call.book.flight is not None and call.book.flight.deployment == first.label:
                waiting.append(call)
            else:
                assert isinstance(call.finish(), Answered)
        rig.clock.advance(ms=1_000)
    return waiting


def test_t_brk_07_no_caller_is_parked_beside_a_hung_probe_while_another_candidate_serves(
    s: Settings,
) -> None:
    waiting = parked(Rig(s, "alpha"), 600)
    assert len(waiting) == 1  # the probe itself
    for call in waiting:
        call.stop(asyncio.CancelledError())


def test_t_brk_07_without_another_candidate_one_call_goes_beside_it_each_cooldown(
    s: Settings,
) -> None:
    waiting = parked(Rig(s), 600)
    assert len(waiting) == 600 * 1_000 // COOLDOWN_MS
    for call in waiting:
        call.stop(asyncio.CancelledError())


def test_t_brk_07_a_call_that_already_tried_another_candidate_is_not_sent_beside_a_hung_probe(
    s: Settings,
) -> None:
    rig = Rig(s, "alpha")
    (stuck,) = parked(rig, 10)
    sent = rig.sent
    assert isinstance(rig.run(Script(status=429, body=(b"{}",))), Failed)
    assert rig.sent == sent + 1  # the second deployment only
    stuck.stop(asyncio.CancelledError())


SENT: dict[str, tuple[Script, bool]] = {  # (script, cancelled once it was sent)
    "cancelled_buffered": (Script(), True),
    "cancelled_stream": (STREAM_HEAD, True),
    "refused_connection": (Script(send=httpx.ConnectError("x")), False),
    "answer_over_the_size_cap": (Script(body=HUGE), False),
    "our_adapter_raised_on_the_answer": (Script(at="usage", raises=BUG), False),
    "error_over_the_cap_to_a_stream": (Script(stream=True, status=400, body=BIG), False),
}


@pytest.mark.parametrize("ending", SENT)
def test_t_brk_07_a_call_that_was_sent_uses_its_place_however_it_ends(
    s: Settings, ending: str
) -> None:
    """It is charged, or it failed: if it gave the place back, one caller could take every place.
    Also when it says nothing about the provider."""
    script, cancelled = SENT[ending]
    rig = Rig(s)
    half_open(rig)
    stuck = rig.start()
    for _ in range(2):
        stuck.step()
    rig.clock.advance(ms=COOLDOWN_MS)
    beside = rig.start(script)
    for _ in range(2):  # through `prepare`, to the send
        beside.step()
    if cancelled:
        beside.stop(asyncio.CancelledError())
    else:
        beside.finish()
    assert rig.refuses()
    rig.clock.advance(ms=COOLDOWN_MS)
    assert rig.serves()


def test_t_brk_07_a_full_pool_or_a_request_never_sent_uses_no_place(s: Settings) -> None:
    rig = Rig(s)
    half_open(rig)
    stuck = rig.start()
    for _ in range(2):
        stuck.step()
    rig.clock.advance(ms=COOLDOWN_MS)
    for script in (
        Script(send=httpx.PoolTimeout("x")), Script(at="prepare", raises=BUG),
        Script(at="translate", raises=REFUSED), Script(at="translate", raises=BUG),
    ):  # fmt: skip
        for _ in range(3):
            rig.run(script)
    cancelled = rig.start()
    cancelled.step()  # readying its credentials
    cancelled.stop(asyncio.CancelledError())
    assert rig.serves()


# --- any interleaving -----------------------------------------------------------------------------

SCRIPTS = [
    Script(), FAILING, STREAM_HEAD, Script(status=429, body=(b"{}",)),
    Script(status=400, body=(b"{}",)), Script(status=401, body=(b"{}",)),
    Script(send=httpx.ConnectError("x")), Script(send=httpx.PoolTimeout("x")),
    Script(read=httpx.ReadError("x")), Script(at="translate", raises=REFUSED),
    Script(at="prepare", raises=BUG), Script(at="usage", raises=BUG), Script(unbuildable=True),
    Script(stream=True, at="relay", raises=BUG), Script(stream=True, status=503, body=BIG),
]  # fmt: skip
OPS = st.one_of(
    st.tuples(st.just("start"), st.integers(0, len(SCRIPTS) - 1)),
    st.tuples(st.just("step"), st.integers(0, 7)),
    st.tuples(st.just("step"), st.integers(0, 7)),
    st.tuples(st.just("cancel"), st.integers(0, 7)),
    st.tuples(st.just("close"), st.integers(0, 7)),
    st.tuples(st.just("advance"), st.sampled_from([1, 250, 500, 1_000, 5_000, 12_000])),
)


def play(rig: Rig, ops: list[tuple[str, int]], check: Callable[[list[Call]], None]) -> None:
    """Run `ops` over concurrent calls, checking after each, then end every call still running."""
    calls: list[Call] = []
    for op, n in ops:
        if op == "start":
            calls.append(rig.start(SCRIPTS[n]))
        elif op == "advance":
            rig.clock.advance(ms=n)
        elif calls:
            call = calls[n % len(calls)]
            if op == "step":
                call.step()
            else:
                call.stop(asyncio.CancelledError() if op == "cancel" else None)
        calls = [call for call in calls if not call.done]
        check(calls)
    for n, call in enumerate(calls):
        if n % 2:
            call.finish()
        else:
            call.stop(asyncio.CancelledError())
    check([])


@settings(max_examples=400, deadline=None)
@given(
    alias=st.sampled_from(["alpha-b", "alpha"]), tripped=st.booleans(),
    ops=st.lists(OPS, max_size=60),
)  # fmt: skip
def test_t_brk_01_no_interleaving_of_calls_leaves_a_probe_out(
    tmp_path_factory: pytest.TempPathFactory, alias: str, tripped: bool, ops: list[tuple[str, int]]
) -> None:
    """Once every call has ended, no place is held and the next call is served (after the cooldown
    of a breaker they opened), on one deployment and with failover between two."""
    rig = Rig(_shared(tmp_path_factory), alias)
    if tripped:
        half_open(rig)

    def held_only_by_a_running_call(running: list[Call]) -> None:
        for target in rig.targets:
            assert target.shared.health._probe is None or running

    play(rig, ops, held_only_by_a_running_call)
    assert_no_probe_is_out(rig)


_made: list[Settings] = []


def _shared(factory: pytest.TempPathFactory) -> Settings:
    if not _made:
        _made.append(make_settings(Path(factory.mktemp("shared"))))
    return _made[0]
