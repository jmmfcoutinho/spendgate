"""M-24 over HTTP: nesting sessions end to end, and the stream watch's own walk.

T-ADM-13: an admin key with `keys:write` alone cannot put a key on a session scope.
"""

from dataclasses import replace
from pathlib import Path

import pytest

from spendgate.core.policy import KillTarget
from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.key_types import AdminScope
from spendgate.ledger.port import LedgerError, MoneyLedger, ScopeRow
from spendgate.ledger.sql import KEY_INSERT, Flow, q
from tests.fakes.ledger import MoneyLedgerProxy
from tests.integration.harness import CHAT, async_test, open_stack
from tests.integration.stream_rig import AsgiCall
from tests.integration.test_admin_spend_room import BASE, PATH, chat_as
from tests.integration.test_admin_support import open_admin
from tests.integration.test_gateway_stream_stops import SESSION, beat, engage
from tests.integration.test_gateway_streaming import BODY, gated

SESSIONS: tuple[dict[str, object], ...] = ({}, {"session_defaults": {}})


@async_test
async def test_t_adm_13_m24_keys_write_cannot_nest_sessions_past_an_org_kill_switch(
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path) as a:
        keys = await a.admin_key(AdminScope.KEYS_WRITE)
        body = {"scope_id": PATH, "session_defaults": {}}
        first = await a.ok("POST", f"{BASE}/keys", 201, key=keys, json=body)
        assert await chat_as(a, str(first["secret"]), "s") == 200
        path = f"{PATH}/session:{first['id']}:s"
        session = await a.ok("GET", f"{BASE}/scopes/{path.replace('/', '%2F')}")
        for ref in (path, session["id"]):  # by path or by id, with or without sessions of its own
            for extra in SESSIONS:
                err = await a.error(
                    "POST", f"{BASE}/keys", 400, key=keys, json={"scope_id": ref, **extra}
                )
                assert err["code"] == "invalid_request" and "session scope" in str(err["message"])
        kill = {"target_kind": "scope", "target_ref": "org:acme", "reason": "stop"}
        await a.ok("POST", f"{BASE}/kill-switches", 201, json=kill)
        fresh = await a.ok("POST", f"{BASE}/keys", 201, key=keys, json=body)
        for secret in (first["secret"], fresh["secret"]):
            assert await chat_as(a, str(secret)) == 503
            assert await chat_as(a, str(secret), "t") == 503


@async_test
async def test_t_adm_13_the_api_lists_and_revokes_keys_on_session_scopes(tmp_path: Path) -> None:
    async with open_admin(tmp_path, session_defaults=SessionDefaults()) as a:
        assert await chat_as(a, a.stack.secret, "s") == 200
        scopes = await a.ok("GET", f"{BASE}/scopes", params={"kind": "session"})
        scope_id = scopes["data"][0]["id"]  # type: ignore[index]

        def row() -> Flow[None]:
            yield q(KEY_INSERT, id="legacy", scope_id=scope_id, now=0)

        await a.stack.ledger._run(row)
        listed = await a.ok("GET", f"{BASE}/keys", params={"on_session": "true"})
        assert [k["id"] for k in listed["data"]] == ["legacy"]  # type: ignore[attr-defined]
        assert (await a.ok("POST", f"{BASE}/keys/legacy/revoke"))["revoked"] is True
        await a.error("POST", f"{BASE}/keys/legacy/rotate", 409)  # revoked


class Cut(MoneyLedgerProxy):
    """A ledger whose scopes have a parent that is not there, or whose org is its own parent."""

    def __init__(self, inner: MoneyLedger, *, endless: bool) -> None:
        super().__init__(inner)
        self.endless = endless

    async def get_scope(self, scope_id: str) -> ScopeRow | None:
        row = await self.inner.get_scope(scope_id)
        if row is None or self.endless != (row.parent_id is None):
            return row
        return replace(row, parent_id=row.id if self.endless else "gone")


@pytest.mark.parametrize("endless", [False, True], ids=["cut-short", "cycle"])
@async_test
async def test_m24_a_stream_is_watched_on_the_whole_chain_its_hold_was_admitted_on(
    tmp_path: Path, endless: bool
) -> None:
    """Never on a chain walked later: here every later walk would miss the org."""

    def wrap(ledger: MoneyLedger) -> MoneyLedger:
        return Cut(ledger, endless=endless)

    async with gated(tmp_path, wrap_ledger=wrap) as (s, up):
        call = await AsgiCall(s.app, CHAT, BODY, s.secret).start()
        assert call.status == 200 and s.scope.parent_id is not None
        await engage(s, KillTarget.SCOPE, s.scope.parent_id)
        await beat(s)
        assert "kill switch" in (await call.read_all()).decode()
        await call.finish()
        assert up.streams[0].closed


@async_test
async def test_m24_a_stream_whose_session_row_is_gone_does_not_run_unclocked(
    tmp_path: Path,
) -> None:
    class NoSession(MoneyLedgerProxy):
        async def get_scope(self, scope_id: str) -> ScopeRow | None:
            row = await self.inner.get_scope(scope_id)
            return None if row is not None and row.kind.value == "session" else row

    defaults = SessionDefaults(max_seconds=60)
    async with gated(tmp_path, wrap_ledger=NoSession, session_defaults=defaults) as (s, up):
        call = await AsgiCall(s.app, CHAT, BODY, s.secret, SESSION).start()
        await call.read_all()
        await call.finish()
        assert call.status == 503 and up.requests == []


@async_test
async def test_m24_the_chain_walk_of_the_closer_refuses_a_missing_link(tmp_path: Path) -> None:
    async with open_stack(tmp_path, wrap_ledger=lambda led: Cut(led, endless=False)) as s:
        with pytest.raises(LedgerError):
            await s.pipeline._closer._chain(s.scope.id)
        assert await s.pipeline._closer.remaining(s.scope.id) is None
