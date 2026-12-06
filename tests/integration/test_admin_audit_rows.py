"""T-ADM-24: an audit row names the request that made the change; a budget's row, its models."""

from tests.integration.admin_key_rig import Lab, lab_test
from tests.integration.harness import NOW_MS
from tests.integration.test_admin_write_authority import CAP, writes


@lab_test
async def test_t_adm_24_every_admin_write_is_stored_with_its_request_id(lab: Lab) -> None:
    call, ops = lab.gateways[0].call, lab.ops.secret
    for (method, _), (path, body) in (await writes(lab)).items():
        r = await call(ops, method, path, json=body)
        assert r.is_success, (method, path, r.text)
        sent = r.headers["x-spendgate-request-id"]
        rows = await lab.ledger.list_audit(since=0, until=None, actor=None, before=None, limit=500)
        assert sent.startswith("sg_adm_")
        assert sent in [row.request_id for row in rows], (method, path)
        shown = (await call(ops, "GET", "/audit?limit=500")).json()["data"]
        assert sent in [entry.get("request_id") for entry in shown], (method, path)


@lab_test
async def test_t_adm_24_a_rotation_stores_its_row_under_its_request(lab: Lab) -> None:
    """A virtual key rotates in place (ADR-0056): one `key.rotate` row on the key, no new key."""
    key = (await lab.virtual_key()).record.id
    r = await lab.gateways[0].call(lab.ops.secret, "POST", f"/keys/{key}/rotate", json={})
    assert r.json()["id"] == key
    rows = await lab.audit(key)
    made = [row.action for row in rows if row.request_id == r.headers["x-spendgate-request-id"]]
    assert made == ["key.rotate"]


@lab_test
async def test_t_adm_24_a_change_no_request_made_names_none(lab: Lab) -> None:
    await lab.ledger.revoke_key(lab.leaked.record.id, actor="cli", now=NOW_MS)
    (row,) = [r for r in await lab.audit(lab.leaked.record.id) if r.action == "key.revoke"]
    assert row.request_id is None
    shown = (await lab.gateways[0].call(lab.ops.secret, "GET", "/audit?limit=500")).json()["data"]
    assert [e for e in shown if e["id"] == row.id and "request_id" not in e]


@lab_test
async def test_t_adm_24_a_budgets_row_says_which_models_it_covers(lab: Lab) -> None:
    await lab.virtual_key()
    call, ops = lab.gateways[0].call, lab.ops.secret
    body = {"cap": CAP, "model_filter": "openai/*"}
    made = (await call(ops, "POST", "/scopes/org:acme/budgets", json=body)).json()["id"]
    await call(ops, "PATCH", f"/budgets/{made}", json={"soft_pct": 50})
    shown = (await call(ops, "GET", "/audit?limit=500")).json()["data"]
    rows = {e["action"]: e for e in shown if e["target"] == f"budget:{made}"}
    assert rows["budget.create"]["after"]["model_filter"] == "openai/*"
    assert rows["budget.set_cap"]["before"]["model_filter"] == "openai/*"
    assert rows["budget.set_cap"]["after"]["model_filter"] == "openai/*"


@lab_test
async def test_t_adm_24_a_local_command_is_a_request_too(lab: Lab) -> None:
    key = (await lab.virtual_key()).record.id
    code, _, err = await lab.cli("keys", "revoke", key)
    assert code == 0, err
    (row,) = [r for r in await lab.audit(key) if r.action == "key.revoke"]
    assert row.actor == "cli" and str(row.request_id).startswith("sg_adm_")
