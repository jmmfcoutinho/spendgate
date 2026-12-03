"""What can stop an admin key, and what cannot (ADR-0040, threat model C-04).

T-ADM-09: no admin key lists, reads, changes, stops or mints another through the admin API.
T-ADM-10: a kill switch that names an admin key is refused, with the command that works; a global
switch never takes away the admin API that lifts it. T-ADM-12: a request authenticated before a
revoke and finished after it writes nothing.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest

from spendgate.cli.client import Client, CliError
from spendgate.cli.commands import COMMANDS
from spendgate.cli.entry import build_parser
from spendgate.core.policy import KillSwitch, KillTarget
from spendgate.gateway.admin import OPERATIONS
from spendgate.ledger.keys import CACHE_TTL_MS
from tests.contract.rig import T0, Rig, workdir_location
from tests.integration.admin_key_rig import ALL, BASE, Lab, Process, lab_test
from tests.integration.harness import NOW_MS

ADVICE = "spendgate admin-keys revoke KEY_ID --local"


async def remote(
    lab: Lab, *argv: str, key: str | None = None
) -> tuple[dict[str, object] | None, str]:
    """A command over the admin API, as without `--local`: its data, or None and the error."""
    args = build_parser().parse_args(argv)
    headers = {"Authorization": f"Bearer {key or lab.ops.secret}"}
    client = lab.gateways[0].client
    client.headers.update(headers)
    try:
        command = COMMANDS[f"{args.command} {args.action}"]
        return (await command(Client(client), args))[0], ""
    except CliError as exc:
        return None, str(exc)


# --- T-ADM-09 --------------------------------------------------------------------------------


@lab_test
async def test_t_adm_09_no_admin_key_reaches_another_through_the_admin_api(lab: Lab) -> None:
    """The leaked key holds every scope and turns on the operator's."""
    before = await lab.admin_keys()
    target, gateway = lab.ops.record, lab.gateways[0]
    for method, path, body in (
        ("GET", f"/keys/{target.id}", None),
        ("POST", f"/keys/{target.id}/revoke", None),
        ("POST", f"/keys/{target.id}/rotate", {"grace_seconds": 0}),
        ("PATCH", f"/keys/{target.id}", {"expires_at": "2020-01-01T00:00:00Z"}),
        ("PATCH", f"/keys/{target.id}", {"expires_at": None, "name": "mine"}),
        ("GET", f"/keys/{target.prefix}", None),
        ("POST", f"/keys/{target.prefix}/revoke", None),
        ("GET", "/admin-keys", None),
        ("POST", f"/admin-keys/{target.id}/revoke", None),
    ):
        r = await gateway.call(lab.leaked.secret, method, path, json=body)
        assert r.status_code == 404, (method, path, r.text)
    listed = await gateway.call(lab.leaked.secret, "GET", "/keys?include_revoked=true")
    assert listed.json()["data"] == []
    scope = target.scope_id
    mint: list[dict[str, object]] = [{"admin_scopes": ["keys:write"]}, {"kind": "admin"}]
    for extra in mint:
        r = await gateway.call(
            lab.leaked.secret, "POST", "/keys", json={"scope_id": scope, **extra}
        )
        assert r.status_code == 400
    assert await lab.admin_keys() == before and await lab.use(lab.ops.secret) == (200, 200)


def test_t_adm_09_the_admin_api_has_no_admin_key_operation() -> None:
    assert not [op for op in OPERATIONS if "admin" in op.path]


@lab_test
async def test_t_adm_09_admin_keys_commands_need_local_and_send_no_request(lab: Lab) -> None:
    lab.monkeypatch.setenv("SPENDGATE_ADMIN_KEY", lab.ops.secret)

    def no_network(*_: object, **__: object) -> None:
        raise AssertionError("an admin-keys command made an HTTP client")

    lab.monkeypatch.setattr("spendgate.cli.entry.httpx.AsyncClient", no_network)
    for argv in (
        ("list",), ("revoke", lab.leaked.record.id), ("rotate", lab.leaked.record.id),
        ("expire", lab.leaked.record.id, "--at", "1d"),
    ):  # fmt: skip
        code, _, err = await lab.cli("admin-keys", *argv, local=False)
        assert code == 2 and "add --local" in err
    assert (await lab.cli("admin-keys", "revoke", lab.leaked.record.id))[0] == 0


@lab_test
async def test_t_adm_09_the_virtual_key_commands_name_the_command_that_works(lab: Lab) -> None:
    key = lab.leaked.record.id
    for argv in (("revoke", key), ("rotate", key), ("update", key, "--rpm", "1")):
        data, err = await remote(lab, "keys", *argv)
        assert data is None and err.startswith("not_found") and "spendgate admin-keys" in err
        code, _, err = await lab.cli("keys", *argv)
        assert code == 1 and "spendgate admin-keys" in err and "--local" in err
    assert await lab.record(key) == lab.leaked.record


# --- T-ADM-10 --------------------------------------------------------------------------------


@lab_test
async def test_t_adm_10_a_kill_switch_on_an_admin_key_is_refused_and_says_what_works(
    lab: Lab,
) -> None:
    key = lab.leaked.record.id
    body = {"target_kind": "key", "target_ref": key, "reason": "leaked"}
    r = await lab.gateways[0].call(lab.ops.secret, "POST", "/kill-switches", json=body)
    assert r.status_code == 400
    error = r.json()["error"]
    assert error["code"] == "invalid_request" and ADVICE in error["message"]
    data, err = await remote(lab, "kill", "on", "--key", key, "--reason", "leaked")
    assert data is None and ADVICE in err
    code, out, err = await lab.cli("kill", "on", "--key", key, "--reason", "leaked")
    assert code == 1 and ADVICE in err and "engaged" not in out
    # A leaked key cannot use it on the operator's either, and nothing was stored or audited.
    body["target_ref"] = lab.ops.record.id
    r = await lab.gateways[0].call(lab.leaked.secret, "POST", "/kill-switches", json=body)
    assert r.status_code == 400
    assert await lab.ledger.list_kill_switches() == ()
    rows = await lab.ledger.list_audit(since=0, until=None, actor=None, before=None, limit=500)
    assert not [row for row in rows if row.action == "kill.set"]
    # A virtual key's switch works as before.
    virtual = (await lab.virtual_key()).record.id
    assert (await lab.cli("kill", "on", "--key", virtual, "--reason", "r"))[0] == 0


@pytest.mark.parametrize(
    "adapter", ["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)]
)
def test_t_adm_10_the_ledger_itself_refuses_it_whoever_calls(
    adapter: str, tmp_path: Path, new_id: Callable[[], str], request: pytest.FixtureRequest
) -> None:
    if adapter == "postgres":
        request.getfixturevalue("postgres_url")
    rig = Rig(adapter, workdir_location(adapter, tmp_path), new_id)
    try:
        w = rig.world("10")
        made = rig.run(
            rig.ledger.create_admin_key(w.scope.id, "ops", ALL, pepper=b"x" * 16, actor="a", now=T0)
        )
        switch = KillSwitch(KillTarget.KEY, made.record.id)
        with pytest.raises(ValueError, match="admin-keys revoke"):
            rig.run(rig.ledger.engage_kill_switch(switch, actor="a", reason="r", now=T0))
        assert rig.run(rig.ledger.active_kill_switches()) == ()
        virtual = KillSwitch(KillTarget.KEY, w.key.id)
        rig.run(rig.ledger.engage_kill_switch(virtual, actor="a", reason="r", now=T0))
        assert rig.run(rig.ledger.active_kill_switches()) == (virtual,)
    finally:
        rig.close()


@lab_test
async def test_t_adm_10_a_global_or_scope_switch_leaves_the_admin_api_that_lifts_it(
    lab: Lab,
) -> None:
    gateway, ops = lab.gateways[0], lab.ops.secret
    ids = []
    for target in (
        {"target_kind": "global"},
        {"target_kind": "scope", "target_ref": "org:spendgate-admin"},
    ):
        body = {**target, "reason": "incident"}
        r = await gateway.call(ops, "POST", "/kill-switches", json=body)
        assert r.status_code == 201
        ids.append(r.json()["id"])
    lab.pass_ttl()
    for switch_id in ids:
        assert (await gateway.call(ops, "DELETE", f"/kill-switches/{switch_id}")).status_code == 204
    assert await lab.ledger.list_kill_switches() == ()


# --- T-ADM-12 --------------------------------------------------------------------------------


class Stalled:
    """A request whose headers were accepted and whose body is still on its way."""

    def __init__(self, gateway: Process, key: str, method: str, path: str, body: bytes) -> None:
        self._opened, self._go = asyncio.Event(), asyncio.Event()
        self._body = body
        headers = {"Authorization": f"Bearer {key}"}
        call = gateway.client.request(method, BASE + path, headers=headers, content=self._chunks())
        self._task = asyncio.create_task(call)

    async def _chunks(self) -> AsyncIterator[bytes]:
        yield b" "
        self._opened.set()  # asked for more: the gateway is past authentication, reading the body
        await self._go.wait()
        yield self._body

    async def opened(self) -> "Stalled":
        """Reading the body, or already answered by a handler that never asked for it."""
        opened = asyncio.create_task(self._opened.wait())
        await asyncio.wait({opened, self._task}, return_when=asyncio.FIRST_COMPLETED)
        opened.cancel()
        return self

    async def finish(self) -> httpx.Response:
        self._go.set()
        return await self._task


@lab_test
async def test_t_adm_12_a_request_opened_before_the_revoke_writes_nothing_after_it(
    lab: Lab,
) -> None:
    virtual = (await lab.virtual_key()).record.id
    scope = lab.leaked.record.scope_id.encode()
    writes = (
        ("POST", "/keys", b'{"scope_id": "%s"}' % scope),
        ("POST", "/scopes", b'{"path": "org:evil"}'),
        ("POST", f"/keys/{virtual}/rotate", b"{}"),
        ("PATCH", f"/keys/{virtual}", b'{"name": "mine"}'),
        ("POST", "/kill-switches", b'{"target_kind": "global", "reason": "x"}'),
        ("POST", "/scopes/org:acme/budgets", b'{"cap": {"amount": "9", "currency": "USD"}}'),
    )
    gateway = lab.gateways[0]
    opened = [
        await Stalled(gateway, lab.leaked.secret, *write).opened() for write in writes
    ]  # fmt: skip
    await lab.admin("revoke", lab.leaked.record.id)
    lab.clock.advance(CACHE_TTL_MS)
    for request in opened:
        r = await request.finish()
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthorized"
    rows = await lab.ledger.list_audit(
        since=0, until=None, actor=lab.leaked.record.id, before=None, limit=10
    )
    assert rows == ()
    # The same request from a live key still works, however slow its body is.
    slow = await Stalled(gateway, lab.ops.secret, *writes[0]).opened()
    lab.clock.advance(3_600_000)
    assert (await slow.finish()).status_code == 201


@lab_test
async def test_t_adm_12_a_request_opened_before_the_expiry_writes_nothing_after_it(
    lab: Lab,
) -> None:
    key, gateway = lab.leaked, lab.gateways[0]
    await lab.admin("expire", key.record.id, "--at", "2026-11-17T00:01:00Z")
    assert (await lab.record(key.record.id)).expires_at == NOW_MS + 60_000
    slow = await Stalled(
        gateway, key.secret, "POST", "/scopes", b'{"path": "org:evil"}'
    ).opened()  # fmt: skip
    lab.clock.advance(60_000)
    assert (await slow.finish()).status_code == 401
    assert await lab.ledger.find_scope("org:evil") is None
