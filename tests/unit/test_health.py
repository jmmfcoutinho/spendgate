"""Deployment health: cooldown and circuit breaker transitions on a fake clock and seeded RNG."""

import itertools
import random
from collections.abc import Callable

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from spendgate.core.health import DeploymentHealth, Draw, HealthConfig, HealthState, Permit

SHORT = HealthConfig().throttle_max_ms  # the default draw takes the longest short cooldown


def seeded(seed: int) -> Draw:
    return random.Random(seed).randint  # noqa: S311 - cooldown jitter, not a secret


# Each result comes from a call of its own, admitted since the latest trip.
def succeeded(health: DeploymentHealth, now: int, started: int | None = None) -> bool:
    return health.record_success(Permit(health), now, started)


def failed(health: DeploymentHealth, now: int) -> bool:
    return health.record_failure(Permit(health), now)


def throttled(health: DeploymentHealth, now: int, retry_after_ms: int | None = None) -> int:
    return health.record_throttled(Permit(health), now, retry_after_ms)


def _tripped(now: int = 0, config: HealthConfig | None = None) -> DeploymentHealth:
    health = DeploymentHealth(config)
    for _ in range(5):
        failed(health, now)
    return health


def _counted(health: DeploymentHealth) -> list[tuple[int, bool]]:
    return [(r.at, r.ok) for r in health._results if r.counted]


def _state(health: DeploymentHealth) -> HealthState:
    return health.state  # a call hides earlier `is` narrowing from mypy


def test_stays_closed_below_minimum_requests() -> None:
    health = DeploymentHealth()
    for _ in range(4):
        failed(health, 0)
    assert health.state is HealthState.CLOSED
    assert health.allow(0)


def test_opens_at_failure_threshold_over_minimum_requests() -> None:
    health = DeploymentHealth()
    for _ in range(3):
        succeeded(health, 0)
    failed(health, 0)
    assert _state(health) is HealthState.CLOSED  # 1 of 4, and under the minimum
    failed(health, 0)  # 2 of 5 = 40 %
    assert _state(health) is HealthState.CLOSED
    failed(health, 0)  # 3 of 6 = 50 %
    assert _state(health) is HealthState.OPEN


def test_failures_outside_the_window_are_forgotten() -> None:
    health = DeploymentHealth()
    for _ in range(4):
        failed(health, 0)
    failed(health, 100_000)  # the first four aged out of the 60 s window
    assert health.state is HealthState.CLOSED


def test_open_blocks_until_cooldown_then_leaves_on_time() -> None:
    health = _tripped(10_000)
    assert not health.allow(14_999)
    assert health.retry_after(12_000) == 3_000
    assert health.allow(15_000)
    assert health.state is HealthState.HALF_OPEN
    assert health.retry_after(15_000) == 0


def test_half_open_allows_exactly_one_probe() -> None:
    health = _tripped()
    assert health.allow(5_000)
    assert not health.allow(5_000)
    assert not health.allow(6_000)


def test_probe_success_closes_with_fresh_history() -> None:
    health = _tripped()
    assert health.allow(5_000)
    succeeded(health, 5_100)
    assert health.state is HealthState.CLOSED
    assert health.allow(5_100)
    failed(health, 5_200)  # one failure must not re-trip: history was cleared
    assert health.state is HealthState.CLOSED


def test_probe_failure_reopens_for_a_full_cooldown() -> None:
    health = _tripped()
    probe = health.allow(5_000)
    assert probe is not None and health.record_failure(probe, 5_500)
    assert health.state is HealthState.OPEN
    assert not health.allow(10_400)
    assert health.allow(10_500)


def test_throttle_without_retry_after_cools_at_once_for_the_short_interval() -> None:
    health = DeploymentHealth()
    assert throttled(health, 0) == SHORT == 500
    assert health.state is HealthState.OPEN
    assert health.retry_after(0) == 500  # not the 5 s breaker cooldown


def test_throttle_without_retry_after_is_a_seeded_jittered_draw() -> None:
    config = HealthConfig()
    first = throttled(DeploymentHealth(config, seeded(36)), 0)
    shared = seeded(36)
    spread = [throttled(DeploymentHealth(config, shared), 0) for _ in range(20)]
    assert first == spread[0]  # one seed, one schedule: reproducible
    assert all(config.throttle_min_ms <= ms <= config.throttle_max_ms for ms in spread)
    assert len(set(spread)) > 1  # deployments of one model do not all come back at once


def test_throttle_honours_longer_retry_after() -> None:
    health = DeploymentHealth()
    assert throttled(health, 0, retry_after_ms=30_000) == 30_000
    assert not health.allow(29_000)
    assert health.allow(30_000)


def test_retry_after_below_the_breaker_cooldown_is_honoured_as_given() -> None:
    health = DeploymentHealth()
    throttled(health, 0, retry_after_ms=1_000)
    assert health.retry_after(0) == 1_000  # the 5 s breaker cooldown is no floor for a 429


def test_retry_after_zero_still_cools_for_the_short_interval() -> None:
    health = DeploymentHealth(draw=lambda low, high: low)
    assert throttled(health, 0, retry_after_ms=0) == 250


def test_a_busy_cooldown_ends_closed_without_a_probe() -> None:
    health = DeploymentHealth()
    throttled(health, 0)
    assert not health.allow(499)
    assert health.allow(500) and health.allow(500)  # everyone, not one probe: it was only busy
    assert _state(health) is HealthState.CLOSED


def test_a_throttle_during_a_breaker_open_still_ends_in_one_probe() -> None:
    health = _tripped()
    throttled(health, 1_000, retry_after_ms=10_000)
    assert health.allow(11_000) and not health.allow(11_000)
    assert _state(health) is HealthState.HALF_OPEN


def test_retry_after_is_capped() -> None:
    health = DeploymentHealth()
    assert throttled(health, 0, retry_after_ms=86_400_000) == 300_000
    assert health.retry_after(0) == 300_000


def test_throttle_while_open_extends_but_never_shortens() -> None:
    health = DeploymentHealth()
    throttled(health, 0, retry_after_ms=20_000)
    throttled(health, 1_000)  # would end at 1_500, earlier than 20_000
    assert health.retry_after(1_000) == 19_000
    throttled(health, 2_000, retry_after_ms=60_000)
    assert health.retry_after(2_000) == 60_000


def test_throttled_probe_reopens_honouring_retry_after() -> None:
    health = _tripped()
    assert health.allow(5_000)
    throttled(health, 5_000, retry_after_ms=12_000)
    assert health.state is HealthState.OPEN
    assert health.retry_after(5_000) == 12_000


def test_results_while_open_are_ignored() -> None:
    health = _tripped()
    assert not succeeded(health, 1_000)
    assert not failed(health, 1_000)
    assert health.state is HealthState.OPEN
    assert health.retry_after(1_000) == 4_000


@settings(max_examples=500, deadline=None)
@given(gaps=st.lists(st.integers(0, 2_000), max_size=40))
def test_half_open_admits_one_probe_per_cooldown_while_none_answers(gaps: list[int]) -> None:
    health = _tripped()
    now, granted = 5_000, list[int]()
    for gap in gaps:
        now += gap
        if health.allow(now) is not None:
            granted.append(now)
    assert all(b - a >= 5_000 for a, b in itertools.pairwise(granted))


def test_a_probe_that_ends_without_a_word_gives_its_place_back() -> None:
    health = _tripped()
    probe = health.allow(5_000)
    assert probe is not None and health.allow(5_000) is None
    with probe:
        pass  # refused before it was sent, cancelled, raised: nothing was told
    assert health.allow(5_000) is not None  # at once, for the next caller
    assert _state(health) is HealthState.HALF_OPEN  # and no verdict was made up


def test_a_probe_whose_attempt_raises_gives_its_place_back() -> None:
    health = _tripped()
    probe = health.allow(5_000)
    assert probe is not None
    with pytest.raises(KeyboardInterrupt), probe:
        raise KeyboardInterrupt  # not even an `Exception`
    assert health.allow(5_000) is not None


def test_only_the_probe_that_holds_the_place_gives_it_back() -> None:
    health = _tripped()
    first = health.allow(5_000)
    assert first is not None
    with first:
        pass
    second = health.allow(5_000)
    assert second is not None
    health.leave(first)  # leaving again takes nothing from the second probe
    assert health.allow(5_000) is None


def test_a_probe_that_never_ends_cannot_keep_everyone_else_out() -> None:
    """The backstop for a path nobody thought of: one more call each cooldown, beside it."""
    health = _tripped()
    assert health.allow(5_000) is not None  # and it never leaves
    assert health.allow(9_999) is None
    beside = health.allow(10_000)
    assert beside is not None and health.allow(10_000) is None and health.allow(14_999) is None
    assert health.record_success(beside, 10_100)
    assert _state(health) is HealthState.CLOSED


def test_a_failure_beside_a_slow_probe_does_not_reopen_before_the_share_says_so() -> None:
    """A slow, healthy probe must not lose its answer to one failing call sent meanwhile."""
    health = _tripped()
    slow = health.allow(5_000)
    assert slow is not None
    for now in (10_000, 15_000, 20_000, 25_000):
        beside = health.allow(now)
        assert beside is not None and health.record_failure(beside, now)
        assert _state(health) is HealthState.HALF_OPEN
    assert health.record_success(slow, 29_000)
    assert _state(health) is HealthState.CLOSED


def test_failures_beside_a_hung_probe_reopen_at_the_usual_share() -> None:
    health = _tripped()
    assert health.allow(5_000) is not None  # hangs
    for now in (10_000, 15_000, 20_000, 25_000, 30_000):
        beside = health.allow(now)
        assert beside is not None
        health.record_failure(beside, now)
    assert _state(health) is HealthState.OPEN
    probe = health.allow(35_000)  # a new half-open has a probe of its own
    assert probe is not None and health.record_failure(probe, 35_100)
    assert _state(health) is HealthState.OPEN


def test_a_clock_set_back_does_not_lengthen_the_backstop() -> None:
    health = _tripped()
    assert health.allow(5_000)
    assert health.allow(4_999)


def test_a_clock_set_back_while_open_costs_one_longest_cooldown_at_most() -> None:
    longest, hour = HealthConfig().max_cooldown_ms, 3_600_000
    health = _tripped(hour * 2)
    assert health.retry_after(hour) == longest
    assert health.allow(hour) is None
    assert health.allow(hour + longest) is not None


def test_a_streams_head_closes_the_breaker_and_its_cut_is_the_same_result() -> None:
    health = _tripped()
    probe = health.allow(5_000)
    assert probe is not None and health.record_success(probe, 5_100, 5_000)
    assert _state(health) is HealthState.CLOSED
    assert health.record_failure(probe, 9_000)
    assert _counted(health) == [(9_000, False)]  # its success is gone, its failure is of now


def test_one_attempt_is_one_result() -> None:
    health = DeploymentHealth()
    streams = [health.allow(0) for _ in range(5)]
    for permit in streams:
        assert permit is not None and health.record_success(permit, 0)
        assert not health.record_success(permit, 0)
    for permit in streams[:2]:
        assert permit is not None and health.record_failure(permit, 1)
        assert not health.record_failure(permit, 1)
    assert _counted(health) == [(0, True)] * 3 + [(1, False)] * 2
    assert _state(health) is HealthState.CLOSED  # 2 of 5; two more entries would be 2 of 7
    assert streams[2] is not None and health.record_failure(streams[2], 2)  # 3 of 5
    assert _state(health) is HealthState.OPEN


def test_a_stream_cut_after_its_head_left_the_window_is_a_failure_of_now() -> None:
    health = DeploymentHealth()
    old = health.allow(0)
    assert old is not None and health.record_success(old, 0)
    for _ in range(4):
        failed(health, 100_000)
    assert health.record_failure(old, 100_000)  # the fifth of five: its success had aged out
    assert _state(health) is HealthState.OPEN


def test_an_answer_without_an_end_is_one_result_that_ages_out() -> None:
    """Nothing is counted in flight, so a stream nobody reads, ends or closes leaves nothing."""
    health, window = DeploymentHealth(), HealthConfig().window_ms
    for _ in range(1_000):
        lost = health.allow(0)
        assert lost is not None
        with lost:
            health.record_success(lost, 0)  # a head, and then never a word again
    for _ in range(5):
        failed(health, window)  # the lost streams are out of the window: five of five
    assert _state(health) is HealthState.OPEN
    assert len(health._results) == 0 and health._probe is None


def test_closing_forgets_the_failures_met_while_half_open() -> None:
    health = _tripped()
    slow = health.allow(5_000)
    for now in (10_000, 15_000, 20_000, 25_000):
        beside = health.allow(now)
        assert beside is not None and health.record_failure(beside, now)
    assert slow is not None and health.record_success(slow, 26_000)
    for _ in range(3):
        failed(health, 27_000)  # 3 of 4 since it closed, 7 of 8 with those before
    assert _state(health) is HealthState.CLOSED


def test_a_cut_is_judged_by_the_window_of_now() -> None:
    health = DeploymentHealth()
    for _ in range(4):
        failed(health, 0)
    stream = health.allow(59_000)
    assert stream is not None and health.record_success(stream, 59_000)
    assert health.record_failure(stream, 100_000)  # its head is inside the window, the four are not
    assert _state(health) is HealthState.CLOSED


def test_an_answer_from_before_the_trip_can_still_be_taken_back() -> None:
    health = DeploymentHealth()
    late = health.allow(0)
    for _ in range(5):
        failed(health, 0)
    assert health.allow(5_000) is not None
    assert late is not None and health.record_success(late, 5_100)  # a head: it closes
    assert health.record_failure(late, 5_200)  # and was cut
    assert _counted(health) == [(5_200, False)]


def test_a_failure_from_before_the_trip_says_nothing_while_half_open() -> None:
    health = DeploymentHealth()
    before = [health.allow(0) for _ in range(11)]
    for _ in range(5):
        failed(health, 0)
    assert health.allow(5_000) is not None  # the probe
    for permit in before[:10]:
        assert permit is not None and not health.record_failure(permit, 5_100)
    assert _state(health) is HealthState.HALF_OPEN and health.allow(5_100) is None
    late = before[10]
    assert late is not None and health.record_success(late, 5_200)  # an answer is news about now
    assert _state(health) is HealthState.CLOSED


def test_a_failure_from_before_the_trip_counts_once_the_breaker_has_closed() -> None:
    """A provider that still fails those calls is failing now; buffered calls and streams alike."""
    health = DeploymentHealth()
    calls = [health.allow(0) for _ in range(2)]
    streams = [health.allow(0) for _ in range(2)]
    for permit in streams:
        assert permit is not None and health.record_success(permit, 0)
    for _ in range(5):
        failed(health, 0)
    probe = health.allow(5_000)
    assert probe is not None and health.record_success(probe, 5_100)
    for n, permit in enumerate([*calls, *streams]):
        assert _state(health) is HealthState.CLOSED
        assert permit is not None and health.record_failure(permit, 6_000 + n)
        assert not health.record_failure(permit, 6_000 + n)  # once
    assert _state(health) is HealthState.OPEN  # 4 of 5


def test_a_stream_from_before_the_trip_cannot_fail_a_half_open_breaker() -> None:
    health = DeploymentHealth()
    stream = health.allow(0)
    assert stream is not None and health.record_success(stream, 0)
    for _ in range(5):
        failed(health, 0)
    assert health.allow(5_000) is not None
    assert not health.record_failure(stream, 5_100)
    assert _state(health) is HealthState.HALF_OPEN


@pytest.mark.parametrize("cut_s", [10, 20, 31, 40, 55, 120])
def test_t_brk_06_a_provider_that_cuts_every_stream_opens_the_breaker(cut_s: int) -> None:
    """However long after its head: the failure is dated when it happens, or a stream cut 40 s
    after its head would be good for 40 of the window's 60 s and bad for 20."""
    health = DeploymentHealth()
    ends: dict[int, list[Permit]] = {}
    refused = 0
    for second in range(600):
        for permit in ends.pop(second, []):
            health.record_failure(permit, second * 1_000)
        for n in range(5):
            at = second * 1_000 + n * 200
            admitted = health.allow(at)
            if admitted is None:
                refused += 1
                continue
            with admitted:
                health.record_success(admitted, at, at)
            ends.setdefault(second + cut_s, []).append(admitted)
    assert refused >= 0.1 * 3_000


@pytest.mark.parametrize("cut_s", [10, 40, 55])
def test_t_brk_06_a_tenth_of_streams_cut_does_not_open_it(cut_s: int) -> None:
    health = DeploymentHealth()
    ends: dict[int, list[Permit]] = {}
    for second in range(600):
        for permit in ends.pop(second, []):
            health.record_failure(permit, second * 1_000)
        for n in range(5):
            at = second * 1_000 + n * 200
            admitted = health.allow(at)
            assert admitted is not None
            health.record_success(admitted, at, at)
            if (second * 5 + n) % 10 == 0:
                ends.setdefault(second + cut_s, []).append(admitted)


def test_the_window_forgets_old_results_while_nothing_fails() -> None:
    """Pruned as they are added, not only when a failure asks: success alone must not pile up."""
    health, window = DeploymentHealth(), HealthConfig().window_ms
    for now in range(0, 20 * window, 600):
        succeeded(health, now)
    assert len(health._results) <= window // 600


def test_a_throttled_attempt_has_had_its_word() -> None:
    health = DeploymentHealth()
    permit = health.allow(0)
    assert permit is not None
    assert health.record_throttled(permit, 0) == SHORT
    assert not health.record_failure(permit, 1_000) and not health.record_success(permit, 1_000)


STEPS = st.one_of(
    st.tuples(st.sampled_from(["ask", "ask", "good", "good", "bad", "busy", "leave"]),
              st.integers(0, 30)),
    st.tuples(st.just("wait"), st.sampled_from([1, 400, 5_000, 20_000, 59_999, 60_000])),
    st.tuples(st.just("back"), st.sampled_from([1, 5_000, 70_000])),
)  # fmt: skip


@settings(max_examples=1_000, deadline=None)
@given(steps=st.lists(STEPS, max_size=120))
def test_the_running_counts_are_the_counts_of_the_window(steps: list[tuple[str, int]]) -> None:
    """Kept as results come and go, so that a failure does not read the whole window."""
    health, now = DeploymentHealth(), 1_000_000
    permits: list[Permit] = []
    for step, n in steps:
        if step == "wait":
            now += n
        elif step == "back":
            now -= n
        elif step == "ask":
            permit = health.allow(now)
            permits += [permit] if permit is not None else []
        elif permits:
            permit = permits[n % len(permits)]
            if step == "good":
                health.record_success(permit, now)
            elif step == "bad":
                health.record_failure(permit, now)
            elif step == "busy":
                health.record_throttled(permit, now)
            else:
                health.leave(permit)
        kept = [ok for _, ok in _counted(health)]
        assert (health._good, health._bad) == (kept.count(True), kept.count(False))


# --- the place beside a probe that has not ended --------------------------------------------------


def test_t_brk_07_a_call_beside_the_probe_that_sends_nothing_gives_its_place_back() -> None:
    health = _tripped()
    assert health.allow(5_000)  # the probe, slow
    for _ in range(100):
        free = health.allow(10_000)
        assert free is not None
        with free:
            pass  # refused before it was sent
    used = health.allow(10_000)
    assert used is not None
    with used:
        used.sent = True  # and cancelled after it was: charged, and it did use the place
    assert health.allow(10_000) is None and health.allow(14_999) is None
    assert health.allow(15_000) is not None


def test_t_brk_07_a_call_gives_back_only_the_place_it_took() -> None:
    health = _tripped()
    assert health.allow(5_000)
    hung = health.allow(10_000)  # still readying its credentials a cooldown later
    later = health.allow(15_000)
    assert hung is not None and later is not None
    health.leave(hung)
    assert health.allow(15_000) is None  # the place is `later`'s
    later.sent = True
    health.leave(later)
    health.leave(hung)
    health.leave(later)
    assert health.allow(19_999) is None and health.allow(20_000) is not None


PLACES = st.one_of(
    st.tuples(st.sampled_from(["ask", "ask", "ask", "send", "leave", "leave"]), st.integers(0, 9)),
    st.tuples(st.just("wait"), st.sampled_from([1, 700, 2_500, 4_999, 5_000, 9_000])),
)


@settings(max_examples=1_000, deadline=None)
@given(ops=st.lists(PLACES, max_size=80))
def test_t_brk_07_places_beside_a_hung_probe_in_any_interleaving(
    ops: list[tuple[str, int]],
) -> None:
    """At most one place is *used* each cooldown, and calls that sent nothing use up none."""
    health, now = _tripped(), 5_000
    assert health.allow(now) is not None  # the probe: never ends
    running: list[tuple[int, Permit]] = []
    used, taken = [now], [now]  # places of calls that were sent; of calls sent or still running
    for op, n in ops:
        if op == "wait":
            now += n
        elif op == "ask":
            permit = health.allow(now)
            if permit is not None:
                assert now - max(used) >= 5_000  # never two sent calls within a cooldown
                running.append((now, permit))
            else:
                taken = [*used, *(at for at, _ in running)]
                assert now - max(taken) < 5_000  # refused only while a place is really taken
        elif running:
            at, permit = running[n % len(running)]
            if op == "send":
                if not permit.sent:
                    permit.sent = True
                    used.append(at)
            else:
                running.remove((at, permit))
                with permit:
                    pass
    for _, permit in running:
        health.leave(permit)
    assert health.allow(now + 5_000) is not None


def test_a_429_to_a_call_from_before_the_trip_still_counts() -> None:
    """What it asks for is about now, whenever the call was admitted."""
    health = DeploymentHealth()
    stale = health.allow(0)
    assert stale is not None
    for _ in range(5):
        failed(health, 0)
    assert health.record_throttled(stale, 1_000, 60_000) == 60_000
    assert health.retry_after(1_000) == 60_000
    half = _tripped()
    late = Permit(half)
    late.epoch -= 1
    assert half.allow(5_000) is not None
    assert half.record_throttled(late, 5_000, 9_000) == 9_000
    assert _state(half) is HealthState.OPEN and half.retry_after(5_000) == 9_000


# --- long streams in flight together with fast failures -------------------------------------------


def _traffic(  # noqa: PLR0913 - a scenario with named knobs
    health: DeploymentHealth, *, seconds: int, per_second: int, stream_s: int,
    bad: Callable[[int], bool], throttle: bool = False, start: int = 0,
) -> float:  # fmt: skip
    """The share of `per_second` long streams a second that is admitted, while for each second
    `bad` names there is one more call that fails at once (or is throttled)."""
    ends: dict[int, list[Permit]] = {}
    served = 0
    for second in range(seconds):
        now = start + second * 1_000
        for ended in ends.pop(second, []):
            health.record_success(ended, now)  # its normal end: nothing new
        if bad(second) and (attack := health.allow(now)) is not None:
            with attack:
                if throttle:
                    health.record_throttled(attack, now)
                else:
                    health.record_failure(attack, now)
        for n in range(per_second):
            at = now + (n + 1) * (900 // per_second)
            permit = health.allow(at)
            if permit is not None:
                served += 1
                with permit:
                    health.record_success(permit, at, at)
                ends.setdefault(second + stream_s, []).append(permit)
    return served / (seconds * per_second)


@pytest.mark.parametrize("stream_s", [1, 6, 30, 300])
def test_t_brk_05_fast_failures_do_not_outweigh_streams_that_are_still_running(
    stream_s: int,
) -> None:
    """A cold start with streams that end long after the failures arrive: the share counts them."""
    health = DeploymentHealth()
    share = _traffic(health, seconds=120, per_second=2, stream_s=stream_s, bad=lambda n: n > 0)
    assert share == 1.0


@pytest.mark.parametrize("stream_s", [1, 6, 30, 300])
@pytest.mark.parametrize("throttle", [False, True])
def test_t_brk_05_a_healthy_streaming_deployment_recovers_from_an_outage(
    stream_s: int, throttle: bool
) -> None:
    health = _tripped()
    share = _traffic(
        health, seconds=120, per_second=3, stream_s=stream_s, throttle=throttle, start=5_000,
        bad=lambda n: n % 20 == 10,
    )  # fmt: skip
    assert share >= 0.95


def test_t_brk_05_a_slow_probe_and_one_failure_repeated_do_not_keep_it_shut() -> None:
    """The place is held by a slow call again and again, and each time something else fails."""
    health, now, served, asked = _tripped(), 5_000, 0, 0
    for _ in range(10):
        slow = health.allow(now)
        for second in range(35):
            now += 1_000
            asked += 1
            permit = health.allow(now)
            if permit is not None:
                with permit:
                    served += health.record_success(permit, now)
            bad = health.allow(now) if second >= 30 else None
            if bad is not None:
                with bad:
                    health.record_failure(bad, now)
        if slow is not None:
            health.leave(slow)
    assert served >= 0.95 * asked


def test_repeated_busy_429s_double_the_short_cooldown_up_to_the_breaker_cooldown() -> None:
    """Each 429 that meets a deployment just back from cooling doubles the draw: no storm."""
    health = DeploymentHealth()
    now, cooled = 0, []
    for _ in range(5):
        cooled.append(throttled(health, now))
        now += cooled[-1]  # back exactly when the cooldown ends, and throttled again
    assert cooled == [500, 1_000, 2_000, 4_000, 5_000]  # capped at cooldown_ms


def test_a_success_resets_the_busy_escalation() -> None:
    health = DeploymentHealth()
    throttled(health, 0)
    assert throttled(health, 500) == 1_000
    assert health.allow(1_500)
    assert succeeded(health, 1_600)
    assert throttled(health, 1_700) == 500


def test_a_429_while_cooling_extends_without_escalating() -> None:
    health = DeploymentHealth()
    throttled(health, 0)
    assert throttled(health, 100) == 500  # in-flight calls answering 429 together
    assert health.retry_after(100) == 500
    assert throttled(health, 600) == 1_000  # one earlier busy cooldown, not two


def test_a_stale_success_never_closes_a_failure_opened_breaker() -> None:
    health = _tripped()
    assert not succeeded(health, 6_000)  # cooldown over, but no probe was handed out
    assert _state(health) is HealthState.OPEN
    assert health.allow(6_000) and not health.allow(6_000)  # the one probe is still owed


def test_a_busy_cooldown_keeps_the_failure_window() -> None:
    """Failures, then a 429, then more failures: the breaker still trips on the share."""
    health = DeploymentHealth()
    for _ in range(4):
        failed(health, 0)
    throttled(health, 100)
    assert failed(health, 700)  # after the busy cooldown: 5 of 5 in the window
    assert _state(health) is HealthState.OPEN and not health.busy
    assert health.retry_after(700) == 5_000


def test_a_success_from_a_call_sent_before_the_throttle_keeps_the_escalation() -> None:
    """A call sent before the provider began throttling says nothing about it having stopped."""
    health = DeploymentHealth()
    throttled(health, 0)
    throttled(health, 500)  # back and throttled again: busy since 500, streak 2
    assert succeeded(health, 1_600, started=400)  # counted for the breaker...
    assert throttled(health, 1_700) == 2_000  # ...but the escalation goes on
    fresh = DeploymentHealth()
    throttled(fresh, 0)
    throttled(fresh, 500)
    assert succeeded(fresh, 1_600, started=1_550)  # sent after the trip: it has stopped
    assert throttled(fresh, 1_700) == 500


def test_escalated_marks_a_busy_cooldown_that_already_doubled() -> None:
    health = DeploymentHealth()
    throttled(health, 0)
    assert health.busy and not health.escalated
    throttled(health, 500)
    assert health.escalated
