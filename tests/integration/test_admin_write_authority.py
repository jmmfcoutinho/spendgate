"""The actor's key is checked in the transaction of the write it authorises (ADR-0040).

T-ADM-12: a request that passed every earlier check and then waited for the ledger, in whatever
queue, writes nothing once its key is revoked or expired, and what it does write is dated when it
happened. One key cannot make that queue long. T-ADM-08: a rotation whose secret is lost has still
stopped the old key. Nothing here depends on how long anything takes: the queue is a gate the test
opens.
"""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from spendgate.cli import admin_keys
from spendgate.cli.bootstrap import SecretsFile
from spendgate.core.errors import Refusal
from spendgate.gateway.admin import OPERATIONS
from spendgate.gateway.admin_http import MAX_IN_FLIGHT
from spendgate.ledger.engine import LedgerEngine
from spendgate.ledger.key_types import AdminScope, KeyChange, KeyRecord, NewKey
from spendgate.ledger.keys import KeyService
from spendgate.ledger.port import LedgerUnavailable, NotAuthorisedError, NotFoundError
from spendgate.ledger.postgres import PostgresLedger
from spendgate.ledger.sql import Flow
from tests.conftest import FakeClock
from tests.integration.admin_key_rig import Lab, Process, lab_test, open_lab
from tests.integration.harness import NOW_MS, PEPPER, async_test, wait_until

HOUR = 3_600_000
CAP = {"amount": "9", "currency": "USD"}


class Queue:
    """Holds every write of one gateway's ledger between its request's checks and its transaction,
    as SQLite's thread queue and the Postgres pool do; reads go through."""

    def __init__(self, gateway: Process, monkeypatch: pytest.MonkeyPatch) -> None:
        assert isinstance(gateway.ledger, LedgerEngine)
        self.waiting, self._open, self._run = 0, asyncio.Event(), gateway.ledger._run
        monkeypatch.setattr(gateway.ledger, "_run", self._queued)

    async def _queued[T](
        self, make_flow: Callable[[], Flow[T]], *, write: bool = True, slow: bool = False
    ) -> T:
        if write:
            self.waiting += 1
            await self._open.wait()
        return await self._run(make_flow, write=write, slow=slow)

    async def holds(self, n: int = 1) -> None:
        await wait_until(lambda: self.waiting >= n)

    def open(self) -> None:
        self._open.set()


async def writes(lab: Lab) -> dict[tuple[str, str], tuple[str, object]]:
    """A request for every write operation of the admin API that would succeed."""
    call, ops = lab.gateways[1].call, lab.ops.secret
    key = (await lab.virtual_key()).record.id
    budget = (await call(ops, "POST", "/scopes/org:acme/budgets", json={"cap": CAP})).json()["id"]
    kill = {"target_kind": "key", "target_ref": key, "reason": "r"}
    switch = (await call(ops, "POST", "/kill-switches", json=kill)).json()["id"]
    grant = {"amount": CAP, "valid_until": "2030-01-01T00:00:00Z", "reason": "r"}
    found: dict[tuple[str, str], tuple[str, object]] = {
        ("POST", "/scopes"): ("/scopes", {"path": "org:late"}),
        ("PATCH", "/scopes/{scope_id:path}"): ("/scopes/org:acme", {"display_name": "x"}),
        ("POST", "/scopes/{scope_id:path}/budgets"): ("/scopes/org:acme/budgets", {"cap": CAP}),
        ("POST", "/keys"): ("/keys", {"scope_id": "org:acme"}),
        ("PATCH", "/keys/{key_id}"): (f"/keys/{key}", {"name": "x"}),
        ("POST", "/keys/{key_id}/rotate"): (f"/keys/{key}/rotate", {}),
        ("POST", "/keys/{key_id}/revoke"): (f"/keys/{key}/revoke", None),
        ("PATCH", "/budgets/{budget_id}"): (f"/budgets/{budget}", {"soft_pct": 50}),
        ("POST", "/budgets/{budget_id}/grants"): (f"/budgets/{budget}/grants", grant),
        ("POST", "/budgets/{budget_id}/ack-overrun"): (
            f"/budgets/{budget}/ack-overrun", {"reason": "r"},
        ),
        ("POST", "/kill-switches"): ("/kill-switches", {"target_kind": "global", "reason": "r"}),
        ("DELETE", "/kill-switches/{switch_id}"): (f"/kill-switches/{switch}", None),
        ("DELETE", "/budgets/{budget_id}"): (f"/budgets/{budget}", None),
    }  # fmt: skip
    assert set(found) == {(op.method, op.path) for op in OPERATIONS if op.method != "GET"}
    return found


async def warm(gateway: Process, secret: str) -> None:
    assert await gateway.use(secret) == 200  # the cache now vouches for the key


async def actor_rows(lab: Lab, key_id: str) -> list[int]:
    rows = await lab.gateways[1].ledger.list_audit(
        since=0, until=None, actor=key_id, before=None, limit=500
    )
    return [r.at for r in rows]


@lab_test
async def test_t_adm_12_a_write_queued_before_the_revoke_and_run_after_it_is_refused(
    lab: Lab,
) -> None:
    requests = await writes(lab)
    for (method, _), (path, body) in requests.items():
        key = await lab.new_admin_key("leaked-too")
        with pytest.MonkeyPatch.context() as patch:
            await warm(lab.gateways[0], key.secret)
            queue = Queue(lab.gateways[0], patch)
            request = lab.gateways[0].call(key.secret, method, path, json=body)
            task = asyncio.create_task(request)
            await queue.holds()  # past every check, waiting for its transaction
            await lab.gateways[1].ledger.revoke_key(key.record.id, actor="cli", now=NOW_MS)
            queue.open()
            response = await task
        assert response.status_code == 401, (method, path, response.text)
        assert response.json()["error"]["code"] == "unauthorized"
        assert await actor_rows(lab, key.record.id) == [], (method, path)
    for (method, _), (path, body) in requests.items():  # each would have worked
        r = await lab.gateways[0].call(lab.ops.secret, method, path, json=body)
        assert r.status_code < 300, (method, path, r.text)


@lab_test
async def test_t_adm_12_a_write_queued_until_its_key_expired_is_refused(lab: Lab) -> None:
    gateway, key = lab.gateways[0], lab.leaked
    await lab.admin("expire", key.record.id, "--at", "2026-11-17T01:00:00Z")
    queue = Queue(gateway, lab.monkeypatch)
    task = asyncio.create_task(gateway.call(key.secret, "POST", "/scopes", json={"path": "org:e"}))
    await queue.holds()
    lab.clock.advance(HOUR)  # the clock of the transaction decides, not the request's
    queue.open()
    assert (await task).status_code == 401
    assert await lab.gateways[1].ledger.find_scope("org:e") is None


@lab_test
async def test_t_adm_12_a_queued_write_is_dated_when_it_happens(lab: Lab) -> None:
    for (method, _), (path, body) in (await writes(lab)).items():
        with pytest.MonkeyPatch.context() as patch:
            queue = Queue(lab.gateways[0], patch)
            request = lab.gateways[0].call(lab.ops.secret, method, path, json=body)
            task = asyncio.create_task(request)
            await queue.holds()
            lab.clock.advance(HOUR)
            queue.open()
            response = await task
        assert response.status_code < 300, (method, path, response.text)
        rows = await lab.ledger.list_audit(since=0, until=None, actor=None, before=None, limit=1)
        assert rows[0].at == lab.clock.now(), (method, path)


@lab_test
async def test_t_adm_12_an_expiry_is_judged_when_the_write_happens(lab: Lab) -> None:
    """A PATCH that waited while the virtual key expired must not bring it back."""
    gateway, ops = lab.gateways[0], lab.ops.secret
    await lab.virtual_key()
    made = await gateway.call(
        ops, "POST", "/keys", json={"scope_id": "org:acme", "expires_at": "2026-11-17T01:00:00Z"}
    )
    key = made.json()["id"]
    queue = Queue(gateway, lab.monkeypatch)
    late = gateway.call(ops, "PATCH", f"/keys/{key}", json={"expires_at": None})
    task = asyncio.create_task(late)
    await queue.holds()
    lab.clock.advance(2 * HOUR)
    queue.open()
    assert (await task).status_code == 409
    assert (await lab.record(key)).expires_at == NOW_MS + HOUR


@lab_test
async def test_t_adm_12_the_host_writes_without_a_key_and_is_dated_the_same(lab: Lab) -> None:
    ledger = lab.ledger.acting(None, lambda: NOW_MS + 5)
    key = (await lab.virtual_key()).record.id
    await ledger.update_key(key, lambda _: KeyChange(None, None, True, 99), actor="cli", now=0)
    assert [r.at for r in await lab.audit(key) if r.action == "key.update"] == [NOW_MS + 5]
    virtual = lab.ledger.acting(key, lambda: NOW_MS)  # a virtual key is no authority
    unknown = lab.ledger.acting("nobody", lambda: NOW_MS)
    for view in (virtual, unknown):
        with pytest.raises(Exception, match="revoked"):
            await view.lift_kill_switch("x", actor="a", now=0)


@pytest.mark.postgres
@async_test
@pytest.mark.serial  # counts lock waiters across the whole server
async def test_t_adm_12_a_write_waits_for_a_revoke_in_flight_and_is_then_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    postgres_url: str,
) -> None:
    """The revoke has written but not committed: only a row lock can see it coming."""
    assert postgres_url  # the fixture skips without a server
    async with open_lab("postgres", tmp_path, monkeypatch, capsys) as lab:
        gateway, key = lab.gateways[0], lab.leaked
        await warm(gateway, key.secret)
        waiting = "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND "
        waiting += "query LIKE '%expires_at FROM keys%'"
        with (
            psycopg.connect(lab.dsn or "") as slow,
            psycopg.connect(lab.dsn or "", autocommit=True) as watch,
        ):
            slow.execute(
                "UPDATE keys SET revoked_at = %s WHERE id = %s", (NOW_MS, key.record.id)
            )  # fmt: skip
            body = {"path": "org:evil"}
            task = asyncio.create_task(gateway.call(key.secret, "POST", "/scopes", json=body))
            await wait_until(lambda: watch.execute(waiting).fetchone() == (1,))
            slow.commit()
            assert (await task).status_code == 401
        assert await lab.ledger.find_scope("org:evil") is None


@pytest.mark.postgres
@async_test
@pytest.mark.serial  # counts lock waiters across the whole server
async def test_t_adm_12_a_revoke_waits_for_a_write_in_flight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    postgres_url: str,
) -> None:
    """The other order: the key's row stays locked until the write commits, so nothing the key
    wrote can commit after the revoke has answered."""
    assert postgres_url  # the fixture skips without a server
    async with open_lab("postgres", tmp_path, monkeypatch, capsys) as lab:
        actor = lab.ledger.acting(lab.leaked.record.id, lab.clock.now)
        key = (await lab.virtual_key()).record.id
        revoked: list[bool] = []
        waiting = "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND "
        waiting += "query LIKE '%prefix%FROM keys WHERE id%FOR NO KEY UPDATE%'"
        with (
            psycopg.connect(lab.dsn or "") as target,
            psycopg.connect(lab.dsn or "", autocommit=True) as watch,
        ):
            target.execute("SELECT id FROM keys WHERE id = %s FOR UPDATE", (key,))  # stall it
            change = KeyChange(None, None, True, 99)
            write = actor.update_key(key, lambda _: change, actor="x", now=0)
            first = asyncio.create_task(write)
            await wait_until(lambda: watch.execute(waiting).fetchone() == (1,))
            other = lab.gateways[1].ledger
            revoke = other.revoke_key(lab.leaked.record.id, actor="cli", now=NOW_MS)
            second = asyncio.create_task(revoke)
            second.add_done_callback(lambda _: revoked.append(first.done()))
            await wait_until(lambda: watch.execute(waiting).fetchone() == (2,))
            target.rollback()
            await asyncio.gather(first, second)
        assert revoked == [True]


@lab_test
async def test_t_adm_12_the_check_and_the_write_are_one_transaction(lab: Lab) -> None:
    """Revoked the moment the first transaction ends: the write must have been in it."""
    ledger, key = lab.gateways[0].ledger, lab.leaked
    assert isinstance(ledger, LedgerEngine)
    real, wrote = ledger._run, list[bool]()

    async def then_revoked[T](
        make_flow: Callable[[], Flow[T]], *, write: bool = True, slow: bool = False
    ) -> T:
        done = await real(make_flow, write=write, slow=slow)
        if write:
            other = lab.gateways[1].ledger
            wrote.append(await other.find_scope("org:mine") is not None)
            await other.revoke_key(key.record.id, actor="cli", now=NOW_MS)
        return done

    lab.monkeypatch.setattr(ledger, "_run", then_revoked)
    r = await lab.gateways[0].call(key.secret, "POST", "/scopes", json={"path": "org:mine"})
    assert r.status_code == 201 and wrote == [True]


@lab_test
async def test_t_adm_12_a_key_that_expires_during_its_write_leaves_nothing(lab: Lab) -> None:
    """The lock holds off a revoke, not the clock: it is read again before the write commits."""
    key = lab.leaked.record.id
    await lab.admin("expire", key, "--at", "2026-11-17T01:00:00Z")
    target = await lab.virtual_key()

    def slow(_: KeyRecord) -> KeyChange:  # as long as waiting for another row
        lab.clock.advance(HOUR)
        return KeyChange(None, None, True, 99)

    actor = lab.ledger.acting(key, lab.clock.now)
    with pytest.raises(NotAuthorisedError, match="expired"):
        await actor.update_key(target.record.id, slow, actor=key, now=0)
    assert await lab.record(target.record.id) == target.record
    assert await actor_rows(lab, key) == []


# --- two admin keys never wait for each other ------------------------------------------------


@lab_test
async def test_t_adm_12_an_admin_key_finds_no_admin_key_in_the_ledger_either(lab: Lab) -> None:
    actor = lab.ledger.acting(lab.leaked.record.id, lab.clock.now)
    target = lab.ops.record
    later = NOW_MS + HOUR
    for write in (
        actor.revoke_key(target.id, actor="x", now=0),
        actor.rotate_key(target.id, grace_ms=0, pepper=PEPPER, actor="x", now=0),
        actor.set_key_expiry(target.id, later, actor="x", now=0),
        actor.set_key_policy(target.policy, actor="x", now=0),
        actor.update_key(target.id, lambda _: KeyChange(name="x"), actor="x", now=0),
    ):
        with pytest.raises(NotFoundError):
            await write
    assert await lab.record(target.id) == target


@pytest.mark.postgres
@async_test
async def test_t_adm_12_a_write_never_waits_for_another_admin_keys_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    postgres_url: str,
) -> None:
    """With that row locked by someone else the answer comes at once: there is no cycle to close."""
    assert postgres_url  # the fixture skips without a server
    async with open_lab("postgres", tmp_path, monkeypatch, capsys) as lab:
        target = lab.ops.record
        actor = lab.ledger.acting(lab.leaked.record.id, lab.clock.now)
        with psycopg.connect(lab.dsn or "") as holder:
            holder.execute("SELECT id FROM keys WHERE id = %s FOR UPDATE", (target.id,))
            requests: tuple[tuple[str, str, object], ...] = (
                ("PATCH", f"/keys/{target.id}", {"name": "x"}),
                ("PATCH", f"/keys/{target.id}", {"expires_at": None}),
                ("POST", f"/keys/{target.id}/revoke", None),
                ("POST", f"/keys/{target.id}/rotate", {}),
            )
            for method, path, body in requests:
                r = await lab.gateways[0].call(lab.leaked.secret, method, path, json=body)
                assert r.status_code == 404, (method, path, r.text)  # 503: it waited for the lock
            for write in (
                actor.revoke_key(target.id, actor="x", now=0),
                actor.set_key_expiry(target.id, None, actor="x", now=0),
                actor.set_key_policy(target.policy, actor="x", now=0),
                actor.rotate_key(target.id, grace_ms=0, pepper=PEPPER, actor="x", now=0),
            ):
                with pytest.raises(NotFoundError):
                    await write


@pytest.mark.postgres
@async_test
async def test_t_adm_12_crossed_patches_of_two_keys_never_deadlock_or_hold_up_a_revoke(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    postgres_url: str,
) -> None:
    assert postgres_url  # the fixture skips without a server
    async with open_lab("postgres", tmp_path, monkeypatch, capsys) as lab:
        one, two = lab.leaked, await lab.new_admin_key("second")

        async def crossed(gateway: int, a: NewKey, b: NewKey) -> int:
            path = f"/keys/{b.record.id}"
            r = await lab.gateways[gateway].call(a.secret, "PATCH", path, json={"name": "x"})
            return r.status_code

        for _ in range(40):
            codes = await asyncio.gather(
                *(crossed(0, one, two) for _ in range(3)),
                *(crossed(1, two, one) for _ in range(3)),
            )
            assert set(codes) == {404}
            for gateway in lab.gateways:  # a deadlock that a retry resolved counts too
                assert isinstance(gateway.ledger, PostgresLedger)
                assert gateway.ledger.stats.by_sqlstate["40P01"] == 0
        loops = [asyncio.create_task(_until_stopped(crossed, g, one, two)) for g in (0, 1)]
        loops += [asyncio.create_task(_until_stopped(crossed, g, two, one)) for g in (0, 1)]
        ledger = lab.gateways[1].ledger
        for key in (one, two):  # at the first attempt, while they go on
            await ledger.revoke_key(key.record.id, actor="cli", now=NOW_MS)
        lab.pass_ttl()
        await asyncio.gather(*loops)
        for gateway in lab.gateways:
            assert isinstance(gateway.ledger, PostgresLedger)
            assert gateway.ledger.stats.by_sqlstate["40P01"] == 0


async def _until_stopped(
    crossed: Callable[[int, NewKey, NewKey], Awaitable[int]], gateway: int, a: NewKey, b: NewKey
) -> None:
    while await crossed(gateway, a, b) != 401:
        pass


@pytest.mark.postgres
@async_test
@pytest.mark.serial  # counts lock waiters across the whole server
async def test_t_adm_12_a_key_that_expires_while_its_write_waits_for_a_row_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    postgres_url: str,
) -> None:
    assert postgres_url  # the fixture skips without a server
    async with open_lab("postgres", tmp_path, monkeypatch, capsys) as lab:
        await lab.virtual_key()
        call = lab.gateways[0].call
        made = await call(lab.ops.secret, "POST", "/scopes/org:acme/budgets", json={"cap": CAP})
        budget = made.json()["id"]
        await lab.admin("expire", lab.leaked.record.id, "--at", "2026-11-17T01:00:00Z")
        waiting = "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND "
        waiting += "query LIKE '%FROM budgets WHERE id%'"
        with (
            psycopg.connect(lab.dsn or "") as holder,
            psycopg.connect(lab.dsn or "", autocommit=True) as watch,
        ):
            holder.execute("SELECT id FROM budgets WHERE id = %s FOR UPDATE", (budget,))
            # Not over HTTP: there the handler's own read of the budget would wait, not the write.
            actor = lab.ledger.acting(lab.leaked.record.id, lab.clock.now)
            write = actor.update_budget(budget, actor=lab.leaked.record.id, now=0, soft_pct=50)
            task = asyncio.create_task(write)
            await wait_until(lambda: watch.execute(waiting).fetchone() == (1,))
            lab.clock.advance(HOUR)
            holder.rollback()
            with pytest.raises(NotAuthorisedError, match="expired"):
                await task
        view = await lab.ledger.get_budget(budget, lab.clock.now())
        assert view is not None and view.budget.soft_pct == 80
        assert await actor_rows(lab, lab.leaked.record.id) == []


# --- the queue stays short -------------------------------------------------------------------


@lab_test
async def test_t_adm_12_one_key_fills_only_its_own_places(lab: Lab) -> None:
    gateway = lab.gateways[0]
    await warm(gateway, lab.leaked.secret)
    with pytest.MonkeyPatch.context() as patch:
        queue = Queue(gateway, patch)

        def send(key: str, n: int) -> asyncio.Task[httpx.Response]:
            return asyncio.create_task(
                gateway.call(key, "POST", "/scopes", json={"path": f"org:n{n}"})
            )

        inside = [send(lab.leaked.secret, n) for n in range(MAX_IN_FLIGHT)]
        await queue.holds(MAX_IN_FLIGHT)
        ways = [("POST", "/scopes"), ("GET", "/keys"), ("GET", "/status"), ("POST", "/keys")]
        for n in range(48):  # the places are the key's, whatever it asks for
            method, path = ways[n % len(ways)]
            async with asyncio.timeout(10):  # only so that a lost cap fails instead of hanging
                refused = await gateway.call(lab.leaked.secret, method, path, json={})
            error = refused.json()["error"]
            assert (refused.status_code, error["code"]) == (429, "rate_limited")
            assert error["details"]["limit"] == "concurrency"
            assert refused.headers["retry-after"] == "1"
        assert queue.waiting == MAX_IN_FLIGHT  # not one of them reached the ledger's queue
        other = send(lab.ops.secret, 999)  # another key has its own places
        await queue.holds(MAX_IN_FLIGHT + 1)
        queue.open()
        assert {(await t).status_code for t in [*inside, other]} == {201}
    for n in range(MAX_IN_FLIGHT + 1):  # given back, also after a refusal or an error
        r = await gateway.call(lab.leaked.secret, "POST", "/scopes", json={"path": "org:n0"})
        assert r.status_code == 409, n


# --- rotation --------------------------------------------------------------------------------


def _full(self: SecretsFile, key: Any) -> None:  # noqa: ANN401
    raise OSError(28, "No space left on device")


@lab_test
async def test_t_adm_08_a_rotation_whose_secret_is_lost_has_stopped_the_old_key(lab: Lab) -> None:
    lab.monkeypatch.setattr(SecretsFile, "write", _full)
    key, path = lab.leaked, lab.tmp_path / "s"
    code, out, err = await lab.cli("admin-keys", "rotate", key.record.id, "--secrets-file",
                                   str(path))  # fmt: skip
    assert code == 1 and "Traceback" not in err and not out
    (made,) = [k for k in await lab.admin_keys() if k.replaces_key_id == key.record.id]
    assert "is lost" in err and f"rotate {made.id} --local" in err and "no key was" not in err
    assert (await lab.record(key.record.id)).revoked_at == NOW_MS
    behind = FakeClock(NOW_MS - HOUR)  # a clock an expiry alone would still wait for
    found = await lab.gateways[1].keys.verify_admin(
        key.secret, behind.now(), AdminScope.USAGE_READ
    )  # fmt: skip
    assert isinstance(found, Refusal)
    lab.monkeypatch.undo()


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="no /dev/full on this platform")
@lab_test
async def test_t_adm_08_a_full_disk_is_reported_and_leaves_no_file(lab: Lab) -> None:
    """The write fails when it is flushed, and closing the file would flush, and fail, again."""

    def full(fd: int, *_: Any, **__: Any) -> Any:  # noqa: ANN401
        os.close(fd)
        return open("/dev/full", "w", encoding="utf-8")

    path = lab.tmp_path / "s"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("spendgate.cli.bootstrap.os.fdopen", full)
        code, out, err = await lab.cli(
            "admin-keys", "rotate", lab.leaked.record.id, "--secrets-file", str(path)
        )
    (made,) = [k for k in await lab.admin_keys() if k.replaces_key_id == lab.leaked.record.id]
    assert code == 1 and not out and "is lost" in err and f"rotate {made.id} --local" in err
    assert (await lab.record(lab.leaked.record.id)).revoked_at is not None
    assert not path.exists()
    lab.assert_no_secret_was_printed()
    _, secret = await lab.rotate(made.id)  # what the message says to do works
    assert await lab.use(secret) == (200, 200)


@lab_test
async def test_t_adm_08_revoke_tries_again_while_the_ledger_cannot_take_it(lab: Lab) -> None:
    real, left = KeyService.revoke_key, [3]

    async def busy(
        self: KeyService, key_id: str, *, actor: str, now: int
    ) -> KeyRecord:  # fmt: skip
        if left[0]:
            left[0] -= 1
            raise LedgerUnavailable("ledger error: canceling statement due to lock timeout")
        return await real(self, key_id, actor=actor, now=now)

    lab.monkeypatch.setattr(KeyService, "revoke_key", busy)
    lab.monkeypatch.setattr(admin_keys, "REVOKE_PAUSE_S", 0)
    code, out, err = await lab.cli("admin-keys", "revoke", lab.leaked.record.id)
    assert code == 0 and "revoked" in out
    assert err.count("not revoked yet, trying again") == 3 and "lock timeout" in err
    left[0] = 10**6
    code, out, err = await lab.cli("admin-keys", "revoke", lab.ops.record.id)
    assert code == 5 and not out and "NOT known to be revoked" in err and "run it again" in err
    assert left[0] == 10**6 - admin_keys.REVOKE_ATTEMPTS
    assert (await lab.record(lab.ops.record.id)).revoked_at is None


@lab_test
async def test_t_adm_08_an_interrupted_command_never_looks_like_success(lab: Lab) -> None:
    async def interrupted(*_: object, **__: object) -> KeyRecord:
        raise KeyboardInterrupt

    lab.monkeypatch.setattr(KeyService, "revoke_key", interrupted)
    code, out, err = await lab.cli("admin-keys", "revoke", lab.leaked.record.id)
    assert code == 5 and not out and "may or may not have been done" in err


@lab_test
async def test_t_adm_08_rotate_with_no_grace_is_one_transaction(lab: Lab) -> None:
    """The old key is never seen replaced but not revoked."""
    ledger, seen = lab.ledger, []
    assert isinstance(ledger, LedgerEngine)
    real = ledger._run

    async def counted[T](
        make_flow: Callable[[], Flow[T]], *, write: bool = True, slow: bool = False
    ) -> T:
        done = await real(make_flow, write=write, slow=slow)
        if write:
            stored = await lab.gateways[1].ledger.get_key(lab.leaked.record.id)
            assert stored is not None
            seen.append((stored.expires_at is not None, stored.revoked_at is not None))
        return done

    lab.monkeypatch.setattr(ledger, "_run", counted)
    await ledger.rotate_key(
        lab.leaked.record.id, grace_ms=0, pepper=PEPPER, actor="cli", now=NOW_MS, revoke_old=True
    )
    assert seen == [(True, True)]


@lab_test
async def test_t_adm_13_rotating_an_admin_key_on_a_session_scope_ends_in_a_clear_error(
    lab: Lab,
) -> None:
    await lab.session_scope("ses")
    await lab.sql("UPDATE keys SET scope_id = 'ses' WHERE id = :id", id=lab.leaked.record.id)
    path = lab.tmp_path / "s"
    code, _, err = await lab.cli(
        "admin-keys", "rotate", lab.leaked.record.id, "--secrets-file", str(path)
    )
    assert code == 1 and "session scope" in err and "no key was changed" in err
    assert not path.exists() and (await lab.record(lab.leaked.record.id)).revoked_at is None


@lab_test
async def test_t_adm_13_the_cli_lists_every_key_on_a_session_scope(lab: Lab) -> None:
    await lab.session_scope("ses")
    for n in range(502):
        await lab.sql(
            "INSERT INTO keys (id, prefix, secret_hash, scope_id, name, created_at) "
            "VALUES (:id, :id, '!', 'ses', :id, :now)", id=f"k{n:04}", now=n,
        )  # fmt: skip
    code, out, err = await lab.cli("keys", "list", "--on-session", "--json")
    assert code == 0, err
    assert [k["id"] for k in json.loads(out)["data"]] == [f"k{n:04}" for n in range(502)]


@lab_test
async def test_a_key_change_is_seen_at_once_by_the_gateway_that_made_it(lab: Lab) -> None:
    gateway, key = lab.gateways[0], await lab.virtual_key()
    assert not isinstance(await gateway.keys.verify_api(key.secret, NOW_MS), Refusal)
    r = await gateway.call(
        lab.ops.secret, "PATCH", f"/keys/{key.record.id}", json={"limits": {"rpm": 7}}
    )
    assert r.status_code == 200
    principal = await gateway.keys.verify_api(key.secret, NOW_MS)
    assert not isinstance(principal, Refusal) and principal.policy.rpm == 7
