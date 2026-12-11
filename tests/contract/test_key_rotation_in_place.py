"""Virtual-key rotation in place (ADR-0056) on every adapter.

A rotation keeps the key (id, prefix, settings, expiry, history) and changes only its secret. The
secret it replaces stops at once unless a grace is given; rotating again is always allowed, each
retired secret keeps its own deadline, and a rotation with no grace ends every one of them. Admin
keys and keys rotated before this behaviour (new rows linked by `replaces_key_id`) are unchanged.
"""

import re
import sqlite3

import pytest

from spendgate.core.errors import ErrorCode
from spendgate.core.policy import KillSwitch, KillTarget
from spendgate.ledger.key_types import AdminScope, KeyKind, NewKey
from spendgate.ledger.keys import KeyService
from spendgate.ledger.migrations import load
from spendgate.ledger.port import ConflictError
from tests.contract.rig import T0, Rig
from tests.contract.test_keys import (
    PEPPER,
    TTL_MS,
    CountingLedger,
    admin_key,
    api_key,
    make_scope,
    principal,
    refused,
    rotate_as_before,
    service,
    sqlite_rows,
)
from tests.contract.test_ledger import refusal_of

GRACE_MS = 60_000


def _rotate(rig: Rig, key_id: str, grace_ms: int = 0, now: int = T0) -> NewKey:
    return rig.run(service(rig).rotate_key(key_id, grace_ms=grace_ms, actor="admin", now=now))


def test_rotation_keeps_the_key_and_changes_only_its_secret(rig: Rig) -> None:
    svc = service(rig)
    made = api_key(rig, svc, make_scope(rig), rpm=7, expires_at=T0 + 10 * GRACE_MS)
    fresh = rig.run(svc.rotate_key(made.record.id, grace_ms=0, actor="admin", now=T0))
    assert fresh.record == made.record  # id, prefix, name, scope, limits, expiry, created_at
    assert fresh.secret != made.secret
    assert fresh.secret.split("-")[1] == made.secret.split("-")[1]  # the prefix stays
    assert len(rig.run(rig.ledger.list_keys(made.record.scope_id))) == 1
    who = principal(rig.run(svc.verify_api(fresh.secret, T0)))
    assert who.key_id == made.record.id and who.policy == made.record.policy


def test_the_old_secret_stops_at_once_without_a_grace(rig: Rig) -> None:
    svc = service(rig)
    made = api_key(rig, svc, make_scope(rig))
    principal(rig.run(svc.verify_api(made.secret, T0)))  # cached
    fresh = rig.run(svc.rotate_key(made.record.id, grace_ms=0, actor="admin", now=T0))
    refused(rig.run(svc.verify_api(made.secret, T0)))
    principal(rig.run(svc.verify_api(fresh.secret, T0)))


def test_the_old_secret_works_for_the_grace_and_stops_after(rig: Rig) -> None:
    svc = service(rig, ttl_ms=10 * GRACE_MS)  # cache longer than the grace: the end is exact
    made = api_key(rig, svc, make_scope(rig))
    fresh = rig.run(svc.rotate_key(made.record.id, grace_ms=GRACE_MS, actor="admin", now=T0))
    principal(rig.run(svc.verify_api(made.secret, T0 + GRACE_MS - 1)))
    refused(rig.run(svc.verify_api(made.secret, T0 + GRACE_MS)))
    principal(rig.run(svc.verify_api(fresh.secret, T0 + GRACE_MS)))


def test_a_grace_never_outlives_the_key(rig: Rig) -> None:
    svc = service(rig)
    made = api_key(rig, svc, make_scope(rig), expires_at=T0 + 10)
    fresh = rig.run(svc.rotate_key(made.record.id, grace_ms=GRACE_MS, actor="admin", now=T0))
    for secret in (made.secret, fresh.secret):
        principal(rig.run(svc.verify_api(secret, T0 + 9)))
        refused(rig.run(svc.verify_api(secret, T0 + 10)))


def test_rotating_again_in_the_grace_keeps_each_retired_deadline(rig: Rig) -> None:
    svc = service(rig)
    first = api_key(rig, svc, make_scope(rig))
    key_id = first.record.id
    second = rig.run(svc.rotate_key(key_id, grace_ms=GRACE_MS, actor="admin", now=T0))
    third = rig.run(svc.rotate_key(key_id, grace_ms=2 * GRACE_MS, actor="admin", now=T0 + 10))
    assert third.record.id == key_id
    for secret in (first.secret, second.secret, third.secret):
        assert principal(rig.run(svc.verify_api(secret, T0 + GRACE_MS - 1))).key_id == key_id
    refused(rig.run(svc.verify_api(first.secret, T0 + GRACE_MS)))
    principal(rig.run(svc.verify_api(second.secret, T0 + 10 + 2 * GRACE_MS - 1)))
    refused(rig.run(svc.verify_api(second.secret, T0 + 10 + 2 * GRACE_MS)))
    principal(rig.run(svc.verify_api(third.secret, T0 + 10 + 2 * GRACE_MS)))


def test_a_rotation_without_grace_ends_every_retired_secret(rig: Rig) -> None:
    svc = service(rig)
    first = api_key(rig, svc, make_scope(rig))
    key_id = first.record.id
    second = rig.run(svc.rotate_key(key_id, grace_ms=GRACE_MS, actor="admin", now=T0))
    third = rig.run(svc.rotate_key(key_id, grace_ms=GRACE_MS, actor="admin", now=T0 + 1))
    last = rig.run(svc.rotate_key(key_id, grace_ms=0, actor="admin", now=T0 + 2))
    for secret in (first.secret, second.secret, third.secret):
        refused(rig.run(svc.verify_api(secret, T0 + 2)))
    principal(rig.run(svc.verify_api(last.secret, T0 + 2)))


def test_revoke_stops_every_secret_and_a_revoked_key_is_not_rotated(rig: Rig) -> None:
    svc = service(rig)
    made = api_key(rig, svc, make_scope(rig))
    fresh = rig.run(svc.rotate_key(made.record.id, grace_ms=GRACE_MS, actor="admin", now=T0))
    rig.run(svc.revoke_key(made.record.id, actor="admin", now=T0 + 1))
    for secret in (made.secret, fresh.secret):
        refused(rig.run(svc.verify_api(secret, T0 + 1)))
    with pytest.raises(ConflictError):
        rig.run(svc.rotate_key(made.record.id, grace_ms=0, actor="admin", now=T0 + 2))


def test_a_key_kill_switch_binds_every_secret_of_the_key(rig: Rig) -> None:
    svc = service(rig)
    world = rig.world("100")
    made = api_key(rig, svc, world.scope.id)
    fresh = rig.run(svc.rotate_key(made.record.id, grace_ms=GRACE_MS, actor="admin", now=T0))
    switch = KillSwitch(KillTarget.KEY, made.record.id)
    rig.run(rig.ledger.engage_kill_switch(switch, actor="a", reason="r", now=T0))
    for n, secret in enumerate((made.secret, fresh.secret)):
        policy = principal(rig.run(svc.verify_api(secret, T0))).policy
        assert refusal_of(rig.hold(world, f"k{n}", "1", key=policy)) is ErrorCode.KILL_SWITCH


def test_the_expiry_of_a_rotated_key_stays_editable(rig: Rig) -> None:
    svc = service(rig)
    made = api_key(rig, svc, make_scope(rig), expires_at=T0 + GRACE_MS)
    rig.run(svc.rotate_key(made.record.id, grace_ms=0, actor="admin", now=T0))
    later = T0 + 5 * GRACE_MS
    moved = rig.run(rig.ledger.set_key_expiry(made.record.id, later, actor="a", now=T0 + 1))
    assert moved.expires_at == later


def test_an_admin_key_rotation_still_issues_a_new_key(rig: Rig) -> None:
    svc = service(rig)
    old = admin_key(rig, make_scope(rig), AdminScope.KEYS_WRITE)
    made = rig.run(svc.rotate_key(old.record.id, grace_ms=0, actor="cli", now=T0, revoke_old=True))
    assert made.record.id != old.record.id and made.record.replaces_key_id == old.record.id
    assert made.record.kind is KeyKind.ADMIN
    refused(rig.run(svc.verify_admin(old.secret, T0, AdminScope.KEYS_WRITE)))
    principal(rig.run(svc.verify_admin(made.secret, T0, AdminScope.KEYS_WRITE)))


def test_a_key_rotated_into_a_new_row_before_keeps_working(rig: Rig) -> None:
    """Rows a rotation made before in-place rotation: the old one lives out its grace, a kill
    switch on it binds its replacement (M-18), and its expiry can only move earlier."""
    svc = service(rig)
    world = rig.world("100")
    made = api_key(rig, svc, world.scope.id)
    newer = rotate_as_before(rig, made.record.id)
    principal(rig.run(svc.verify_api(made.secret, T0 + GRACE_MS - 1)))
    refused(rig.run(svc.verify_api(made.secret, T0 + GRACE_MS)))
    with pytest.raises(ConflictError):
        rig.run(rig.ledger.set_key_expiry(made.record.id, None, actor="a", now=T0 + 1))
    again = _rotate(rig, newer.record.id, now=T0 + 2)  # in place from here on
    assert again.record.id == newer.record.id
    switch = KillSwitch(KillTarget.KEY, made.record.id)
    rig.run(rig.ledger.engage_kill_switch(switch, actor="a", reason="r", now=T0 + 3))
    policy = principal(rig.run(svc.verify_api(again.secret, T0 + 3))).policy
    assert refusal_of(rig.hold(world, "r1", "1", key=policy, now=T0 + 3)) is ErrorCode.KILL_SWITCH


def test_a_rotation_writes_one_audit_row_and_no_hash(rig: Rig) -> None:
    svc = service(rig)
    made = api_key(rig, svc, make_scope(rig))
    rig.run(svc.rotate_key(made.record.id, grace_ms=GRACE_MS, actor="admin", now=T0))
    rows = sqlite_rows(
        rig, "SELECT action, target_id, before, after FROM admin_audit WHERE action LIKE 'key.%'"
    )
    assert sorted(str(r[0]) for r in rows) == ["key.create", "key.rotate"]
    hashes = sqlite_rows(rig, "SELECT secret_hash FROM key_retired_secrets")
    assert len(hashes) == 1
    for row in rows:
        assert all(str(h[0]) not in str(row) for h in hashes)


def test_another_process_takes_the_new_secret_at_once(rig: Rig) -> None:
    """A process that cached the key before the rotation re-reads it when a secret does not match,
    at most once a second per key, so the new secret is not refused until its cache entry ends."""
    here, there = service(rig), service(rig)
    made = api_key(rig, here, make_scope(rig))
    principal(rig.run(there.verify_api(made.secret, T0)))  # cached there
    fresh = rig.run(here.rotate_key(made.record.id, grace_ms=0, actor="admin", now=T0))
    principal(rig.run(there.verify_api(fresh.secret, T0 + 1)))


_ADD_COLUMN = re.compile(r"^ALTER TABLE (\w+) ADD COLUMN (\w+) ", re.MULTILINE)


def added_after(version: int) -> list[tuple[str, str]]:
    """The (table, column) pairs the SQLite migrations after `version` add, in order.

    The rewind below undoes them by dropping each column, which is only an undo when a migration
    does nothing else: one that does fails here, so the rewind is extended with it.
    """
    added: list[tuple[str, str]] = []
    for step in load("sqlite"):
        if step.version <= version:
            continue
        code = [
            line for line in step.sql.splitlines() if line.strip() and not line.startswith("--")
        ]
        found = [(m[1], m[2]) for m in map(_ADD_COLUMN.match, code) if m is not None]
        assert found, f"migration {step.version} adds no column"
        assert len(found) == len(code), f"migration {step.version} does more than add columns"
        added += found
    return added


def test_the_rewind_undoes_every_later_migration() -> None:
    """Every SQLite migration after 0005 only adds columns, so dropping them undoes it."""
    later = [step.version for step in load("sqlite") if step.version > 5]
    assert later  # 0006 and 0007 at least
    assert added_after(5)


def test_the_migration_applies_to_an_existing_ledger(rig: Rig) -> None:
    """A ledger made before the retired-secrets table gets it at the next start."""
    if rig.kind != "sqlite":
        pytest.skip("the file is edited directly; Postgres applies the same step at every start")
    svc = service(rig)
    made = api_key(rig, svc, make_scope(rig))
    conn = sqlite3.connect(rig.location)
    try:
        # Back to the schema before migration 0005: every later step is undone first.
        for table, column in reversed(added_after(5)):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.execute("DROP TABLE key_retired_secrets")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 5")
        conn.commit()
    finally:
        conn.close()
    rig.restart()
    svc = service(rig)
    fresh = rig.run(svc.rotate_key(made.record.id, grace_ms=GRACE_MS, actor="admin", now=T0))
    principal(rig.run(svc.verify_api(made.secret, T0)))
    principal(rig.run(svc.verify_api(fresh.secret, T0)))


def test_an_admitted_call_whose_secret_was_rotated_out_is_no_longer_active(rig: Rig) -> None:
    """`still_active` (the check after a body upload) needs the secret that authenticated the call
    to be still live: a rotation without grace ends it, whether the key is cached or not."""
    svc = service(rig)
    made = api_key(rig, svc, make_scope(rig))
    who = principal(rig.run(svc.verify_api(made.secret, T0)))  # cached
    assert rig.run(svc.still_active(who, T0))
    fresh = rig.run(svc.rotate_key(made.record.id, grace_ms=0, actor="admin", now=T0))
    assert not rig.run(svc.still_active(who, T0))
    assert rig.run(svc.still_active(principal(rig.run(svc.verify_api(fresh.secret, T0))), T0))


def test_still_active_reads_a_rotated_out_secret_when_the_prefix_was_pushed_out(rig: Rig) -> None:
    here, elsewhere = service(rig, max_entries=1), service(rig)
    scope = make_scope(rig)
    made, other = api_key(rig, here, scope), api_key(rig, here, scope)
    who = principal(rig.run(here.verify_api(made.secret, T0)))
    principal(rig.run(here.verify_api(other.secret, T0)))  # pushes `made` out of the cache
    assert who.key_id not in here._prefixes
    rig.run(elsewhere.rotate_key(made.record.id, grace_ms=0, actor="admin", now=T0))
    assert not rig.run(here.still_active(who, T0))


def test_a_retired_secret_stays_active_until_its_grace_ends(rig: Rig) -> None:
    svc = service(rig, ttl_ms=10 * GRACE_MS)
    made = api_key(rig, svc, make_scope(rig))
    who = principal(rig.run(svc.verify_api(made.secret, T0)))
    rig.run(svc.rotate_key(made.record.id, grace_ms=GRACE_MS, actor="admin", now=T0))
    assert rig.run(svc.still_active(who, T0 + GRACE_MS - 1))
    assert not rig.run(svc.still_active(who, T0 + GRACE_MS))


def test_wrong_secrets_on_a_known_key_cost_one_ledger_read_a_second(rig: Rig) -> None:
    """A mismatch on a cached key reads it again (a rotation elsewhere), at most once a second
    per prefix, so retrying a wrong secret cannot turn every request into a ledger read."""
    counting = CountingLedger(rig.ledger)
    svc = KeyService(counting, PEPPER, ttl_ms=TTL_MS)  # type: ignore[arg-type]
    made = api_key(rig, service(rig), make_scope(rig))
    principal(rig.run(svc.verify_api(made.secret, T0)))
    assert counting.reads == 1
    prefix = made.secret.split("-")[1]
    wrong = f"sg-{prefix}-{'0' * 48}"
    for at in range(T0, T0 + 1_000, 10):
        refused(rig.run(svc.verify_api(wrong, at)))
    assert counting.reads == 2  # one re-read for 100 wrong secrets within the second
    refused(rig.run(svc.verify_api(wrong, T0 + 1_000)))
    assert counting.reads == 3  # the next second: one more
    principal(rig.run(svc.verify_api(made.secret, T0 + 1_001)))  # the right one still served
    assert counting.reads == 3
