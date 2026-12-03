"""T-ADM-28: what the ledger cannot store is refused as bad input, the same on both ledgers.

A NUL character is stored by SQLite and breaks the statement on Postgres; a number over 64 bits
broke either. The caller was told the ledger was down (503) or that spendgate failed (500), and a
key with such a session limit could be created and then refused every call.
"""

import base64
import json

from tests.integration.admin_key_rig import Lab, lab_test

BIG, MAX = 2**63, 2**63 - 1
CAP = {"amount": "9", "currency": "USD"}
TOO_MUCH = {"amount": "9223372036.854775808", "currency": "USD"}
MOST = {"amount": "9223372036.854775807", "currency": "USD"}
UNTIL = "2030-01-01T00:00:00Z"
type Case = tuple[str, str, object]


def cursor(*parts: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(parts).encode()).decode().rstrip("=")


async def assert_refused(lab: Lab, cases: list[Case]) -> None:
    for method, path, body in cases:
        kw = {} if body is None else {"json": body}
        r = await lab.gateways[0].call(lab.ops.secret, method, path, **kw)
        assert r.status_code == 400, (method, path, body, r.status_code, r.text)
        assert r.json()["error"]["code"] == "invalid_request", (method, path, body)


async def budget(lab: Lab) -> str:
    await lab.virtual_key()
    r = await lab.gateways[0].call(
        lab.ops.secret, "POST", "/scopes/org:acme/budgets", json={"cap": CAP}
    )
    return str(r.json()["id"])


@lab_test
async def test_t_adm_28_a_nul_character_is_refused_in_every_text(lab: Lab) -> None:
    key, b = (await lab.virtual_key()).record.id, await budget(lab)
    nul = "a\x00b"
    grant = {"amount": CAP, "valid_until": UNTIL, "reason": nul}
    await assert_refused(lab, [
        ("POST", "/scopes", {"path": "org:n", "display_name": nul}),
        ("PATCH", "/scopes/org:acme", {"display_name": nul}),
        ("POST", "/keys", {"scope_id": nul}),
        ("POST", "/keys", {"scope_id": "org:acme", "name": nul}),
        ("POST", "/keys", {"scope_id": "org:acme", "allowed_models": ["x", nul]}),
        ("PATCH", f"/keys/{key}", {"name": nul}),
        ("PATCH", f"/keys/{key}", {"allowed_models": [nul]}),
        ("POST", "/scopes/org:acme/budgets", {"cap": CAP, "note": nul}),
        ("POST", "/scopes/org:acme/budgets", {"cap": CAP, "model_filter": nul}),
        ("PATCH", f"/budgets/{b}", {"note": nul}),
        ("POST", f"/budgets/{b}/grants", grant),
        ("POST", f"/budgets/{b}/ack-overrun", {"reason": nul}),
        ("POST", "/kill-switches", {"target_kind": "global", "reason": nul}),
        ("POST", "/kill-switches", {"target_kind": "key", "target_ref": nul, "reason": "r"}),
    ])  # fmt: skip
    before = await lab.record(key)
    assert before.name == "app" and before.policy.allowed_models is None


@lab_test
async def test_t_adm_28_a_nul_character_is_refused_in_every_path_and_query(lab: Lab) -> None:
    await lab.virtual_key()
    await assert_refused(lab, [
        ("GET", "/scopes/org%00x", None),
        ("GET", "/scopes/org%00x/budgets", None),
        ("GET", "/keys/a%00b", None),
        ("POST", "/keys/a%00b/revoke", None),
        ("DELETE", "/budgets/a%00b", None),
        ("DELETE", "/kill-switches/a%00b", None),
        ("GET", "/calls/a%00b", None),
        ("GET", "/keys?scope_id=a%00b", None),
        ("GET", "/scopes?parent=a%00b", None),
        ("GET", "/usage?scope_id=a%00b", None),
        ("GET", "/usage?by=key&model=a%00b", None),
        ("GET", "/usage?tag=a%3D%00", None),
        ("GET", "/calls?key_id=a%00b", None),
        ("GET", "/audit?actor=a%00b", None),
        ("GET", f"/scopes?cursor={cursor('a' + chr(0))}", None),
        ("GET", f"/audit?cursor={cursor(1, chr(0))}", None),
    ])  # fmt: skip


@lab_test
async def test_t_adm_28_an_amount_over_64_bits_is_refused(lab: Lab) -> None:
    b = await budget(lab)
    await assert_refused(lab, [
        ("POST", "/scopes/org:acme/budgets", {"cap": TOO_MUCH}),
        ("PATCH", f"/budgets/{b}", {"cap": TOO_MUCH}),
        ("POST", f"/budgets/{b}/grants", {"amount": TOO_MUCH, "valid_until": UNTIL, "reason": "r"}),
    ])  # fmt: skip
    r = await lab.gateways[0].call(lab.ops.secret, "PATCH", f"/budgets/{b}", json={"cap": MOST})
    assert r.status_code == 200 and r.json()["cap"] == MOST


@lab_test
async def test_t_adm_28_a_limit_over_64_bits_is_refused(lab: Lab) -> None:
    key = (await lab.virtual_key()).record.id
    limits = ("rpm", "tpm", "max_concurrent", "max_output_tokens", "per_call_ceiling_nano")
    sessions = (
        "budget_nano", "max_steps", "max_seconds", "idle_seconds", "max_new_sessions_per_hour",
    )  # fmt: skip
    cases = list[Case]()
    for group, names in (("limits", limits), ("session_defaults", sessions)):
        for name in names:
            cases.append(("POST", "/keys", {"scope_id": "org:acme", group: {name: BIG}}))
            cases.append(("PATCH", f"/keys/{key}", {group: {name: BIG}}))
    await assert_refused(lab, cases)
    most = {"limits": dict.fromkeys(limits, MAX), "session_defaults": dict.fromkeys(sessions, MAX)}
    r = await lab.gateways[0].call(
        lab.ops.secret, "POST", "/keys", json={"scope_id": "org:acme"} | most
    )
    assert r.status_code == 201, r.text


@lab_test
async def test_t_adm_28_a_cursor_no_list_gave_out_is_refused(lab: Lab) -> None:
    deep = base64.urlsafe_b64encode(b"[" * 20_000).decode()
    paths = ["/usage?by=key", "/keys?limit=1"]
    cases: list[Case] = [("GET", f"{p}&cursor={cursor(n)}", None) for p in paths for n in (BIG, -1)]
    cases += [
        ("GET", f"/calls?cursor={cursor(BIG, 'x', 1)}", None),
        ("GET", f"/calls?cursor={cursor(1, 'x', 10**30)}", None),
        ("GET", f"/audit?cursor={cursor(BIG, 'x')}", None),
        ("GET", f"/audit?cursor={deep}", None),
        ("GET", "/audit?limit=" + "9" * 5_000, None),
    ]
    await assert_refused(lab, cases)


@lab_test
async def test_t_adm_28_a_nul_character_is_refused_in_a_query_parameters_name(lab: Lab) -> None:
    await assert_refused(lab, [("GET", "/scopes?a%00b=1", None), ("GET", "/audit?%00", None)])


@lab_test
async def test_t_adm_28_text_that_is_no_unicode_is_named_as_that(lab: Lab) -> None:
    """Half a surrogate pair: JSON can spell it, no database stores it, and the answer is not the
    codec's own words."""
    half = "\ud800"
    for path in (f"/scopes?cursor={cursor(half)}", f"/calls?cursor={cursor(1, half, 1)}"):
        r = await lab.gateways[0].call(lab.ops.secret, "GET", path)
        assert r.status_code == 400 and r.json()["error"]["message"] == "The cursor is not valid."


@lab_test
async def test_t_adm_28_a_well_formed_cursor_is_a_position(lab: Lab) -> None:
    """Cursors are not signed: one no list returned is answered, with what comes after it."""
    await lab.virtual_key()
    paths = (f"/scopes?cursor={cursor('x' * 99)}", f"/keys?cursor={cursor(MAX)}")
    for path in (*paths, f"/calls?cursor={cursor(MAX, 'a', MAX)}"):
        r = await lab.gateways[0].call(lab.ops.secret, "GET", path)
        assert r.status_code == 200 and r.json()["data"] == [], path
