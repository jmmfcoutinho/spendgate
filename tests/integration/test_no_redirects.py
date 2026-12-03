"""T-ADM-27: no answer sends a client where its own Host header says.

The router answered a path with a slash too many by a redirect to `http://<Host>/...`, on both
ports and without a key. The probes and the metrics now answer it themselves, so a probe that is
configured with the slash keeps working; nothing redirects.
"""

from pathlib import Path

import httpx
import pytest

from spendgate.gateway.admin import combine, create_admin_app
from spendgate.gateway.admin_http import AdminContext
from spendgate.gateway.compose import build_gateway
from spendgate.gateway.metrics import Metrics
from tests.integration.admin_key_rig import Lab, lab_test
from tests.integration.harness import async_test, open_stack

EVIL = {"Host": "evil.example"}


@pytest.mark.parametrize("path", ["/livez", "/readyz"])
@async_test
async def test_t_adm_27_a_probe_with_a_slash_is_answered_not_redirected(
    tmp_path: Path, path: str
) -> None:
    async with open_stack(tmp_path) as s:
        answers = [await s.client.get(p, headers=EVIL) for p in (path, path + "/")]
        assert [r.status_code for r in answers] == [200, 200]
        assert answers[0].json() == answers[1].json()


@async_test
async def test_t_adm_27_the_data_port_redirects_no_path(tmp_path: Path) -> None:
    async with open_stack(tmp_path) as s:
        for path in ("//livez", "/livez//", "/v1/models/", "/v1/", "/nope/", "/metrics/", "/v1"):
            for method in ("GET", "POST"):
                r = await s.client.request(method, path, headers=EVIL)
                assert not r.is_redirect and "location" not in r.headers, (method, path)
                assert "evil.example" not in r.text


@lab_test
async def test_t_adm_27_the_admin_app_redirects_no_path(lab: Lab) -> None:
    for shared, open_to_all in ((False, 200), (True, 401)):
        ctx = lab.context(lab.gateways[0])
        full = AdminContext(ctx.ledger, ctx.keys, ctx.settings, ctx.now, 0, Metrics())
        app = create_admin_app(full, shared_port=shared)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw.test") as http:
            for path in ("/metrics", "/metrics/"):  # the slash is no way around the key
                assert (await http.get(path, headers=EVIL)).status_code == open_to_all
            for path in ("/admin/", "/admin", "/admin/v1/keys/", "/admin/v1/status/", "/nope/"):
                r = await http.get(path, headers=EVIL)
                assert not r.is_redirect and "location" not in r.headers, path
                assert "evil.example" not in r.text


@lab_test
async def test_t_adm_27_one_port_answers_the_slash_as_it_does_without(lab: Lab) -> None:
    """The shared port, the default, sends each path to one of the two apps."""
    async with httpx.AsyncClient() as upstream:
        keys = lab.gateways[0].keys
        gw = build_gateway(lab.settings, lab.ledger, keys, upstream, metrics=Metrics())
        transport = httpx.ASGITransport(app=combine(gw.data_app, gw.admin_app))
        async with httpx.AsyncClient(transport=transport, base_url="http://gw.test") as http:
            for headers in ({}, {"Authorization": f"Bearer {lab.ops.secret}"}):
                for path in ("/metrics", "/livez", "/readyz"):
                    plain = await http.get(path, headers=headers)
                    slash = await http.get(path + "/", headers=headers)
                    assert (
                        slash.status_code
                        == plain.status_code
                        == (401 if path == "/metrics" and not headers else 200)
                    ), path
