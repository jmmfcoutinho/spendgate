"""Admin API regressions found by the fuzz targets (see test_regression_allowlists.py)."""

from pathlib import Path

import pytest

from spendgate.core.errors import ErrorCode
from spendgate.gateway.admin_http import ApiError, decode_cursor, encode_cursor, parse_time
from spendgate.ledger.key_types import AdminScope
from tests.fakes import FakeUpstream
from tests.fuzz.test_admin_api import _session_room
from tests.integration.harness import async_test
from tests.integration.test_admin_support import open_admin


@pytest.mark.parametrize("path", ["/admin/v1/scopes/a%0Ab", "/admin/%0A0", "/admin/a%0Ab"])
@async_test
async def test_fz02_newline_in_admin_path_gets_the_error_shape(tmp_path: Path, path: str) -> None:
    async with open_admin(tmp_path, fake=FakeUpstream()) as a:
        response = await a.call("GET", path)
        assert response.status_code == 404
        assert response.headers["content-type"].startswith("application/json")
        assert response.json()["error"]["code"] == "not_found"


# FZ-03 (found at HEAD aec93ec, fixed in the working tree by the concurrent verification work):
# parse_time converted an aware time to UTC with `astimezone`, which raises OverflowError when the
# result leaves years 1..9999, so ?since=0001-01-01T00:00:00+14:00 was a 500. Pinned here.
@pytest.mark.parametrize(
    "raw", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00", "0001-01-01000+0001"]
)
def test_fz03_parse_time_out_of_range_is_an_api_error(raw: str) -> None:
    with pytest.raises(ApiError) as caught:
        parse_time(raw, 1_800_000_000_000, "since")
    assert caught.value.refusal.param == "since"


@async_test
async def test_fz03_out_of_range_since_is_a_400_over_http(tmp_path: Path) -> None:
    async with open_admin(tmp_path, fake=FakeUpstream()) as a:
        response = await a.call(
            "GET", "/admin/v1/usage", params={"since": "0001-01-01T00:00:00+14:00"}
        )
        assert response.status_code == 400


@async_test
async def test_fz02_newline_in_data_plane_path_gets_the_error_shape(tmp_path: Path) -> None:
    from tests.integration.harness import open_stack  # noqa: PLC0415

    async with open_stack(tmp_path) as s:
        for path in ("/v1/a%0Ab", "/v1/models/a%0Ab", "/v1/%0A"):
            response = await s.client.get(path, headers={"Authorization": f"Bearer {s.secret}"})
            assert response.status_code == 404, path
            assert response.json()["error"]["code"] == "not_found"
        outside = await s.client.get("/elsewhere%0Ax")
        assert outside.status_code == 404  # outside /v1 keeps Starlette's plain answer


# FZ-05 (weekly fuzz run 46811570137, seed 20261119, at 63f0235) was a fault in the fuzz oracle,
# not in the product: since 0.5.0 (ADR-0030) a `keys:write` key without `budgets:write` that sets
# or raises what sessions may spend gets `forbidden` naming the field, and the oracle still said a
# key holding the operation's scope never gets 403. The product side is guarded deterministically
# by T-ADM-06 (tests/integration/test_admin_spend_room.py); here, the shrunk case, the PATCH side,
# and the oracle's own rule, so it cannot drift from the documented one unnoticed again.
_FZ05_BODY = {
    "name": "",
    "expires_at": "2000-01-01T00:00:00+00:00",
    "session_defaults": {"budget_nano": 1},
}


@async_test
async def test_fz05_keys_write_alone_cannot_create_a_key_with_a_session_budget(
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path, fake=FakeUpstream()) as a:
        keys_only = await a.admin_key(AdminScope.KEYS_WRITE)
        body = {"scope_id": a.stack.scope.id, **_FZ05_BODY}
        error = await a.error("POST", "/admin/v1/keys", 403, key=keys_only, json=body)
        assert (error["code"], error["param"]) == ("forbidden", "session_defaults.budget_nano")
        await a.ok("POST", "/admin/v1/keys", 201, json=body)  # the all-scope key may


@async_test
async def test_fz05_keys_write_alone_may_keep_but_not_raise_a_session_budget(
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path, fake=FakeUpstream()) as a:
        keys_only = await a.admin_key(AdminScope.KEYS_WRITE)
        body = {"scope_id": a.stack.scope.id, "session_defaults": {"budget_nano": 5}}
        url = f"/admin/v1/keys/{(await a.ok('POST', '/admin/v1/keys', 201, json=body))['id']}"
        higher = {"session_defaults": {"budget_nano": 6}}
        error = await a.error("PATCH", url, 403, key=keys_only, json=higher)
        assert (error["code"], error["param"]) == ("forbidden", "session_defaults.budget_nano")
        same = {"session_defaults": {"budget_nano": 5}}
        kept = await a.ok("PATCH", url, 200, key=keys_only, json=same)
        assert kept["session_defaults"] == {"budget_nano": 5, "max_new_sessions_per_hour": 60}


_B, _R = "session_defaults.budget_nano", "session_defaults.max_new_sessions_per_hour"
_KEPT = {"budget_nano": 5, "max_new_sessions_per_hour": 10}  # as a GET shows a stored key
_UNBOUNDED = {"budget_nano": 5, "max_new_sessions_per_hour": None}


def _sd(**fields: object) -> dict[str, object]:
    return {"session_defaults": fields}


@pytest.mark.parametrize(
    ("stored", "body", "field"),
    [
        # Nothing sent: an omitted session_defaults keeps the stored one; null clears it.
        (None, {}, None),
        (_KEPT, {"name": "x"}, None),
        (None, {"session_defaults": None}, None),
        (_KEPT, {"session_defaults": None}, None),
        # Against the baseline (a create, or a key without defaults): no budget, 60 an hour.
        (None, _sd(), None),
        (None, _sd(max_steps=3), None),
        (None, _sd(budget_nano=0), _B),
        (None, _sd(max_new_sessions_per_hour=60), None),
        (None, _sd(max_new_sessions_per_hour=61), _R),
        (None, _sd(max_new_sessions_per_hour=None), _R),
        # Against stored defaults: lower and same pass, higher is refused; a missing rate is 60.
        (_KEPT, _sd(budget_nano=4, max_new_sessions_per_hour=9), None),
        (_KEPT, _sd(budget_nano=5, max_new_sessions_per_hour=10), None),
        (_KEPT, _sd(budget_nano=6, max_new_sessions_per_hour=10), _B),
        (_KEPT, _sd(budget_nano=5, max_new_sessions_per_hour=11), _R),
        (_KEPT, _sd(budget_nano=5), _R),
        (_KEPT, _sd(max_new_sessions_per_hour=1), None),
        # Stored unbounded: the rate cannot be raised any further.
        (_UNBOUNDED, _sd(budget_nano=5, max_new_sessions_per_hour=None), None),
        (_UNBOUNDED, _sd(max_new_sessions_per_hour=10**6), None),
        # Budget is named before rate when both widen.
        (None, _sd(budget_nano=1, max_new_sessions_per_hour=None), _B),
        (_KEPT, _sd(budget_nano=6, max_new_sessions_per_hour=11), _B),
        # Wrong types widen nothing: the strict models refuse the body (400) first.
        (None, _sd(budget_nano=True), None),
        (None, _sd(budget_nano="5"), None),
        (None, _sd(budget_nano=5.0), None),
        (None, _sd(max_new_sessions_per_hour="100"), None),
        (None, {"session_defaults": [1]}, None),
        (None, ["session_defaults"], None),
    ],
)
def test_fz05_the_oracle_names_the_field_that_widens_session_room(
    stored: object, body: object, field: str | None
) -> None:
    assert _session_room(stored, body) == field


# The admin_parsers cursor round trip (SPENDGATE_FUZZ_SEED=20261203, shrunk to `[-1]`): no list
# hands out a negative position, so such a cursor is not well formed and is refused (T-ADM-28,
# docs/protocol.md section 6). The other edges of the same rule beside it.
@pytest.mark.parametrize(
    "parts", [(-1,), (2**63,), ("a\x00",), ("\ud800",), (1, "x", -1), (2**63 - 1, "\udfff", 0)]
)
def test_t_adm_28_a_cursor_no_list_could_make_is_refused(parts: tuple[int | str, ...]) -> None:
    with pytest.raises(ApiError) as caught:
        decode_cursor(encode_cursor(*parts), tuple(type(p) for p in parts))
    assert caught.value.refusal.code is ErrorCode.INVALID_REQUEST
    assert caught.value.refusal.param == "cursor"


@pytest.mark.parametrize("parts", [(0,), (2**63 - 1,), ("x",), (2**63 - 1, "\u00e9", 0)])
def test_t_adm_28_a_cursor_a_list_could_make_round_trips(parts: tuple[int | str, ...]) -> None:
    assert decode_cursor(encode_cursor(*parts), tuple(type(p) for p in parts)) == parts
