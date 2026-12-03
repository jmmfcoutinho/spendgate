"""Calls and admin writes that need two rules at once: the bound on amounts (M-21, M-22) with the
check of an admin write's key (T-ADM-12), with one-step key changes, and with the cost after a sweep
(M-04). Both ledgers where the rule lives in the ledger."""

import asyncio
import sqlite3
from pathlib import Path

import pytest

from spendgate.core.money import Money
from spendgate.ledger.admin_port import AuditRow
from spendgate.ledger.key_types import KeySpec
from spendgate.ledger.port import BudgetTotals
from tests.fakes import FakeUpstream, Script
from tests.integration.admin_key_rig import Lab, lab_test
from tests.integration.harness import MODELS, NOW_MS, Stack, async_test, open_stack
from tests.integration.test_admin_write_authority import CAP, HOUR, Queue, warm
from tests.integration.test_int64_money import MOST, OVER, TOP, huge
from tests.integration.test_late_settle_cost import LATENCY_MS, swept
from tests.integration.test_output_ceiling import TTS_ROUTE, TTS_TOKENS

BIG = {"amount": "9000000000", "currency": "USD"}
ONE_HOUR_ON = "2026-11-17T01:00:00Z"  # the lab's clock starts an hour before


def usd(amount: str) -> dict[str, str]:
    return {"amount": amount, "currency": "USD"}


async def budget(lab: Lab, cap: dict[str, str]) -> str:
    await lab.virtual_key()  # makes org:acme
    made = await lab.gateways[1].call(
        lab.ops.secret, "POST", "/scopes/org:acme/budgets", json={"cap": cap}
    )
    assert made.status_code == 201, made.text
    return str(made.json()["id"])


async def grant(lab: Lab, budget_id: str, amount: dict[str, str], until: str) -> int:
    body = {"amount": amount, "valid_until": until, "reason": "r"}
    path = f"/budgets/{budget_id}/grants"
    return (await lab.gateways[1].call(lab.ops.secret, "POST", path, json=body)).status_code


async def damage(lab: Lab, budget_id: str) -> None:
    """A period whose `held` is wrong, as an earlier release could leave it."""
    await lab.sql(
        "INSERT INTO budget_periods (budget_id, period_start, spent_nano, held_nano, "
        "overrun_nano, excess_nano, calls_count) VALUES (:id, 0, 5, 7, 0, 0, 0)",
        id=budget_id,
    )


async def totals(lab: Lab, budget_id: str) -> BudgetTotals:
    view = await lab.ledger.get_budget(budget_id, lab.clock.now())
    assert view is not None
    return view.totals


async def rows(lab: Lab, action: str) -> list[AuditRow]:
    found = await lab.ledger.list_audit(since=0, until=None, actor=None, before=None, limit=500)
    return [r for r in found if r.action == action]


# --- an admin write under a revoked or expired key -----------------------------------------------


@lab_test
async def test_t_adm_12_m22_a_queued_patch_under_a_revoked_key_repairs_nothing(lab: Lab) -> None:
    one = await budget(lab, CAP)
    await damage(lab, one)
    await warm(lab.gateways[0], lab.leaked.secret)
    with pytest.MonkeyPatch.context() as patch:
        queue = Queue(lab.gateways[0], patch)
        sent = lab.gateways[0].call(
            lab.leaked.secret, "PATCH", f"/budgets/{one}", json={"cap": usd("99")}
        )
        task = asyncio.create_task(sent)
        await queue.holds()
        await lab.gateways[1].ledger.revoke_key(lab.leaked.record.id, actor="cli", now=NOW_MS)
        queue.open()
        assert (await task).status_code == 401
    assert (await totals(lab, one)).held_nano == 7
    assert await rows(lab, "budget.repair") == []


@lab_test
async def test_t_adm_12_m22_a_repair_is_dated_when_it_happens_and_undone_if_its_key_expires(
    lab: Lab,
) -> None:
    one = await budget(lab, CAP)
    await damage(lab, one)
    for last in (False, True):
        key = lab.ops if last else lab.leaked
        if not last:
            await lab.admin("expire", key.record.id, "--at", ONE_HOUR_ON)
        with pytest.MonkeyPatch.context() as patch:
            queue = Queue(lab.gateways[0], patch)
            sent = lab.gateways[0].call(
                key.secret, "PATCH", f"/budgets/{one}", json={"soft_pct": 50}
            )
            task = asyncio.create_task(sent)
            await queue.holds()
            lab.clock.advance(HOUR)
            queue.open()
            assert (await task).status_code == (200 if last else 401)
        assert (await totals(lab, one)).held_nano == (0 if last else 7)
    (repair,) = await rows(lab, "budget.repair")
    assert (repair.at, repair.actor) == (lab.clock.now(), lab.ops.record.id)


async def after_the_grant_ran_out(lab: Lab, write: str) -> None:
    """Queue a write that does not fit while an earlier grant runs, and let it run afterwards."""
    one = await budget(lab, usd("1"))
    assert await grant(lab, one, BIG, ONE_HOUR_ON) == 201
    until = "2027-01-01T00:00:00Z"
    assert await grant(lab, one, BIG, until) == 400  # not now: the first still runs
    grants, caps = f"/budgets/{one}/grants", f"/budgets/{one}"
    sent: dict[str, tuple[str, str, dict[str, object]]] = {
        "grant": ("POST", grants, {"amount": BIG, "valid_until": until, "reason": "r"}),
        "cap": ("PATCH", caps, {"cap": BIG}),
    }
    method, path, body = sent[write]
    queue = Queue(lab.gateways[0], lab.monkeypatch)
    call = lab.gateways[0].call(lab.ops.secret, method, path, json=body)
    task = asyncio.create_task(call)
    await queue.holds()
    lab.clock.advance(HOUR)
    queue.open()
    answer = await task
    assert answer.status_code < 300, answer.text


@lab_test
async def test_t_adm_12_m21_whether_a_grant_fits_is_judged_when_it_is_written(lab: Lab) -> None:
    await after_the_grant_ran_out(lab, "grant")


@lab_test
async def test_t_adm_12_m21_whether_a_cap_fits_is_judged_when_it_is_written(lab: Lab) -> None:
    await after_the_grant_ran_out(lab, "cap")


@lab_test
async def test_t_adm_12_m21_a_key_revoked_meanwhile_learns_nothing_from_an_amount_too_large(
    lab: Lab,
) -> None:
    """The key is checked first: the answer is the same for a write that would not have fitted."""
    one = await budget(lab, BIG)
    key = await lab.virtual_key()
    for method, path, body in (
        ("POST", f"/budgets/{one}/grants", {"amount": BIG, "valid_until": "2027-01-01T00:00:00Z",
                                            "reason": "r"}),
        ("PATCH", f"/budgets/{one}", {"cap": usd(MOST)}),
        ("PATCH", f"/keys/{key.record.id}", {"limits": {"rpm": TOP + 1}}),
        ("POST", "/keys", {"scope_id": "org:acme", "limits": {"rpm": TOP + 1}}),
    ):  # fmt: skip
        actor = await lab.new_admin_key("leaked-too")
        await warm(lab.gateways[0], actor.secret)
        with pytest.MonkeyPatch.context() as patch:
            queue = Queue(lab.gateways[0], patch)
            task = asyncio.create_task(
                lab.gateways[0].call(actor.secret, method, path, json=body)
            )  # fmt: skip
            await queue.holds()
            await lab.gateways[1].ledger.revoke_key(actor.record.id, actor="cli", now=NOW_MS)
            queue.open()
            assert (await task).status_code == 401, (method, path)


@lab_test
async def test_t_adm_15_m21_a_patch_with_one_limit_too_large_changes_nothing(lab: Lab) -> None:
    key = (await lab.virtual_key()).record.id
    before = await lab.record(key)
    body = {"name": "x", "expires_at": "2026-11-18T00:00:00Z", "limits": {"rpm": TOP + 1}}
    answer = await lab.gateways[0].call(lab.ops.secret, "PATCH", f"/keys/{key}", json=body)
    assert answer.status_code == 400 and await lab.record(key) == before
    assert [r.action for r in await lab.audit(key)] == ["key.create"]
    too_much = {"session_defaults": {"budget": usd(OVER)}}
    answer = await lab.gateways[0].call(lab.ops.secret, "PATCH", f"/keys/{key}", json=too_much)
    assert answer.status_code == 400 and await lab.record(key) == before


# --- the cost of a call, after a sweep and in a full period --------------------------------------


@async_test
async def test_m04_m22_a_swept_call_that_fills_its_period_reports_the_exact_charge(
    tmp_path: Path,
) -> None:
    async with swept(tmp_path) as s:
        assert (await s.chat()).status_code == 200  # swept: the period has spent something
        script = huge(s)
        s.fake.enqueue(Script(latency_ms=LATENCY_MS, usage=script.usage))
        r = await s.chat()
        rid = s.observer.held[-1].request_id
        res = await s.ledger.get_reservation(rid)
        assert res is not None and res.charged_nano is not None
        assert TOP - 10**6 < res.charged_nano <= TOP
        assert r.headers["x-spendgate-cost"] == Money(res.charged_nano, "USD").format()
        event = s.observer.settled[-1]
        assert (event.charged.nano, event.released) == (res.charged_nano, False)
        assert event.review_required
        assert await s.totals() == (TOP, 0)
        assert (await s.chat()).status_code == 402


@async_test
async def test_m04_m22_a_429_after_a_sweep_into_a_full_period_reports_the_swept_hold(
    tmp_path: Path,
) -> None:
    stacks: list[Stack] = []

    async def fill_and_sweep(seconds: float) -> None:
        s = stacks[0]
        with sqlite3.connect(tmp_path / "ledger.db") as conn:
            conn.execute("UPDATE budget_periods SET spent_nano = ?", (TOP - 1,))
        conn.close()
        s.clock.advance(seconds=int(seconds))
        assert len((await s.ledger.sweep_expired(s.clock.now())).full) == 1

    script = Script(status=429, latency_ms=LATENCY_MS)
    fake = FakeUpstream(default=script, delay=fill_and_sweep)
    async with open_stack(tmp_path, fake=fake, attempts=1) as s:
        stacks.append(s)
        r = await s.chat("alpha-one")
        hold = s.observer.held[0].hold
        assert r.status_code == 429
        assert r.headers["x-spendgate-cost"] == hold.format()
        assert await s.totals() == (TOP, 0)
        (event,) = s.observer.settled
        assert (event.charged, event.released) == (hold, False)


# --- a hold taken at an entry's own ceiling (M-26), past int64 -----------------------------------


@async_test
async def test_m22_m26_an_utterance_whose_held_ceiling_does_not_fit_is_refused_before_any_contact(
    tmp_path: Path,
) -> None:
    """Price and ceiling each fit; together they do not, and the key's own ceiling cannot help."""
    entry = TTS_TOKENS.replace("2000", "4000000000").replace('"12"', '"4000000"')
    async with open_stack(tmp_path, models=MODELS + TTS_ROUTE, catalog_override=entry) as s:
        await s.ledger.update_budget(s.budget.id, actor="a", now=NOW_MS, cap_nano=TOP)
        spec = KeySpec(s.scope.id, "capped", max_output_tokens=10)
        key = (await s.keys.create_key(spec, actor="test", now=NOW_MS)).secret
        body: dict[str, object] = {"model": "tts-tokens", "input": "hello", "voice": "alloy"}
        refused = await s.post("/v1/audio/speech", body, key=key)
        assert refused.status_code == 402, refused.text
        assert refused.json()["error"]["code"] == "budget_exhausted"
        s.assert_no_contact()
        assert await s.totals() == (0, 0)
