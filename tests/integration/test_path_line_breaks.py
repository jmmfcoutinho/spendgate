"""T-ADM-29: a path with a line break reaches no route, on the admin API, the data plane and the
probes, so it never names a resource under a path other than its own.

Starlette compiles each route to a regular expression ending in `$`, which also matches just
before a final newline: `/admin/v1/scopes/X%0A` was scope X. The answer is the one an unknown path
already gets (FZ-02): `not_found` under `/admin` and `/v1`, Starlette's plain 404 elsewhere.
"""

from pathlib import Path

import httpx
import pytest

from spendgate.gateway.admin import combine
from tests.integration.admin_key_rig import Lab, lab_test
from tests.integration.harness import CHAT, Stack, async_test, open_stack
from tests.integration.test_admin_support import open_admin

BREAKS = ("%0A", "%0D", "%0D%0A", "%0a")


def assert_not_found(response: httpx.Response, where: str) -> None:
    assert response.status_code == 404, (where, response.status_code, response.text)
    assert response.headers["content-type"].startswith("application/json"), where
    assert response.json()["error"]["code"] == "not_found", where


@lab_test
async def test_t_adm_29_a_line_break_after_a_scope_path_reaches_no_admin_operation(
    lab: Lab,
) -> None:
    gateway, key = lab.gateways[0], lab.ops.secret
    scope = await lab.ledger.find_scope("org:acme")
    assert scope is not None
    audit_before = await _audit_rows(lab)
    for ref in (scope.id, "org:acme"):
        for tail in BREAKS:
            where = f"/scopes/{ref}{tail}"
            assert_not_found(await gateway.call(key, "GET", where), where)
            patch = await gateway.call(key, "PATCH", where, json={"display_name": "renamed"})
            assert_not_found(patch, where)
            budgets = f"/scopes/{ref}/budgets{tail}"
            assert_not_found(await gateway.call(key, "GET", budgets), budgets)
            made = await gateway.call(
                key, "POST", budgets, json={"cap": {"amount": "5", "currency": "USD"}}
            )
            assert_not_found(made, budgets)
    after = (await gateway.call(key, "GET", f"/scopes/{scope.id}")).json()
    assert "display_name" not in after and after["budgets"] == []
    assert await _audit_rows(lab) == audit_before
    assert (await gateway.call(key, "GET", f"/scopes/{scope.id}")).status_code == 200  # control


@lab_test
async def test_t_adm_29_a_line_break_anywhere_in_an_admin_path_is_refused_before_any_key_check(
    lab: Lab,
) -> None:
    gateway = lab.gateways[0]
    for where in ("/keys/a%0Ab", "/keys/a%0D", "/status%0A", "/kill-switches/x%0Dy"):
        assert_not_found(await gateway.call("", "GET", where), where)
    assert (await gateway.call("", "GET", "/status")).status_code == 401  # control: key checked


@async_test
async def test_t_adm_29_a_line_break_after_a_data_plane_path_reaches_no_endpoint(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path) as s:
        before = await s.totals()
        body = {
            "model": "alpha",
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "hi"}],
        }
        for tail in BREAKS:
            assert_not_found(await s.post(CHAT + tail, body), CHAT + tail)
            assert_not_found(await s.post(CHAT + tail, body, key="sg-not-a-key"), CHAT + tail)
            models = await s.client.get("/v1/models" + tail, headers=_auth(s))
            assert_not_found(models, "/v1/models" + tail)
        s.assert_no_contact()
        assert await s.totals() == before
        assert (await s.chat()).status_code == 200  # control: the plain path is served


@pytest.mark.parametrize("probe", ["/livez", "/readyz", "/livez/", "/readyz/"])
@async_test
async def test_t_adm_29_a_line_break_after_a_probe_path_gets_the_plain_404(
    tmp_path: Path, probe: str
) -> None:
    async with open_stack(tmp_path) as s:
        assert (await s.client.get(probe)).status_code == 200  # control
        for tail in BREAKS:
            response = await s.client.get(probe + tail)
            assert response.status_code == 404, (probe + tail, response.text)
            assert response.text == "Not Found"


@pytest.mark.parametrize("shared_port", [True, False])
@async_test
async def test_t_adm_29_a_line_break_reaches_nothing_through_either_listener(
    tmp_path: Path, shared_port: bool
) -> None:
    """The admin app alone (its own port) and both apps behind `combine` (one port)."""
    async with open_admin(tmp_path, shared_port=shared_port) as a:
        gateway = a.stack.gateway
        app = combine(gateway.data_app, gateway.admin_app) if shared_port else gateway.admin_app
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw.test") as client:
            auth = {"Authorization": f"Bearer {a.secret}"}
            for where in ("/admin/v1/status", "/admin/v1/keys", "/metrics"):
                assert (await client.get(where, headers=auth)).status_code == 200, where
                response = await client.get(where + "%0A", headers=auth)
                assert response.status_code == 404, (where, response.text)


async def _audit_rows(lab: Lab) -> int:
    rows = await lab.ledger.list_audit(since=0, until=None, actor=None, before=None, limit=500)
    return len(rows)


def _auth(s: Stack) -> dict[str, str]:
    return {"Authorization": f"Bearer {s.secret}"}
