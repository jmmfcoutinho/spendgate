"""`PATCH /keys/{id}` is one transaction, judged on the key as locked (ADR-0041), on both ledgers.

T-ADM-14: no sequence of `keys:write` calls, alone or racing a `budgets:write` holder, raises or
clears the session budget, the new-session bound or `session_required`. T-ADM-15: a
refused PATCH changes nothing at all.
"""

import asyncio
import random
from pathlib import Path
from typing import Any

import psycopg
import pytest

from spendgate.config.schema import DEFAULT_NEW_SESSIONS_PER_HOUR
from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.key_types import AdminScope, KeyRecord
from tests.integration.admin_key_rig import Lab, lab_test, open_lab
from tests.integration.harness import NOW_MS, PEPPER, async_test, wait_until

PAST, LATER = "2026-01-01T00:00:00Z", "2030-01-01T00:00:00Z"
TIGHT = {"budget_nano": 1_000, "max_new_sessions_per_hour": 2}


async def writer(lab: Lab) -> str:
    made = await lab.ledger.create_admin_key(
        lab.ops.record.scope_id, "kw", frozenset({AdminScope.KEYS_WRITE}),
        pepper=PEPPER, actor="boot", now=NOW_MS,
    )  # fmt: skip
    return made.secret


async def make(lab: Lab, **body: Any) -> str:  # noqa: ANN401
    await lab.virtual_key()  # makes org:acme
    body = {"scope_id": "org:acme", **body}
    r = await lab.gateways[0].call(lab.ops.secret, "POST", "/keys", json=body)
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def patch(lab: Lab, secret: str, key: str, body: dict[str, Any], at: int = 0) -> int:
    r = await lab.gateways[at].call(secret, "PATCH", f"/keys/{key}", json=body)
    return r.status_code


def room(rec: KeyRecord) -> tuple[float, float, bool]:
    """How loose the key's sessions are: budget, new sessions an hour, and whether the header may
    be left out. Smaller is tighter; a key without defaults counts as a new key's."""
    d = rec.policy.session_defaults or SessionDefaults(
        max_new_sessions_per_hour=DEFAULT_NEW_SESSIONS_PER_HOUR
    )
    none = float("inf")
    return (
        none if d.budget_nano is None else d.budget_nano,
        none if d.max_new_sessions_per_hour is None else d.max_new_sessions_per_hour,
        not d.required,
    )


# --- T-ADM-14 --------------------------------------------------------------------------------


@lab_test
async def test_t_adm_14_keys_write_cannot_clear_or_raise_in_one_call_or_in_two(lab: Lab) -> None:
    kw = await writer(lab)
    key = await make(lab, session_defaults=TIGHT, session_required=True)
    start = await lab.record(key)
    steps: tuple[dict[str, Any], ...] = (
        {"session_defaults": None},
        {"session_defaults": None, "session_required": False},
        {"session_defaults": {}},
        {"session_defaults": {"max_new_sessions_per_hour": 2}},  # the budget left out
        {"session_defaults": {**TIGHT, "budget_nano": 1_001}},
        {"session_defaults": {**TIGHT, "budget_nano": None}},
        {"session_defaults": {"budget_nano": 1_000}},  # the rate left out means 60
        {"session_defaults": {**TIGHT, "max_new_sessions_per_hour": None}},
        {"session_defaults": {**TIGHT, "max_new_sessions_per_hour": 3}},
        {"session_required": False},
    )
    for body in steps:
        assert await patch(lab, kw, key, body) in {400, 403}, body
        assert await lab.record(key) == start
    tighter = {"session_defaults": {"budget_nano": 999, "max_new_sessions_per_hour": 1}}
    assert await patch(lab, kw, key, tighter) == 200
    assert await patch(lab, kw, key, {"session_defaults": TIGHT}) == 403  # nor back again
    both = {"session_defaults": None, "session_required": False}
    assert await patch(lab, lab.ops.secret, key, both) == 200  # `budgets:write` may
    assert await patch(lab, kw, key, {"session_defaults": {}}) == 200  # a new key's defaults


@lab_test
async def test_t_adm_14_a_bound_without_a_budget_cannot_be_reset_through_null(lab: Lab) -> None:
    kw = await writer(lab)
    key = await make(lab, session_defaults={"max_new_sessions_per_hour": 2})
    assert await patch(lab, kw, key, {"session_defaults": None}) == 403
    assert await patch(lab, kw, key, {"session_defaults": {}}) == 403
    loose = await make(lab, session_defaults={})  # nothing here that only budgets:write could set
    assert await patch(lab, kw, loose, {"session_defaults": None}) == 200
    assert await patch(lab, kw, loose, {"session_defaults": {}}) == 200


@lab_test
async def test_t_adm_14_no_order_of_calls_loosens_what_is_stored(lab: Lab) -> None:
    kw, pick = await writer(lab), random.Random(39)  # noqa: S311 - a fixed seed, not a secret
    for _ in range(12):
        defaults = pick.choice([None, {}, TIGHT, {"max_new_sessions_per_hour": None}])
        required = defaults is not None and pick.random() < 0.5
        key = await make(lab, session_defaults=defaults, session_required=required)
        before = room(await lab.record(key))
        for _ in range(12):
            body: dict[str, Any] = {}
            if pick.random() < 0.8:
                body["session_defaults"] = pick.choice(
                    [
                        None,
                        {},
                        {"budget_nano": pick.choice([1, 999, 1_000, 5_000, None])},
                        {
                            "budget_nano": pick.choice([1, 1_000, None]),
                            "max_new_sessions_per_hour": pick.choice([1, 2, 60, 61, None]),
                        },
                    ]
                )
            if pick.random() < 0.5:
                body["session_required"] = pick.random() < 0.5
            status = await patch(lab, kw, key, body, pick.randrange(2))
            after = room(await lab.record(key))
            assert status in {200, 400, 403}
            assert all(a <= b for a, b in zip(after, before, strict=True)), (body, before, after)
            if status != 200:
                assert after == before
            before = after


@lab_test
async def test_t_adm_14_a_stale_read_never_writes_back_what_budgets_write_lowered(
    lab: Lab,
) -> None:
    """Read, then the other caller's write, then this one's."""
    kw = await writer(lab)
    key = await make(lab, session_defaults={"budget_nano": 10**9})
    ledger, reading, go = lab.gateways[0].ledger, asyncio.Event(), asyncio.Event()
    real = ledger.get_key

    async def slow(key_id: str) -> KeyRecord | None:
        found = await real(key_id)
        reading.set()
        await go.wait()
        return found

    lab.monkeypatch.setattr(ledger, "get_key", slow)
    task = asyncio.create_task(patch(lab, kw, key, {"limits": {"rpm": 5}}))
    seen = asyncio.create_task(reading.wait())
    await asyncio.wait({task, seen}, return_when=asyncio.FIRST_COMPLETED)
    lowered = {"session_defaults": {"budget_nano": 1}}
    assert await patch(lab, lab.ops.secret, key, lowered, at=1) == 200
    go.set()
    seen.cancel()
    assert await task == 200
    found = await lab.gateways[1].ledger.get_key(key)
    assert found is not None
    defaults = found.policy.session_defaults
    assert defaults is not None and defaults.budget_nano == 1


@lab_test
async def test_t_adm_14_patches_at_once_from_two_processes_lose_nothing(lab: Lab) -> None:
    kw = await writer(lab)
    for n in range(10):
        key = await make(lab, session_defaults={"budget_nano": 10**9})
        done = await asyncio.gather(
            patch(lab, kw, key, {"limits": {"rpm": 5}}, at=n % 2),
            patch(lab, lab.ops.secret, key, {"session_defaults": {"budget_nano": 1}}, at=1 - n % 2),
            patch(lab, kw, key, {"name": f"n{n}"}, at=n % 2),
            patch(lab, kw, key, {"allowed_models": ["alpha"]}, at=1 - n % 2),
        )
        assert set(done) == {200}
        rec = await lab.record(key)
        assert rec.policy.session_defaults is not None
        assert rec.policy.session_defaults.budget_nano == 1
        assert (rec.policy.rpm, rec.name, rec.policy.allowed_models) == (5, f"n{n}", ("alpha",))


@pytest.mark.postgres
@async_test
@pytest.mark.serial  # counts lock waiters across the whole server
async def test_t_adm_14_a_patch_waits_for_a_lowering_in_flight_and_keeps_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    postgres_url: str,
) -> None:
    assert postgres_url  # the fixture skips without a server
    async with open_lab("postgres", tmp_path, monkeypatch, capsys) as lab:
        kw = await writer(lab)
        key = await make(lab, session_defaults={"budget_nano": 10**9})
        waiting = "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND "
        waiting += "query LIKE '%FROM keys WHERE id%'"
        with (
            psycopg.connect(lab.dsn or "") as slow,
            psycopg.connect(lab.dsn or "", autocommit=True) as watch,
        ):
            slow.execute(
                "UPDATE keys SET session_defaults = %s WHERE id = %s", ('{"budget_nano": 1}', key)
            )
            rpm = asyncio.create_task(patch(lab, kw, key, {"limits": {"rpm": 5}}))
            raised = {"session_defaults": {"budget_nano": 5, "max_new_sessions_per_hour": None}}
            up = asyncio.create_task(patch(lab, kw, key, raised, at=1))  # fine on the old value
            await wait_until(lambda: watch.execute(waiting).fetchone() == (2,))
            slow.commit()
            assert (await rpm, await up) == (200, 403)
        rec = await lab.record(key)
        assert rec.policy.rpm == 5
        assert rec.policy.session_defaults == SessionDefaults(budget_nano=1)


# --- T-ADM-15 --------------------------------------------------------------------------------

REFUSED: tuple[tuple[dict[str, Any], int], ...] = (
    ({"expires_at": PAST, "limits": {"per_call_ceiling_nano": 0}}, 400),
    ({"expires_at": PAST, "session_defaults": {"budget_nano": 0}}, 400),
    ({"expires_at": PAST, "session_defaults": {"budget_nano": 5}}, 403),
    ({"expires_at": PAST, "session_defaults": {"max_new_sessions_per_hour": None}}, 403),
    ({"expires_at": PAST, "session_required": True}, 400),
    ({"name": "x", "limits": {"rpm": 5}, "allowed_models": []}, 400),
    ({"name": "x", "limits": {"rpm": 5}, "session_defaults": {"budget_nano": 5}}, 403),
    ({"expires_at": PAST, "unknown": 1}, 400),
)


@lab_test
async def test_t_adm_15_a_refused_patch_changes_nothing(lab: Lab) -> None:
    kw = await writer(lab)
    key = await make(lab, expires_at=LATER, limits={"rpm": 1})
    before, audit = await lab.record(key), await lab.audit(key)
    for body, status in REFUSED:
        assert await patch(lab, kw, key, body) == status, body
        assert await lab.record(key) == before, body
    assert await lab.audit(key) == audit  # nor a row that says something changed


@lab_test
async def test_t_adm_15_a_refused_expiry_takes_the_rest_of_the_body_with_it(lab: Lab) -> None:
    key = await make(lab, expires_at=PAST)
    before = await lab.record(key)
    for expiry in (None, LATER):
        body = {"expires_at": expiry, "name": "x", "limits": {"rpm": 9}}
        assert await patch(lab, lab.ops.secret, key, body) == 409
        assert await lab.record(key) == before


@lab_test
async def test_t_adm_15_an_accepted_patch_applies_all_of_it_and_audits_it(lab: Lab) -> None:
    key = await make(lab)
    body = {"expires_at": LATER, "name": "x", "limits": {"rpm": 9}}
    assert await patch(lab, lab.ops.secret, key, body) == 200
    rec = await lab.record(key)
    assert (rec.name, rec.policy.rpm) == ("x", 9) and rec.expires_at is not None
    assert [r.action for r in await lab.audit(key)].count("key.update") == 2
    assert await patch(lab, lab.ops.secret, lab.leaked.record.id, body) == 404  # an admin key
    assert await lab.record(lab.leaked.record.id) == lab.leaked.record
