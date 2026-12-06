"""Rotation of a key (ADR-0056): a virtual key in place, an admin key into a new key (ADR-0040).

In place, the key keeps its row: id, prefix, name, scope, limits, allowed models, counters,
expiry and history. Only its secret changes. The secret it replaces is kept as a hash in
`key_retired_secrets` until the grace ends (never past the key's own expiry), and is refused from
then on. Rotating again is always allowed: a retired secret keeps its own deadline, except that a
rotation without a grace ends every one of them at once, so after a leak only the newest secret
works. A revoke, an expiry or a key kill switch is on the key, so it binds every secret.

Keys rotated before 0.8.0 are separate rows linked by `replaces_key_id`: they keep working until
their expiry and their lineage still carries a key kill switch (ADR-0030).
"""

from spendgate.ledger import key_flow, keys, sql_keys
from spendgate.ledger.common import Ctx, audit, s
from spendgate.ledger.key_types import KeyKind, NewKey
from spendgate.ledger.port import ConflictError
from spendgate.ledger.sql import Flow, q


def rotate_flow(  # noqa: PLR0913, PLR0917 - mirrors the admin rotate body plus pepper and actor
    ctx: Ctx,
    key_id: str,
    grace_ms: int,
    pepper: bytes,
    actor: str,
    now: int,
    *,
    revoke_old: bool = False,
) -> Flow[NewKey]:
    """A new secret for the key. An admin key is replaced by a new key instead (`revoke_old`
    ends the old one at once); on a virtual key `revoke_old` ends the old secret, as no grace does.
    """
    if grace_ms < 0:
        raise ValueError("grace_ms must not be negative")
    old = yield from key_flow.must_get(key_id, api_only=ctx.api_keys_only)
    if old.kind is KeyKind.ADMIN:
        made = yield from key_flow.rotate_flow(
            ctx, key_id, grace_ms, pepper, actor, now, revoke_old=revoke_old
        )
        return made
    now = ctx.at(now)
    if old.revoked_at is not None or (old.expires_at is not None and now >= old.expires_at):
        raise ConflictError(f"key {key_id} is revoked or expired and cannot be rotated")
    yield from key_flow.holds_keys(old.scope_id)  # none on a session scope (ADR-0041)
    current = s((yield q(sql_keys.KEY_HASH, id=key_id))[0], "secret_hash")
    until = now + grace_ms if old.expires_at is None else min(old.expires_at, now + grace_ms)
    if grace_ms == 0 or revoke_old or until <= now:
        yield q(sql_keys.RETIRED_DROP_ALL, key_id=key_id)
        until = now
    else:
        yield q(sql_keys.RETIRED_DROP_ENDED, key_id=key_id, now=now)
        yield q(sql_keys.RETIRED_INSERT, key_id=key_id, secret_hash=current, retire_at=until)
    secret = keys.new_secret()
    yield q(sql_keys.KEY_SET_HASH, id=key_id, secret_hash=keys.hash_secret(secret, pepper))
    view = key_flow.audit_view(old)
    yield from audit(
        ctx, now, actor, "key.rotate", ("key", key_id), view, view | {"grace_until": until}
    )
    return NewKey(old, keys.format_key(old.kind, old.prefix, secret))
