"""Stateful property test near int64 (T-INT-06, M-21, M-22): random holds, settles (also late),
releases, sweeps, grants and cap changes with amounts up to 2^63, against a model that counts with
unbounded integers and is written from ledger-state-machine.md, not from the SQL.

After every step, on both backends: what is stored is what the model says, every stored sum is an
integer within int64, `held` is exactly the sum of the pending holds, spent and overrun never go
down, a full period admits nothing, and I1 holds on the budgets the step normalised.
"""

import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

import pytest
from hypothesis import HealthCheck, event, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from spendgate.ledger.port import Held
from tests.contract.rig import (
    LEASE_MS,
    POSTGRES_HOOK_READY,
    SECOND,
    T0,
    Rig,
    workdir_location,
)
from tests.contract.test_ledger_int64 import all_integers

TOP = 2**63 - 1
NAMES = ("org", "user")
AMOUNTS = st.one_of(
    st.integers(0, 1000),
    st.sampled_from([TOP, TOP - 1, TOP - 1000, TOP // 2, TOP // 2 + 1, TOP // 3, 0, 1]),
    st.integers(0, TOP),
)
HOLDS = st.one_of(AMOUNTS, st.sampled_from([TOP + 1, 2**64, 10**30]))
PROFILE = settings(
    max_examples=300,
    stateful_step_count=30,
    deadline=None,
    suppress_health_check=list(HealthCheck),
    database=None,
)


@dataclass
class Budget:
    cap: int
    strict: bool
    grants: list[tuple[int, int, int]] = field(default_factory=list)
    spent: int = 0  # unbounded: what was really charged
    overrun: int = 0
    excess: int = 0
    calls: int = 0
    review: bool = False

    def total_cap(self, now: int) -> int:
        return self.cap + sum(a for a, start, end in self.grants if start <= now < end)

    def fits(self, now: int) -> bool:
        """The effective cap stays within int64 at every instant at which it can change."""
        instants = [now, *(max(start, now) for _, start, _ in self.grants)]
        return all(self.total_cap(t) <= TOP for t in instants)


@dataclass
class Reservation:
    held: int
    lease: int
    state: str = "pending"
    late: bool = False
    flagged: bool = False  # its calls row is marked for review
    full: bool = False  # its settlement passed int64


class Model:
    def __init__(self) -> None:
        self.budgets = {"org": Budget(TOP, strict=False), "user": Budget(TOP // 2, strict=True)}
        self.reservations: dict[str, Reservation] = {}

    def held(self) -> int:
        return sum(r.held for r in self.reservations.values() if r.state == "pending")

    def needed(self, b: Budget, now: int) -> int:
        stored = min(b.spent, TOP) + self.held() - min(b.overrun, TOP)
        return max(0, stored - min(b.total_cap(now), TOP))

    def hold(self, rid: str, worst: int, now: int) -> bool:
        fits = True
        for b in self.budgets.values():
            b.excess = max(b.excess, self.needed(b, now))
            used = b.spent + self.held()
            if b.review or used + worst > min(b.total_cap(now), TOP) or used >= TOP:
                fits = False
        if fits:
            self.reservations[rid] = Reservation(worst, now + LEASE_MS)
        return fits

    def book(self, res: Reservation, amount: int, over: int, now: int) -> None:
        """`amount` enters spent; `res` no longer holds. Judged by the exact sum."""
        for b in self.budgets.values():
            full = min(b.spent, TOP) + amount > TOP
            b.spent += amount
            b.overrun += over
            res.flagged |= full
            if (over or full) and b.strict and b.spent + self.held() > min(b.total_cap(now), TOP):
                b.review = True

    def settle(self, rid: str, charge: int, now: int) -> None:
        res = self.reservations[rid]
        over = max(0, charge - res.held)
        if res.state == "pending":
            res.state = "settled"
            self.book(res, charge, over, now)
            res.full = res.flagged
            for b in self.budgets.values():
                b.calls += 1
        elif res.state == "expired" and not res.late:
            res.late = True
            before, res.flagged = res.flagged, False
            if over:
                self.book(res, over, over, now)
            res.full = res.flagged
            res.flagged |= before  # a flag the sweeper set stays

    def release(self, rid: str) -> None:
        if self.reservations[rid].state == "pending":
            self.reservations[rid].state = "released"

    def sweep(self, now: int) -> list[str]:
        due = [r for r, x in self.reservations.items() if x.state == "pending" and x.lease < now]
        for rid in sorted(due, key=lambda r: (self.reservations[r].lease, r)):
            res = self.reservations[rid]
            res.state = "expired"
            self.book(res, res.held, 0, now)
            for b in self.budgets.values():
                b.calls += 1
        for b in self.budgets.values():
            if any(end <= now for _, _, end in b.grants):
                b.excess = max(b.excess, self.needed(b, now))
        return sorted(due)


class Int64Machine(RuleBasedStateMachine):
    kind: ClassVar[str] = "sqlite"

    def __init__(self) -> None:
        super().__init__()
        self.dir = tempfile.TemporaryDirectory(prefix="spendgate-int64-")
        counter = iter(range(10**9))
        self.rig = Rig(
            self.kind,
            workdir_location(self.kind, Path(self.dir.name)),
            lambda: f"id{next(counter):09d}",
            synchronous="OFF",
        )
        self.w = self.rig.world("1", org_cap="1")
        self.ids = {"user": self.w.budget, "org": self.w.extra[0]}
        self.model = Model()
        for name, b in self.model.budgets.items():
            self.update(name, cap_nano=b.cap, strict_overrun=b.strict)
        self.now, self.count = T0, 0
        self.known: list[str] = []
        self.floor = {name: (0, 0) for name in NAMES}

    def update(self, name: str, **changes: int) -> None:
        ledger = self.rig.ledger
        self.rig.run(
            ledger.update_budget(self.ids[name].id, actor="p", now=T0, **changes)  # type: ignore[arg-type]
        )

    def teardown(self) -> None:
        self.rig.close()
        self.dir.cleanup()

    @invariant()
    def stored_is_what_the_model_says(self) -> None:
        assert all_integers(self.rig)  # read raw: the ledger would show a float as TOP
        held = self.model.held()
        for name in NAMES:
            b = self.model.budgets[name]
            t = self.rig.totals(self.w, self.now, budget=self.ids[name])
            stored = (t.spent_nano, t.overrun_nano, t.excess_nano, t.calls)
            assert all(0 <= v <= TOP for v in (*stored, t.held_nano))
            assert t.held_nano == held, name
            assert stored == (min(b.spent, TOP), min(b.overrun, TOP), b.excess, b.calls), name
            assert (t.review_required_at is not None) == b.review, name
            assert t.effective_cap_nano == min(b.total_cap(self.now), TOP)
            assert self.floor[name] <= (t.spent_nano, t.overrun_nano)
            self.floor[name] = (t.spent_nano, t.overrun_nano)

    def holds_i1(self, *names: str) -> None:
        for name in names:
            t = self.rig.totals(self.w, self.now, budget=self.ids[name])
            room = t.effective_cap_nano + t.overrun_nano + t.excess_nano
            assert t.spent_nano + t.held_nano <= room, name

    @rule(ms=st.integers(1, 40_000))
    def tick(self, ms: int) -> None:
        self.now += ms

    @rule(worst=HOLDS)
    def hold(self, worst: int) -> None:
        self.do_hold(worst)

    @rule(worst=st.integers(0, 1000))
    def small_hold(self, worst: int) -> None:
        self.do_hold(worst)

    def do_hold(self, worst: int) -> None:
        rid = f"r{self.count:04d}"
        self.count += 1
        full = any(b.spent >= TOP for b in self.model.budgets.values())
        got = isinstance(self.rig.hold_nano(self.w, rid, worst, self.now), Held)
        assert got == self.model.hold(rid, worst, self.now)
        assert not (got and full)
        event(f"hold admitted={got} full={full}")
        if got:
            self.known.append(rid)
        self.holds_i1(*NAMES)

    @precondition(lambda self: bool(self.known))
    @rule(data=st.data(), charge=AMOUNTS)
    def settle(self, data: st.DataObject, charge: int) -> None:
        self.do_settle(data.draw(st.sampled_from(self.known)), charge)

    def do_settle(self, rid: str, charge: int) -> None:
        before = self.model.reservations[rid].state
        done = self.rig.settle_nano(rid, charge, self.now)
        self.model.settle(rid, charge, self.now)
        res = self.model.reservations[rid]
        if done.applied:
            assert done.full == res.full
            event(f"settle from={before} full={done.full}")
            self.check_flag(rid)

    # The rules below are plain combinations of those above: without them a random walk seldom
    # gets a hold to expire, be settled late and meet a period that is nearly full.

    @rule(data=st.data(), short=st.integers(0, 1000))
    def settle_near_the_top(self, data: st.DataObject, short: int) -> None:
        self.do_hold(1000)
        if self.known:
            rid = data.draw(st.sampled_from(self.known))
            self.do_settle(rid, TOP - short)

    @rule(worst=st.integers(0, 1000), charge=AMOUNTS, late=st.booleans())
    def expire(self, worst: int, charge: int, late: bool) -> None:
        self.do_hold(worst)
        self.now += LEASE_MS + 1
        self.sweep()
        if late and self.known:
            self.do_settle(self.known[-1], charge)

    @rule(name=st.sampled_from(NAMES))
    def reopen(self, name: str) -> None:
        self.ack(name)
        b = self.model.budgets[name]
        self.change_cap(name, TOP - sum(a for a, _, _ in b.grants))

    def check_flag(self, rid: str) -> None:
        (call,) = self.rig.run(self.rig.ledger.get_calls(rid))
        assert (call.review_required_at is not None) == self.model.reservations[rid].flagged

    @precondition(lambda self: bool(self.known))
    @rule(data=st.data())
    def release(self, data: st.DataObject) -> None:
        rid = data.draw(st.sampled_from(self.known))
        self.rig.release(rid, self.now)
        self.model.release(rid)

    @rule()
    def sweep(self) -> None:
        done = self.rig.run(self.rig.ledger.sweep_expired(self.now))
        due = self.model.sweep(self.now)
        assert (sorted(done.expired), done.failed) == (due, ())
        assert sorted(done.full) == [r for r in due if self.model.reservations[r].flagged]
        for rid in due:
            self.check_flag(rid)
        event(f"sweep expired={min(len(due), 3)}")

    @rule(name=st.sampled_from(NAMES), cap=HOLDS)
    def set_cap(self, name: str, cap: int) -> None:
        self.change_cap(name, cap)

    def change_cap(self, name: str, cap: int) -> None:
        if cap < 0:  # grants that together pass int64 but never overlap
            return
        b = self.model.budgets[name]
        old, b.cap = b.cap, cap
        allowed = cap <= TOP and (cap <= old or b.fits(self.now))
        change = self.rig.ledger.update_budget(
            self.ids[name].id, actor="p", now=self.now, cap_nano=cap
        )
        if allowed:
            self.rig.run(change)
            b.excess = self.model.needed(b, self.now)
            self.holds_i1(name)
        else:
            b.cap = old
            with pytest.raises(ValueError, match="at most"):
                self.rig.run(change)
        event(f"cap allowed={allowed}")

    @rule(
        name=st.sampled_from(NAMES),
        amount=st.one_of(st.integers(1, 1000), st.integers(1, TOP), st.just(TOP + 1)),
        start=st.integers(-60, 60),
        seconds=st.integers(1, 120),
    )
    def grant(self, name: str, amount: int, start: int, seconds: int) -> None:
        b = self.model.budgets[name]
        begin = self.now + start * SECOND
        window = (amount, begin, begin + seconds * SECOND)
        b.grants.append(window)
        make = self.rig.ledger.create_grant(
            self.ids[name].id, amount_nano=amount, valid_from=window[1], valid_until=window[2],
            actor="p", reason="p", now=self.now,
        )  # fmt: skip
        allowed = amount <= TOP and b.fits(self.now)
        if allowed:
            self.rig.run(make)
            b.excess = self.model.needed(b, self.now)
            self.holds_i1(name)
        else:
            b.grants.pop()
            with pytest.raises(ValueError, match="at most"):
                self.rig.run(make)
        event(f"grant allowed={allowed}")

    @rule(name=st.sampled_from(NAMES))
    def ack(self, name: str) -> None:
        ledger = self.rig.ledger
        self.rig.run(ledger.ack_overrun(self.ids[name].id, actor="p", reason="p", now=self.now))
        self.model.budgets[name].review = False


class PostgresInt64Machine(Int64Machine):
    kind: ClassVar[str] = "postgres"


TestSqliteInt64Stateful = Int64Machine.TestCase
TestSqliteInt64Stateful.settings = PROFILE

TestPostgresInt64Stateful = pytest.mark.postgres(
    pytest.mark.usefixtures("postgres_url")(
        pytest.mark.skipif(not POSTGRES_HOOK_READY, reason="Postgres hook not filled in")(
            PostgresInt64Machine.TestCase
        )
    )
)
TestPostgresInt64Stateful.settings = settings(
    PROFILE, max_examples=int(os.environ.get("SPENDGATE_PG_STATEFUL_EXAMPLES", "100"))
)
