"""`Leases`: which streams a heartbeat aborts, without a ledger."""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from spendgate.core.failures import StopReason
from spendgate.core.policy import KeyPolicy
from spendgate.pipeline.leases import Leases
from spendgate.pipeline.watch import StreamFacts

LEASE, BEAT = 60_000, 20_000


class FakeWait:
    """A call without an open stream that cannot be cut where it is: it only remembers why."""

    def __init__(self) -> None:
        self.reason: StopReason | None = None

    def abort(self, reason: StopReason) -> None:
        self.reason = self.reason or reason


class FakeStream:
    def __init__(self) -> None:
        self.reasons: list[StopReason] = []

    def abort(self, reason: StopReason) -> None:
        self.reasons.append(reason)

    async def aclose(self) -> None:
        pass


def test_a_renewal_extends_the_lease_of_every_stream_it_returned() -> None:
    leases, a = Leases(LEASE, BEAT), FakeStream()
    leases.track("a", LEASE, FakeWait())
    leases.register("a", a)
    assert not leases.near_expiry("a", 39_999) and leases.near_expiry("a", 40_001)
    leases.renewed(30_000, leases.watched(), frozenset({"a"}))
    assert not leases.near_expiry("a", 69_999) and leases.near_expiry("a", 70_001)
    assert a.reasons == []


def test_a_stream_missing_from_the_renewal_was_expired_by_a_sweeper() -> None:
    leases, a, b = Leases(LEASE, BEAT), FakeStream(), FakeStream()
    for rid, stream in (("a", a), ("b", b)):
        leases.track(rid, LEASE, FakeWait())
        leases.register(rid, stream)
    leases.renewed(1, leases.watched(), frozenset({"a"}))
    assert (a.reasons, b.reasons) == ([], ["lease_lost"])


def test_a_stream_opened_while_the_renewal_ran_is_not_judged_by_it() -> None:
    leases, early, late = Leases(LEASE, BEAT), FakeStream(), FakeStream()
    leases.track("early", LEASE, FakeWait())
    leases.register("early", early)
    watched = leases.watched()  # taken before the renewal starts
    leases.track("late", 5 + LEASE, FakeWait())
    leases.register("late", late)  # its hold may have committed after the statement ran
    leases.renewed(10, watched, frozenset({"early"}))
    assert late.reasons == []


def test_a_failed_renewal_aborts_every_watched_stream_and_closed_ones_are_ignored() -> None:
    leases, a, b = Leases(LEASE, BEAT), FakeStream(), FakeStream()
    for rid, stream in (("a", a), ("b", b)):
        leases.track(rid, LEASE, FakeWait())
        leases.register(rid, stream)
    watched = leases.watched()
    leases.unregister("b")
    leases.failed(watched, frozenset())
    assert (a.reasons, b.reasons) == (["renewal_failed"], [])
    assert leases.open() == [a]


# --- streams still waiting for their provider's head (issue 125) ------------------------------


def test_a_waiting_streams_lease_is_the_one_the_ledger_wrote_and_renewals_extend_it() -> None:
    leases, a = Leases(LEASE, BEAT), FakeStream()
    leases.track("a", 51_000, FakeWait())
    assert not leases.near_expiry("a", 31_000) and leases.near_expiry("a", 31_001)
    leases.renewed(20_000, leases.waiting(), frozenset({"a"}))
    leases.register("a", a)  # opening it neither extends nor forgets the lease
    assert not leases.near_expiry("a", 60_000) and leases.near_expiry("a", 60_001)
    assert a.reasons == []


def test_a_waiting_stream_missing_from_the_renewal_is_aborted_and_stays_so_if_it_opens() -> None:
    leases, a, wait = Leases(LEASE, BEAT), FakeStream(), FakeWait()
    leases.track("a", LEASE, wait)
    leases.renewed(20_000, leases.waiting(), frozenset())
    assert wait.reason is StopReason.LEASE_LOST  # at once, not when the head comes
    leases.renewed(40_000, leases.waiting(), frozenset({"a"}))  # a sweep rolled back
    leases.register("a", a)  # the head came in spite of the abort
    assert a.reasons == ["lease_lost"] and leases.stopping() == {"a"}


def test_a_hold_committed_while_the_renewal_ran_is_not_judged_by_it() -> None:
    leases, a = Leases(LEASE, BEAT), FakeStream()
    named = leases.waiting()  # taken before the renewal starts
    leases.track("a", LEASE, FakeWait())
    leases.renewed(10, named, frozenset())
    leases.failed(frozenset(), named)
    leases.renewed(20, leases.waiting(), frozenset({"a"}))  # not marked unsure: this one counts
    leases.register("a", a)
    assert a.reasons == [] and not leases.near_expiry("a", 40_020)


def test_a_stream_that_opened_while_the_renewal_that_named_it_ran_is_judged_by_it() -> None:
    leases, a = Leases(LEASE, BEAT), FakeStream()
    leases.track("a", LEASE, FakeWait())
    named = leases.waiting()
    leases.register("a", a)
    leases.renewed(10, named, frozenset())
    assert a.reasons == ["lease_lost"]


def test_a_failed_renewal_fixes_a_waiting_streams_lease_until_it_opens() -> None:
    leases, a = Leases(LEASE, BEAT), FakeStream()
    leases.track("a", LEASE, FakeWait())
    leases.failed(leases.watched(), leases.waiting())
    leases.renewed(20_000, leases.waiting(), frozenset({"a"}))
    assert leases.near_expiry("a", 40_001)  # still the hold's own lease
    leases.register("a", a)
    assert a.reasons == []
    leases.renewed(39_000, leases.watched(), frozenset({"a"}))
    assert not leases.near_expiry("a", 79_000)


def test_a_stream_that_was_never_tracked_has_no_lease_and_stops_at_once() -> None:
    leases = Leases(LEASE, BEAT)
    leases.register("a", FakeStream())
    assert leases.near_expiry("a", 0)


def test_a_call_that_ended_before_its_stream_opened_is_forgotten_but_an_open_one_is_not() -> None:
    leases, a = Leases(LEASE, BEAT), FakeStream()
    leases.track("a", LEASE, FakeWait())
    leases.track("b", LEASE, FakeWait())
    leases.renewed(1, leases.waiting(), frozenset({"a"}))  # "b" is doomed
    leases.register("a", a)
    leases.untrack("a")
    leases.untrack("b")
    assert leases.open() == [a] and leases.waiting() == frozenset()
    leases.register("b", FakeStream())
    assert leases.stopping() == frozenset()  # nothing left over from the call that ended


# --- calls nobody can check (M-32) -------------------------------------------------------------

FACTS = StreamFacts(KeyPolicy("key-1", "scope-1"), ("scope-1",), "m", "p", None, route_keys=())


def failing_beats(
    beat_s: int, *, start_s: int = 0, read_at: int | None = None
) -> list[tuple[int, bool]]:
    """(seconds since the hold, stopped?) of each beat of a call whose switches cannot be read."""
    leases, stream = Leases(LEASE, beat_s * 1000), FakeStream()
    leases.track("a", LEASE, FakeWait())  # admitted at 0
    leases.watch("a", FACTS)
    leases.register("a", stream)
    seen: list[tuple[int, bool]] = []
    now = start_s * 1000
    if read_at is not None:
        leases.judge(frozenset({"a"}), (), read_at * 1000 + 5_000, read_at * 1000)
    while not stream.reasons:
        now += beat_s * 1000
        leases.judge(frozenset({"a"}), None, now, now)
        seen.append((now // 1000, bool(stream.reasons)))
    assert stream.reasons == [StopReason.SWITCHES_UNREADABLE]
    return seen


@pytest.mark.parametrize(
    ("beat_s", "stopped_at_s"),
    [(1, 60), (20, 60), (29, 87), (30, 60), (31, 62), (45, 90), (59, 118), (60, 120), (90, 180)],
)
def test_t_kil_11_m32_a_call_ends_a_lease_after_its_last_good_read_and_never_on_one_failure(
    beat_s: int, stopped_at_s: int
) -> None:
    seen = failing_beats(beat_s)
    assert seen[-1] == (stopped_at_s, True) and len(seen) >= 2


def test_t_kil_11_m32_the_lease_counts_from_when_the_last_good_read_began() -> None:
    """It took 5 s: what it saw is as old as its start."""
    assert failing_beats(20, start_s=100, read_at=100)[-1] == (160, True)


def test_t_kil_11_m32_the_holds_own_read_is_the_first_one() -> None:
    """A heartbeat that was stuck: its first two failures come a long time after the hold."""
    assert failing_beats(20, start_s=100) == [(120, False), (140, True)]


def test_t_kil_11_m32_a_read_that_works_forgets_the_failures_before_it() -> None:
    leases, stream, rids = Leases(LEASE, BEAT), FakeStream(), frozenset({"a"})
    leases.track("a", LEASE, FakeWait())
    leases.watch("a", FACTS)
    leases.register("a", stream)
    for n, works in enumerate([False, False, True, False, False, True, False, False], start=1):
        leases.judge(rids, () if works else None, n * BEAT, n * BEAT)
    assert stream.reasons == []


class LedgerModel:
    """One hold as the ledger sees it, the sweeper included."""

    def __init__(self) -> None:
        self.until, self.pending = LEASE, True
        self.in_flight: list[int] = []  # renewals the caller gave up on that may still land

    def renew(self, now: int) -> frozenset[str]:
        if self.pending:
            self.until = now + LEASE
        return frozenset({"a"}) if self.pending else frozenset()

    def sweep(self, now: int) -> None:
        self.pending = self.pending and self.until >= now


OPS = st.sampled_from(["renew", "fails", "reply_lost", "lands", "sweep", "open"])


@given(st.lists(st.tuples(st.integers(0, 25_000), OPS), max_size=25))
@settings(max_examples=1000, deadline=None)
def test_m05_a_stream_never_runs_on_a_lease_the_ledger_does_not_have(
    steps: list[tuple[int, str]],
) -> None:
    """Whatever happens while the head is awaited and after: whenever the stream would read on, or
    would if it opened now, the hold is pending and the ledger's lease lasts at least as long as
    the one counted here (so, at that step, one more beat at least)."""
    leases, stream, ledger = Leases(LEASE, BEAT), FakeStream(), LedgerModel()
    wait = FakeWait()
    leases.track("a", LEASE, wait)
    now, opened = 0, False
    for passed, op in steps:
        now += passed
        watched, waiting = leases.watched(), leases.waiting()
        match op:
            case "renew":
                leases.renewed(now, watched | waiting, ledger.renew(now))
            case "fails":
                if not opened:  # an open stream stops at once, so a late landing cannot hurt it
                    ledger.in_flight.append(now)
                leases.failed(watched, waiting)
            case "reply_lost":
                ledger.renew(now)
                leases.failed(watched, waiting)
            case "lands" if ledger.in_flight and not opened:
                ledger.renew(ledger.in_flight.pop())  # sets the lease back to when it was sent
            case "sweep":
                ledger.sweep(now)
            case "open" if not opened:
                opened = True
                leases.register("a", stream)
        stopped = bool(stream.reasons) or wait.reason is not None
        if not stopped and not leases.near_expiry("a", now):
            assert ledger.pending and ledger.until >= leases._until["a"] >= now + BEAT
