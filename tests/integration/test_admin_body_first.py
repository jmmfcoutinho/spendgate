"""An admin handler acts on what is true once the body has arrived (ADR-0041).

T-ADM-16: no time a handler uses is older than its body, so a request held open cannot revive an
expired key, date its audit row back or start a grant in the past. T-ADM-17: the body must arrive
within `server.body_read_timeout_seconds`, and a stalled one writes nothing.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace

import httpx

from spendgate.gateway.admin import OPERATIONS, create_admin_app
from tests.integration.admin_key_rig import BASE, Lab, Process, lab_test
from tests.integration.harness import NOW_MS
from tests.integration.test_admin_key_authority import Stalled

HOUR = 3_600_000


def started(gateway: Process, key: str, method: str, path: str, body: object) -> Stalled:
    return Stalled(gateway, key, method, path, json.dumps(body).encode())


@lab_test
async def test_t_adm_16_a_body_that_arrives_late_cannot_revive_an_expired_key(lab: Lab) -> None:
    gateway, ops = lab.gateways[0], lab.ops.secret
    await lab.virtual_key()
    made = await gateway.call(
        ops, "POST", "/keys",
        json={"scope_id": "org:acme", "expires_at": "2026-11-17T01:00:00Z"},
    )  # fmt: skip
    key = made.json()["id"]
    late = [
        await started(gateway, ops, "PATCH", f"/keys/{key}", body).opened()
        for body in ({"expires_at": None}, {"expires_at": "2030-01-01T00:00:00Z"})
    ]
    lab.clock.advance(2 * HOUR)
    for request in late:
        assert (await request.finish()).status_code == 409
    assert (await lab.record(key)).expires_at == NOW_MS + HOUR


@lab_test
async def test_t_adm_16_every_write_is_dated_when_its_body_arrived(lab: Lab) -> None:
    gateway, ops = lab.gateways[0], lab.ops.secret
    virtual = (await lab.virtual_key()).record
    budget = (
        await gateway.call(
            ops, "POST", "/scopes/org:acme/budgets",
            json={"cap": {"amount": "9", "currency": "USD"}},
        )
    ).json()["id"]  # fmt: skip
    cap = {"amount": "9", "currency": "USD"}
    grant = {"amount": cap, "valid_until": "2030-01-01T00:00:00Z", "reason": "r"}
    bodies: dict[tuple[str, str], tuple[str, object]] = {
        ("POST", "/scopes"): ("/scopes", {"path": "org:late"}),
        ("PATCH", "/scopes/{scope_id:path}"): ("/scopes/org:acme", {"display_name": "x"}),
        ("POST", "/scopes/{scope_id:path}/budgets"): ("/scopes/org:acme/budgets", {"cap": cap}),
        ("POST", "/keys"): ("/keys", {"scope_id": "org:acme"}),
        ("PATCH", "/keys/{key_id}"): (f"/keys/{virtual.id}", {"name": "x"}),
        ("POST", "/keys/{key_id}/rotate"): (f"/keys/{virtual.id}/rotate", {}),
        ("POST", "/keys/{key_id}/revoke"): (f"/keys/{virtual.id}/revoke", {}),
        ("PATCH", "/budgets/{budget_id}"): (f"/budgets/{budget}", {"soft_pct": 50}),
        ("POST", "/budgets/{budget_id}/grants"): (f"/budgets/{budget}/grants", grant),
        ("POST", "/budgets/{budget_id}/ack-overrun"): (
            f"/budgets/{budget}/ack-overrun", {"reason": "r"},
        ),
        ("POST", "/kill-switches"): (
            "/kill-switches", {"target_kind": "global", "reason": "r"},
        ),
        ("DELETE", "/budgets/{budget_id}"): (f"/budgets/{budget}", {}),
    }  # fmt: skip
    writes = {(op.method, op.path) for op in OPERATIONS if op.method != "GET"}
    assert writes - set(bodies) == {("DELETE", "/kill-switches/{switch_id}")}  # below
    for path, body in bodies.values():
        method = next(m for (m, _), v in bodies.items() if v[0] == path and v[1] == body)
        request = await started(gateway, ops, method, path, body).opened()
        lab.clock.advance(HOUR)
        await _dated_now(lab, await request.finish())
    (switch,) = await lab.ledger.list_kill_switches()
    request = await started(gateway, ops, "DELETE", f"/kill-switches/{switch.id}", {}).opened()
    lab.clock.advance(HOUR)
    await _dated_now(lab, await request.finish())


async def _dated_now(lab: Lab, response: httpx.Response) -> None:
    assert response.status_code < 300, (response.request.url, response.text)
    rows = await lab.ledger.list_audit(since=0, until=None, actor=None, before=None, limit=1)
    assert rows[0].at == lab.clock.now(), response.request.url
    if "valid_from" in response.text:
        grant = response.json()
        assert grant["valid_from"] == grant["created_at"]


@lab_test
async def test_t_adm_16_a_key_expiring_while_a_body_without_a_reader_arrives_is_refused(
    lab: Lab,
) -> None:
    """A handler that takes no body (revoke, DELETE) is checked after it all the same."""
    virtual = (await lab.virtual_key()).record.id
    request = await started(
        lab.gateways[0], lab.leaked.secret, "POST", f"/keys/{virtual}/revoke", {}
    ).opened()
    await lab.admin("revoke", lab.leaked.record.id)
    lab.pass_ttl()
    assert (await request.finish()).status_code == 401
    assert (await lab.record(virtual)).revoked_at is None


@lab_test
async def test_t_adm_17_a_body_that_stops_arriving_is_refused_and_writes_nothing(lab: Lab) -> None:
    gateway = lab.gateways[0]
    assert lab.settings.config.server.body_read_timeout_seconds == 30
    ctx = replace(lab.context(gateway), body_timeout=0.05)
    app = create_admin_app(ctx, shared_port=True)

    async def stalls() -> AsyncIterator[bytes]:
        yield b'{"path": "org:ev'
        await asyncio.Event().wait()

    headers = {"Authorization": f"Bearer {lab.ops.secret}"}
    async with (
        asyncio.timeout(10),  # far above the deadline set here, far below any other
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gw.test", headers=headers
        ) as client,
    ):
        for method, path in (("POST", "/scopes"), ("GET", "/keys"), ("DELETE", "/budgets/b")):
            r = await client.request(method, BASE + path, content=stalls())
            assert r.status_code == 408, path
            assert r.json()["error"]["code"] == "invalid_request"
        unknown = httpx.Headers({"Authorization": "Bearer sga-unknown"})
        r = await client.post(BASE + "/scopes", content=stalls(), headers=unknown)
        assert r.status_code == 401  # refused unread: a caller without a key cannot stall
    assert await lab.ledger.find_scope("org:evil") is None
    assert lab.context(gateway).body_timeout_seconds == 30


@lab_test
async def test_t_adm_17_a_body_over_the_limit_is_still_refused(lab: Lab) -> None:
    big = b'{"path": "' + b"x" * 1_048_577 + b'"}'
    r = await lab.gateways[0].call(lab.ops.secret, "POST", "/scopes", content=big)
    assert r.status_code == 413 and r.json()["error"]["code"] == "request_too_large"
