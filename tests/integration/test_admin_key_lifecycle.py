"""A leaked admin key can be stopped from the gateway's host (ADR-0040, threat model C-03, C-04).

T-ADM-08: `spendgate admin-keys` lists, revokes, rotates and expires admin keys on both ledgers;
every gateway process follows within the key cache TTL, every change is audited, and a secret goes
only to a terminal or a new 0600 file (ADR-0032). T-ADM-11: bootstrap never brings a stopped admin
key back.
"""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from spendgate.cli import main
from spendgate.core.errors import Refusal
from spendgate.ledger.keys import CACHE_TTL_MS
from tests.conftest import FakeClock
from tests.integration.admin_key_rig import SECRET, Lab, lab_test, open_lab, terminal
from tests.integration.harness import NOW_MS, async_test, wait_until

HOUR = 3_600_000
OK, REFUSED = (200, 200), (401, 401)


def rfc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1_000, UTC).isoformat()


# --- T-ADM-08: list, revoke ------------------------------------------------------------------


@lab_test
async def test_t_adm_08_revoke_stops_an_admin_key_on_every_process_within_the_cache_ttl(
    lab: Lab,
) -> None:
    leaked = lab.leaked
    assert await lab.use(leaked.secret) == OK  # both caches are warm now
    # By the prefix: it is the part of the leaked string that names the key and is not secret.
    done = await lab.admin("revoke", leaked.record.prefix)
    assert (done["id"], done["status"]) == (leaked.record.id, "revoked")
    lab.clock.advance(CACHE_TTL_MS - 1)
    assert await lab.use(leaked.secret) == OK  # the documented bound is tight
    lab.clock.advance(1)
    assert await lab.use(leaked.secret) == REFUSED
    for gateway in lab.gateways:
        r = await gateway.call(leaked.secret, "POST", "/scopes", json={"path": "org:evil"})
        assert r.status_code == 401
    assert await lab.use(lab.ops.secret) == OK  # and only that key
    audited = [(r.actor, r.action) for r in await lab.audit(leaked.record.id)]
    assert sorted(audited) == [("bootstrap", "key.create"), ("cli", "key.revoke")]


@lab_test
async def test_t_adm_08_revoke_twice_keeps_the_first_time_and_one_audit_row(lab: Lab) -> None:
    key = lab.leaked.record.id
    first = await lab.admin("revoke", key)
    lab.clock.advance(HOUR)
    assert await lab.admin("revoke", key) == first  # stopped is what was asked for: exit 0
    actions = sorted(r.action for r in await lab.audit(key))
    assert actions == ["key.create", "key.revoke"]


@lab_test
async def test_t_adm_08_list_shows_every_admin_key_its_status_and_no_secret(lab: Lab) -> None:
    await lab.admin("revoke", lab.leaked.record.id)
    listed = (await lab.admin("list"))["data"]
    # One bootstrap makes both keys: same created_at, so their list order is random.
    assert len(listed) == 2
    by_name = {k["name"]: k for k in listed}
    assert {n: k["status"] for n, k in by_name.items()} == {"ops": "active", "leaked": "revoked"}
    assert by_name["ops"]["prefix"] == lab.ops.record.prefix
    assert by_name["ops"]["admin_scopes"] == ["budgets:write", "keys:write", "usage:read"]
    code, out, _ = await lab.cli("admin-keys", "list")
    assert code == 0 and lab.leaked.record.id in out and "STATUS" in out
    lab.assert_no_secret_was_printed()
    stored = await lab.ledger.find_key(lab.ops.record.prefix)
    assert stored is not None and all(stored.secret_hash not in o for o in lab.outputs)
    # `keys` still shows and touches virtual keys only.
    code, out, _ = await lab.cli("keys", "list", "--include-revoked")
    assert code == 0 and lab.ops.record.id not in out


@lab_test
async def test_t_adm_08_the_last_active_key_can_be_revoked_and_the_operator_is_told(
    lab: Lab,
) -> None:
    code, _, err = await lab.cli("admin-keys", "revoke", lab.leaked.record.id)
    assert code == 0 and "warning" not in err
    code, _, err = await lab.cli("admin-keys", "revoke", lab.ops.record.id)
    assert code == 0 and "no admin key is active" in err and "bootstrap.keys" in err
    code, out, _ = await lab.cli("status")  # the host is not locked out
    assert code == 0 and "kill switches: 0" in out


# --- T-ADM-08: rotate ------------------------------------------------------------------------


@lab_test
async def test_t_adm_08_rotate_stops_the_old_key_and_hands_the_secret_to_the_file_only(
    lab: Lab,
) -> None:
    old = lab.leaked
    assert await lab.use(old.secret) == OK
    made, secret = await lab.rotate(old.record.id)
    assert made["replaces_key_id"] == old.record.id and made["name"] == "leaked"
    assert made["admin_scopes"] == ["budgets:write", "keys:write", "usage:read"]
    assert await lab.use(secret) == OK
    lab.pass_ttl()
    assert await lab.use(old.secret) == REFUSED
    assert (await lab.record(old.record.id)).revoked_at is not None
    lab.assert_no_secret_was_printed()
    rows = await lab.audit(old.record.id, str(made["id"]))
    assert sorted((r.actor, r.action) for r in rows) == [
        ("bootstrap", "key.create"), ("cli", "key.create"), ("cli", "key.revoke"),
        ("cli", "key.rotate"),
    ]  # fmt: skip
    for row in rows:
        assert secret.rpartition("-")[2] not in f"{row.before}{row.after}"


@lab_test
async def test_t_adm_08_rotate_stops_the_old_key_on_a_gateway_whose_clock_is_behind(
    lab: Lab,
) -> None:
    """An expiry alone would leave the leaked key working there until that clock caught up."""
    behind = FakeClock(NOW_MS - HOUR)
    old, gateway = lab.leaked, lab.gateways[1]
    assert await gateway.use(old.secret) == 200
    await lab.rotate(old.record.id)
    found = await gateway.keys.verify_admin(old.secret, behind.now(), min(old.record.admin_scopes))
    assert isinstance(found, Refusal)


@lab_test
async def test_t_adm_08_a_grace_period_is_kept_exactly_and_must_be_asked_for(lab: Lab) -> None:
    old = lab.leaked
    _, secret = await lab.rotate(old.record.id, "--grace-seconds", "60")
    lab.clock.advance(59_999)
    assert await lab.use(old.secret) == OK and await lab.use(secret) == OK
    lab.clock.advance(1)
    assert await lab.use(old.secret) == REFUSED and await lab.use(secret) == OK
    for seconds in ("-1", "604801"):
        code, _, err = await lab.cli(
            "admin-keys", "rotate", lab.ops.record.id, "--grace-seconds", seconds
        )
        assert code == 2 and "--grace-seconds" in err


@lab_test
async def test_t_adm_08_rotate_prints_the_secret_once_to_a_terminal(lab: Lab) -> None:
    with pytest.MonkeyPatch.context() as patch:
        screen = terminal(patch)
        code = await asyncio.to_thread(
            main, ["admin-keys", "rotate", lab.leaked.record.id, "--local", "--config",
                   str(lab.config), "--json"],
        )  # fmt: skip
    assert code == 0
    (secret,) = SECRET.findall(screen.getvalue())
    assert not SECRET.search(lab.capsys.readouterr().out)  # stdout may be a pipe into a log
    assert await lab.use(secret) == OK


@lab_test
async def test_t_adm_08_rotate_with_nowhere_safe_for_the_secret_changes_nothing(lab: Lab) -> None:
    key = lab.leaked.record.id
    code, _, err = await lab.cli("admin-keys", "rotate", key)
    assert code == 2 and "--secrets-file" in err and "no key was changed" in err
    taken = lab.tmp_path / "taken.jsonl"
    taken.write_text("mine")
    link = lab.tmp_path / "link.jsonl"
    link.symlink_to(lab.tmp_path / "elsewhere")
    missing = lab.tmp_path / "no-such-dir" / "f"
    for path, want in ((taken, 2), (link, 2), (missing, 3)):
        code, _, err = await lab.cli("admin-keys", "rotate", key, "--secrets-file", str(path))
        assert code == want and "no key was changed" in err
    assert taken.read_text() == "mine" and not (lab.tmp_path / "elsewhere").exists()
    assert await lab.record(key) == lab.leaked.record and len(await lab.admin_keys()) == 2
    # A refusal by the ledger leaves no empty file behind to block the next try.
    await lab.admin("expire", key, "--at", rfc(NOW_MS - 1))
    code, _, err = await lab.cli(
        "admin-keys", "rotate", key, "--secrets-file", str(lab.tmp_path / "free")
    )
    assert code == 1 and err.startswith("error: conflict") and "no key was changed" in err
    assert not (lab.tmp_path / "free").exists()


# --- T-ADM-08: expire ------------------------------------------------------------------------


@lab_test
async def test_t_adm_08_expire_ends_an_admin_key_at_the_time_given(lab: Lab) -> None:
    key, at = lab.leaked, NOW_MS + HOUR
    done = await lab.admin("expire", key.record.id, "--at", rfc(at))
    assert done["status"] == "active"
    lab.clock.set(at - 1)
    assert await lab.use(key.secret) == OK
    lab.clock.set(at)
    assert await lab.use(key.secret) == REFUSED
    (last,) = [r for r in await lab.audit(key.record.id) if r.action == "key.update"]
    assert last.actor == "cli"
    assert json.loads(last.after or "") == {"expires_at": at}
    listed = (await lab.admin("list"))["data"]
    assert len(listed) == 2
    assert {k["name"]: k["status"] for k in listed} == {"ops": "active", "leaked": "expired"}
    code, out, _ = await lab.cli("admin-keys", "expire", lab.ops.record.id, "--at", rfc(at + HOUR))
    assert code == 0 and "each gateway's clock" in out and "admin-keys revoke" in out


@lab_test
async def test_t_adm_08_no_command_revives_a_stopped_admin_key(lab: Lab) -> None:
    key, later = lab.leaked, rfc(NOW_MS + 24 * HOUR)
    ops, _ = await lab.rotate(lab.ops.record.id, "--grace-seconds", "60")  # `ops` is replaced
    await lab.admin("expire", key.record.id, "--at", rfc(NOW_MS - 1))
    for target, why in (
        (key.record.id, "has expired"), (lab.ops.record.id, "replaced by rotation"),
    ):  # fmt: skip
        code, _, err = await lab.cli("admin-keys", "expire", target, "--at", later)
        assert code == 1 and why in err
    await lab.admin("revoke", key.record.id)
    spare = str(lab.tmp_path / "spare")
    for argv in (("expire", "--at", later), ("rotate", "--secrets-file", spare)):
        code, _, err = await lab.cli("admin-keys", argv[0], key.record.id, *argv[1:])
        assert code == 1 and "is revoked; no key was changed" in err
    assert await lab.use(key.secret) == REFUSED
    for bad in ("tomorrow", "2031-01-01T00:00:00", "9999999999999999d", ""):
        code, _, err = await lab.cli("admin-keys", "expire", str(ops["id"]), "--at", bad)
        assert code == 1 and "no key was changed" in err


# --- T-ADM-08: only admin keys, only by name --------------------------------------------------


@lab_test
async def test_t_adm_08_admin_keys_never_touches_a_virtual_key_or_echoes_a_pasted_secret(
    lab: Lab,
) -> None:
    virtual = await lab.virtual_key()
    for ref in (virtual.record.id, virtual.record.prefix, lab.leaked.secret, "nope", ""):
        for argv in (
            ("revoke", ref), ("expire", ref, "--at", rfc(NOW_MS + HOUR)),
            ("rotate", ref, "--secrets-file", str(lab.tmp_path / "f")),
        ):  # fmt: skip
            code, _, err = await lab.cli("admin-keys", *argv)
            assert code == 1 and "no admin key has that id or prefix" in err
    lab.assert_no_secret_was_printed()
    assert await lab.record(virtual.record.id) == virtual.record
    assert not (lab.tmp_path / "f").exists()
    assert await lab.use(lab.leaked.secret) == OK


# --- T-ADM-08: races -------------------------------------------------------------------------


async def check_rotate_and_revoke_agree(lab: Lab, key: str, path: Path, rotated: int) -> None:
    """Whoever won: the key is dead, and a replacement exists exactly if rotate said so."""
    assert (await lab.record(key)).revoked_at is not None
    made = [k for k in await lab.admin_keys() if k.replaces_key_id == key]
    actions = [r.action for r in await lab.audit(key)]
    assert actions.count("key.revoke") == 1
    if rotated == 0:
        (line,) = path.read_text().splitlines()
        assert len(made) == 1 and made[0].prefix in json.loads(line)["secret"]
        assert actions.count("key.rotate") == 1
    else:
        assert rotated == 1 and not made and not path.exists()
        assert "key.rotate" not in actions


@lab_test
async def test_t_adm_08_rotate_and_revoke_at_once_always_stop_the_old_key(lab: Lab) -> None:
    for n in range(8):
        key, path = (await lab.new_admin_key(f"k{n}")).record.id, lab.tmp_path / f"race-{n}"
        rotate = lab.cli("admin-keys", "rotate", key, "--secrets-file", str(path))
        revoke = lab.cli("admin-keys", "revoke", key)
        if n % 2:
            (revoked, *_), (rotated, *_) = await asyncio.gather(revoke, rotate)
        else:
            (rotated, *_), (revoked, *_) = await asyncio.gather(rotate, revoke)
        assert revoked == 0
        await check_rotate_and_revoke_agree(lab, key, path, rotated)


@lab_test
async def test_t_adm_08_rotate_and_revoke_one_after_the_other(lab: Lab) -> None:
    key, path = lab.leaked.record.id, lab.tmp_path / "f"
    argv = ("admin-keys", "rotate", key, "--secrets-file", str(path), "--grace-seconds", "60")
    assert (await lab.cli(*argv))[0] == 0
    await lab.admin("revoke", key)
    await check_rotate_and_revoke_agree(lab, key, path, 0)  # the replacement is another key: alive
    other, path = (await lab.new_admin_key("other")).record.id, lab.tmp_path / "g"
    await lab.admin("revoke", other)
    rotated, _, _ = await lab.cli("admin-keys", "rotate", other, "--secrets-file", str(path))
    await check_rotate_and_revoke_agree(lab, other, path, rotated)


@lab_test
async def test_t_adm_08_two_rotations_at_once_leave_one_replacement(lab: Lab) -> None:
    key = lab.leaked.record.id
    paths = [lab.tmp_path / "a", lab.tmp_path / "b"]
    done = await asyncio.gather(
        *(lab.cli("admin-keys", "rotate", key, "--secrets-file", str(p)) for p in paths)
    )
    assert sorted(code for code, _, _ in done) == [0, 1]
    assert [p.exists() for p in paths] == [code == 0 for code, _, _ in done]
    assert len([k for k in await lab.admin_keys() if k.replaces_key_id == key]) == 1


@pytest.mark.postgres
@async_test
@pytest.mark.serial  # counts lock waiters across the whole server
async def test_t_adm_08_a_rotation_waits_for_a_revoke_in_flight_and_then_refuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    postgres_url: str,
) -> None:
    assert postgres_url  # the fixture skips without a server
    async with open_lab("postgres", tmp_path, monkeypatch, capsys) as lab:
        key, path = lab.leaked.record.id, tmp_path / "f"
        waiting = "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND "
        waiting += "query LIKE '%FROM keys WHERE id%'"
        with (
            psycopg.connect(lab.dsn or "") as slow,
            psycopg.connect(lab.dsn or "", autocommit=True) as watch,
        ):
            slow.execute("UPDATE keys SET revoked_at = %s WHERE id = %s", (NOW_MS, key))
            task = asyncio.create_task(
                lab.cli("admin-keys", "rotate", key, "--secrets-file", str(path))
            )
            await wait_until(lambda: watch.execute(waiting).fetchone() == (1,))
            slow.commit()
            code, _, err = await task
        assert code == 1 and "conflict" in err and not path.exists()
        assert not [k for k in await lab.admin_keys() if k.replaces_key_id == key]


# --- T-ADM-11: bootstrap ---------------------------------------------------------------------


@lab_test
async def test_t_adm_11_bootstrap_never_recreates_or_revives_a_stopped_admin_key(lab: Lab) -> None:
    """`ops` and `leaked` stay declared in `bootstrap.keys`, as they do after an incident."""
    await lab.admin("revoke", lab.leaked.record.id)
    rotated, secret = await lab.rotate(lab.ops.record.id)
    before = await lab.admin_keys()
    code, _, err = await lab.cli("migrate", "--bootstrap", local=False)  # stderr: no terminal
    assert code == 0 and "created" not in err  # nothing to create, so no secret to hand over
    assert (await lab.bootstrap()).keys == []
    await lab.admin("expire", str(rotated["id"]), "--at", rfc(NOW_MS - 1))
    assert (await lab.bootstrap()).keys == []
    after = await lab.admin_keys()
    assert [k.id for k in after] == [k.id for k in before]
    lab.pass_ttl()
    for stopped in (lab.leaked.secret, lab.ops.secret, secret):
        assert await lab.use(stopped) == REFUSED


@lab_test
async def test_t_adm_11_an_operator_with_no_admin_key_left_gets_one_under_a_new_name(
    lab: Lab,
) -> None:
    for key in (lab.ops, lab.leaked):
        await lab.admin("revoke", key.record.id)
    text = lab.config.read_text()
    lab.config.write_text(text.replace("name: ops,", "name: ops-2,"))
    path = lab.tmp_path / "fresh.jsonl"
    argv = ("migrate", "--bootstrap", "--secrets-file", str(path))
    assert (await lab.cli(*argv, local=False))[0] == 0
    (line,) = path.read_text().splitlines()
    assert json.loads(line)["name"] == "ops-2"
    assert await lab.use(json.loads(line)["secret"]) == OK
    lab.pass_ttl()
    assert await lab.use(lab.ops.secret) == REFUSED
