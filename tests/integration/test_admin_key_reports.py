"""T-ADM-22: what an `admin-keys` command says is what it did, whatever goes wrong around it."""

import io
import json
import os
import sys
from typing import Any

import pytest

from spendgate.cli import admin_keys, main, serve
from spendgate.config import Settings
from spendgate.ledger.key_types import KeyKind, KeyRecord
from spendgate.ledger.keys import KeyService
from spendgate.ledger.port import LedgerUnavailable, NotAuthorisedError
from tests.integration.admin_key_rig import Lab, lab_test
from tests.integration.harness import NOW_MS


class ClosedPipe(io.StringIO):
    def write(self, _: str) -> int:
        raise BrokenPipeError


def busy(lab: Lab, times: int) -> None:
    """The ledger cannot take the first `times` revokes."""
    real, left = KeyService.revoke_key, [times]

    async def revoke(self: KeyService, key_id: str, *, actor: str, now: int) -> KeyRecord:
        if left[0]:
            left[0] -= 1
            raise LedgerUnavailable("ledger error: canceling statement due to lock timeout")
        return await real(self, key_id, actor=actor, now=now)

    lab.monkeypatch.setattr(KeyService, "revoke_key", revoke)
    lab.monkeypatch.setattr(admin_keys, "REVOKE_PAUSE_S", 0)


@lab_test
async def test_t_adm_22_a_closed_stderr_does_not_stop_the_revoke(lab: Lab) -> None:
    """The note that it tries again is for a person; nobody reading it must not end the trying."""
    busy(lab, 3)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "stderr", ClosedPipe())
        code, out, _ = await lab.cli("admin-keys", "revoke", lab.leaked.record.id)
    assert code == 0 and "revoked" in out
    assert (await lab.record(lab.leaked.record.id)).revoked_at == NOW_MS


@lab_test
async def test_t_adm_22_a_closed_stderr_does_not_hide_that_the_last_key_was_revoked(
    lab: Lab,
) -> None:
    await lab.admin("revoke", lab.ops.record.id)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "stderr", ClosedPipe())
        code, out, _ = await lab.cli("admin-keys", "revoke", lab.leaked.record.id)
    assert code == 0 and "revoked" in out


@lab_test
async def test_t_adm_22_a_change_that_was_made_is_reported_when_the_look_after_it_fails(
    lab: Lab,
) -> None:
    real, looked = type(lab.ledger).list_keys, list[int]()

    async def lost_after_the_first(self: Any, *args: Any, **kw: Any) -> tuple[KeyRecord, ...]:  # noqa: ANN401
        looked.append(1)
        if len(looked) > 1:
            raise LedgerUnavailable("ledger error: database is locked")
        found: tuple[KeyRecord, ...] = await real(self, *args, **kw)
        return found

    expire = ("expire", lab.ops.record.id, "--at", "2026-11-17T01:00:00Z")
    for argv in (("revoke", lab.leaked.record.id), expire):
        looked.clear()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(type(lab.ledger), "list_keys", lost_after_the_first)
            code, out, err = await lab.cli("admin-keys", *argv)
        assert code == 0 and argv[1] in out, err
        assert len(looked) == 2 and "could not look whether an admin key is left" in err
    keys = {k.id: k for k in await lab.ledger.list_keys(kind=KeyKind.ADMIN)}
    assert keys[lab.leaked.record.id].revoked_at is not None
    assert keys[lab.ops.record.id].expires_at is not None


def test_t_adm_22_an_interrupt_while_the_configuration_loads_is_no_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(_: str) -> Settings | int:
        raise KeyboardInterrupt

    monkeypatch.setattr(serve, "load_settings", interrupted)
    assert main(["admin-keys", "revoke", "x", "--local"]) == 5
    assert "may or may not have been done" in capsys.readouterr().err


@lab_test
async def test_t_adm_22_a_rotation_says_where_the_secret_is_when_syncing_it_failed(
    lab: Lab,
) -> None:
    path, real = lab.tmp_path / "s", os.fsync

    def no_sync(fd: int) -> None:
        if path.exists() and path.stat().st_size:
            raise OSError(28, "No space left on device")
        real(fd)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", no_sync)
        code, _, err = await lab.cli(
            "admin-keys", "rotate", lab.leaked.record.id, "--secrets-file", str(path)
        )
    assert code == 1 and "is lost" not in err and f"look in {path}" in err
    secret = json.loads(path.read_text())["secret"]
    assert await lab.use(secret) == (200, 200)


@lab_test
async def test_t_adm_22_an_expired_key_is_refused_before_anything_is_looked_up(lab: Lab) -> None:
    """The clock is read first as well as last: an expired key learns nothing and locks nothing."""
    await lab.admin("expire", lab.leaked.record.id, "--at", "2026-11-17T01:00:00Z")
    lab.clock.advance(3_600_000)
    actor = lab.ledger.acting(lab.leaked.record.id, lab.clock.now)
    for write in (
        actor.revoke_key("no-such-key", actor="x", now=0),
        actor.disable_scope("no-such-scope", actor="x", now=0),
        actor.delete_budget("no-such-budget", actor="x", now=0),
    ):
        with pytest.raises(NotAuthorisedError, match="expired"):
            await write
