"""What the sweeper reads first is only a list: the charge is decided by the row as it is then.

T-LED-04: the due list is read, the owner renews, the sweeper must not charge. The engine's two
transactions are kept apart with a hook between them; on Postgres the same race also runs with the
renewal still uncommitted, so the sweeper's UPDATE waits for it and must read the new lease.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from spendgate.core.outcomes import Outcome, ReservationState
from spendgate.ledger.engine import LedgerEngine
from spendgate.ledger.lease_flow import due_flow
from spendgate.ledger.port import SweepResult
from tests.contract.rig import LEASE_MS, T0, E, Rig, World, attempt
from tests.contract.test_ledger import figures
from tests.contract.test_postgres_repair_race import Race, race

__all__ = ["race"]  # a fixture
LATE = T0 + LEASE_MS + 1


def after_the_due_list(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, do: Callable[[], Awaitable[object]]
) -> None:
    """Run `do` once, after the sweeper read which holds are due and before it expires any."""
    ledger = rig.ledger
    assert isinstance(ledger, LedgerEngine)
    run, armed = ledger._run, [True]

    async def hooked(make_flow: Any, **kw: bool) -> object:  # noqa: ANN401 - a partial, any flow
        result: object = await run(make_flow, **kw)
        if armed[0] and make_flow.func is due_flow:
            armed[0] = False
            assert result, "the hold must be due, or this proves nothing"
            await do()
        return result

    monkeypatch.setattr(ledger, "_run", hooked)


def unchanged(rig: Rig, w: World, now: int) -> None:
    assert figures(rig.totals(w, now)) == (0, E("1"), 0, 0)
    row = rig.run(rig.ledger.get_reservation("A"))
    assert row is not None and row.state is ReservationState.PENDING
    assert rig.run(rig.ledger.get_calls("A")) == ()


@pytest.mark.parametrize("lease", [LEASE_MS, 0], ids=["renewed", "ends-now"])
def test_t_led_04_m33_a_hold_renewed_after_the_due_list_was_read_is_not_charged(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, lease: int
) -> None:
    w = rig.world("20")
    rig.hold_ok(w, "A", "1")

    async def renew() -> None:
        assert await rig.ledger.renew_all("A", {"A"}, LATE, lease) == ("A",)

    after_the_due_list(rig, monkeypatch, renew)
    swept = rig.run(rig.ledger.sweep_expired(LATE))
    assert (swept.expired, swept.failed) == ((), ())
    unchanged(rig, w, LATE)
    assert rig.sweep(LATE + lease) == ()  # the renewed lease counts to its last millisecond
    assert rig.settle("A", "0.40", LATE + lease).applied
    assert figures(rig.totals(w)) == (E("0.40"), 0, 0, 0)


def test_t_led_04_m33_only_the_renewed_hold_is_spared_the_others_are_charged(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = rig.world("20")
    rig.hold_ok(w, "A", "1")
    rig.hold_ok(w, "dead", "2", instance="B")

    async def renew() -> None:
        assert await rig.ledger.renew_all("A", {"A"}, LATE, LEASE_MS) == ("A",)

    after_the_due_list(rig, monkeypatch, renew)
    assert rig.sweep(LATE) == ("dead",)
    assert figures(rig.totals(w, LATE)) == (E("2"), E("1"), 0, 0)


@pytest.mark.parametrize("end", ["settle", "release"])
def test_t_led_04_m05_a_hold_closed_after_the_due_list_was_read_is_not_charged_again(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    w = rig.world("20")
    rig.hold_ok(w, "A", "1")

    async def close() -> None:
        if end == "settle":
            made = (attempt(1, Outcome.OK, E("0.40"), LATE),)
            assert (await rig.ledger.settle("A", E("0.40"), made, LATE)).applied
        else:
            free = (attempt(1, Outcome.THROTTLED, 0, LATE, True),)
            assert (await rig.ledger.release("A", free, LATE)).applied

    after_the_due_list(rig, monkeypatch, close)
    swept = rig.run(rig.ledger.sweep_expired(LATE))
    assert (swept.expired, swept.failed) == ((), ())  # not stopped by the calls row's key either
    assert figures(rig.totals(w)) == (E("0.40") if end == "settle" else 0, 0, 0, 0)
    assert len(rig.run(rig.ledger.get_calls("A"))) == 1


@pytest.mark.postgres
def test_t_led_04_m33_a_sweep_that_waits_for_the_renewal_reads_the_renewed_lease(
    race: Race,
) -> None:
    """The renewal is written but not committed when the sweeper reaches the row: it waits for it
    and, once committed, must judge the new lease and not the one its statement started from."""
    rig = race.rig
    w = rig.world("20")
    rig.hold_ok(w, "A", "1")

    async def go() -> SweepResult:
        race.lock.execute(
            "UPDATE reservations SET lease_expires_at = %s WHERE id = 'A' AND state = 'pending'",
            (LATE + LEASE_MS,),
        )
        sweep = asyncio.ensure_future(race.other.sweep_expired(LATE))
        await asyncio.to_thread(race.waiting, 1)
        race.lock.commit()
        return await sweep

    swept = rig.run(go())
    assert (swept.expired, swept.failed) == ((), ())
    unchanged(rig, w, LATE)
