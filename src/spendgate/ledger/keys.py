"""Virtual and admin key material, verification and the in-process lookup cache.

Format (scannable, fixed width, lowercase hex; a secret scanner can match it with a regex):

    data plane   sg-<prefix>-<secret>     \\bsg-[0-9a-f]{12}-[0-9a-f]{48}\\b
    admin plane  sga-<prefix>-<secret>    \\bsga-[0-9a-f]{12}-[0-9a-f]{48}\\b

`prefix` is a public random id (48 bits, unique index) used to find the row; `secret` is 192
random bits from `secrets`. Only the prefix and `HMAC-SHA256(pepper, secret)` are stored. HMAC
rather than `SHA-256(secret || pepper)`: it is the standard keyed construction (no length
extension, no concatenation ambiguity) and costs the same. A slow KDF is not needed because the
secret is 192 random bits, not a human password. The pepper comes from the caller (config:
`env:`/`file:`), is never written to the database, and without it a stolen ledger cannot be used
to check guesses.

Cache: `KeyService` keeps the stored row (never the secret) per prefix for `ttl_ms`, so a hot
key costs no query. The hash comparison, expiry and kind checks run on every request, so a
rotation grace period ends exactly on time. A revoke or rotate made through this service drops
the entry at once; another process notices it at most `ttl_ms` later, which is the documented
revocation bound (T-AUTH-03). Malformed keys never reach the ledger. A well-formed prefix the
ledger does not know (or that is revoked) is remembered for `min(ttl_ms, 1 s)`, so a client
retrying one bad key in a loop costs one read a second, not one per request (SR-11); a flood of
distinct random prefixes still costs a read each, and only that (accepted risk R-06 in the threat
model, pinned by T-AUTH-06). A key created or rotated through this service counts as a change, like
a revoke: once the ledger call returns, the negative entries are cleared and a lookup that read the
ledger before that is not kept, so no "not found" read before the key existed survives it (#171).
Single event loop only: the caches have no lock.
"""

import hashlib
import hmac
import re
import secrets
from collections import Counter, OrderedDict
from collections.abc import Callable
from copy import copy
from dataclasses import dataclass
from typing import Final

from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.pepper import MIN_PEPPER_BYTES
from spendgate.core.policy import KeyPolicy
from spendgate.ledger.admin_port import AdminLedger
from spendgate.ledger.key_types import (
    AdminScope,
    KeyChange,
    KeyKind,
    KeyRecord,
    KeySpec,
    NewKey,
    Principal,
    StoredKey,
)

PREFIX_HEX: Final = 12
SECRET_HEX: Final = 48
_KIND_TAG: Final = {KeyKind.API: "sg", KeyKind.ADMIN: "sga"}
_KEY = re.compile(rf"(sga?)-([0-9a-f]{{{PREFIX_HEX}}})-([0-9a-f]{{{SECRET_HEX}}})")
_MAX_KEY_LEN: Final = 4 + PREFIX_HEX + 1 + SECRET_HEX
_UNAUTHORIZED: Final = Refusal(ErrorCode.UNAUTHORIZED, "Invalid or missing API key.")
_FORBIDDEN: Final = Refusal(ErrorCode.FORBIDDEN, "This key may not do that.")
CACHE_TTL_MS: Final = 5_000  # how long another process may still accept a revoked key
_MISS_TTL_MS: Final = 1_000
# Compared against when the prefix is unknown, so a miss costs the same compare as a hit.
_DUMMY_HASH: Final = "0" * 64


@dataclass(frozen=True, slots=True)
class ParsedKey:
    kind: KeyKind
    prefix: str
    secret: str


def new_prefix() -> str:
    return secrets.token_hex(PREFIX_HEX // 2)


def new_secret() -> str:
    return secrets.token_hex(SECRET_HEX // 2)


def format_key(kind: KeyKind, prefix: str, secret: str) -> str:
    return f"{_KIND_TAG[kind]}-{prefix}-{secret}"


def parse_key(raw: str) -> ParsedKey | None:
    """Shape check only, no I/O: anything else is refused before a database is touched."""
    if len(raw) > _MAX_KEY_LEN:
        return None
    match = _KEY.fullmatch(raw)
    if match is None:
        return None
    kind = KeyKind.ADMIN if match[1] == "sga" else KeyKind.API
    return ParsedKey(kind, match[2], match[3])


def hash_secret(secret: str, pepper: bytes) -> str:
    # The config already refuses a short pepper (exit 3); this guards every other caller.
    if len(pepper) < MIN_PEPPER_BYTES:
        raise ValueError(f"the key pepper must be at least {MIN_PEPPER_BYTES} bytes")
    return hmac.new(pepper, secret.encode(), hashlib.sha256).hexdigest()


def _matches(stored: StoredKey | None, presented: str, now: int) -> bool:
    """Whether `presented` (a hash) is the key's secret or a retired one still in its grace.

    Every candidate is compared in constant time and none is skipped on a match, so the time
    taken says nothing about which one matched; a miss costs the same compare as a hit.
    """
    if stored is None:
        hmac.compare_digest(_DUMMY_HASH.encode(), presented.encode())
        return False
    found = hmac.compare_digest(stored.secret_hash.encode(), presented.encode())
    for retired, retire_at in stored.retired:
        same = hmac.compare_digest(retired.encode(), presented.encode())
        found |= same and now < retire_at
    return found


class KeyService:
    """Create, verify and change keys over any ledger; owns the pepper and the lookup cache."""

    def __init__(
        self,
        ledger: AdminLedger,
        pepper: bytes,
        *,
        ttl_ms: int = CACHE_TTL_MS,
        max_entries: int = 1_024,
    ) -> None:
        hash_secret("", pepper)  # validates the pepper at start, not on the first request
        if ttl_ms < 0 or max_entries < 1:
            raise ValueError("ttl_ms must not be negative and max_entries must be at least 1")
        self._ledger = ledger
        self._pepper = pepper
        self._ttl_ms = ttl_ms
        self._max = max_entries
        self._cache: OrderedDict[str, tuple[StoredKey, int]] = OrderedDict()
        self._misses: OrderedDict[str, int] = OrderedDict()  # prefix -> when it was not found
        self._rereads: OrderedDict[str, int] = OrderedDict()  # prefix -> when a mismatch re-read it
        # key id -> prefix, for `still_active`. A key's prefix never changes (a virtual key rotates
        # in place, an admin key into a new key), so an entry can only be missing, never wrong;
        # it is bounded like the cache.
        self._prefixes: OrderedDict[str, str] = OrderedDict()
        # Counts the changes made through this service and its views (shared, so not a plain int).
        self._changes = Counter[str]()

    # --- verification ---

    async def verify_api(self, raw: str, now: int) -> Principal | Refusal:
        """A data-plane key to its principal, or `unauthorized` (never says why)."""
        return await self._verify(raw, now, KeyKind.API)

    async def verify_admin(self, raw: str, now: int, required: AdminScope) -> Principal | Refusal:
        """An admin key holding `required`: else `unauthorized` (bad key) or `forbidden` (scope)."""
        found = await self.identify_admin(raw, now)
        if isinstance(found, Refusal) or required in found.admin_scopes:
            return found
        return _FORBIDDEN

    async def identify_admin(self, raw: str, now: int) -> Principal | Refusal:
        """The admin key behind `raw` whatever its scopes, or `unauthorized`. It admits nothing:
        `verify_admin` does; this names the key of a `forbidden` refusal in its log line."""
        return await self._verify(raw, now, KeyKind.ADMIN)

    async def _verify(self, raw: str, now: int, kind: KeyKind) -> Principal | Refusal:
        parsed = parse_key(raw)
        if parsed is None or parsed.kind is not kind:
            return _UNAUTHORIZED
        presented = hash_secret(parsed.secret, self._pepper)
        stored = await self._lookup(parsed.prefix, now)
        matches = _matches(stored, presented, now)
        if stored is not None and not matches and self._may_reread(parsed.prefix, now):
            stored = await self._lookup(parsed.prefix, now, fresh=True)  # rotated elsewhere?
            matches = _matches(stored, presented, now)
        if stored is None or not matches:
            return _UNAUTHORIZED
        rec = stored.record
        if rec.kind is not kind or rec.revoked_at is not None:
            return _UNAUTHORIZED
        if rec.expires_at is not None and now >= rec.expires_at:
            return _UNAUTHORIZED
        return Principal(rec.id, rec.kind, rec.scope_id, rec.policy, rec.admin_scopes, presented)

    def _may_reread(self, prefix: str, now: int) -> bool:
        """A cached key whose secrets do not match is read again, at most once a second per
        prefix: a rotation made by another process is then taken at once, and a client retrying a
        wrong secret costs one read a second, as an unknown prefix does (SR-11)."""
        if self._ttl_ms == 0:
            return False  # nothing is cached: the read was fresh
        last = self._rereads.get(prefix)
        if last is not None and 0 <= now - last < _MISS_TTL_MS:
            return False
        self._rereads[prefix] = now
        self._rereads.move_to_end(prefix)
        while len(self._rereads) > self._max:
            self._rereads.popitem(last=False)
        return True

    async def still_active(self, principal: Principal, now: int) -> bool:
        """Whether `principal`'s key is still unrevoked and unexpired, through the cached lookup.

        Not a second authentication: the secret is not presented again. A revoke through this
        service is seen at once; one made elsewhere within `ttl_ms`, the same bound as
        `verify_api`. The secret `verify_api` matched must still be live: one a rotation ended
        meanwhile (ADR-0056) is refused like a revoked key.
        """
        prefix = self._prefixes.get(principal.key_id)
        stored: StoredKey | None = None
        if prefix is None:  # pushed out of the bounded map meanwhile: read the record by id
            record = await self._ledger.get_key(principal.key_id)
            if record is not None and principal.secret_hash is not None:
                stored = await self._ledger.find_key(record.prefix)  # as fresh, and not cached
                record = stored.record if stored is not None else None
        else:
            stored = await self._lookup(prefix, now)
            record = stored.record if stored is not None else None
        if record is None or record.id != principal.key_id or record.kind is not principal.kind:
            return False
        if principal.secret_hash is not None and not _matches(stored, principal.secret_hash, now):
            return False  # its secret was rotated out meanwhile
        expired = record.expires_at is not None and now >= record.expires_at
        return record.revoked_at is None and not expired

    async def _lookup(self, prefix: str, now: int, *, fresh: bool = False) -> StoredKey | None:
        hit = self._cache.get(prefix)
        if hit is not None and not fresh and 0 <= now - hit[1] < self._ttl_ms:
            self._cache.move_to_end(prefix)
            return hit[0]
        self._cache.pop(prefix, None)
        missed = self._misses.get(prefix)
        if missed is not None and 0 <= now - missed < min(self._ttl_ms, _MISS_TTL_MS):
            return None
        self._misses.pop(prefix, None)
        changes = self._changes.total()
        stored = await self._ledger.find_key(prefix)
        if changes != self._changes.total():
            return stored  # read before a change: good for the call that asked, not to be kept
        if stored is not None and stored.record.revoked_at is None:
            self._cache[prefix] = (stored, now)
            self._prefixes[stored.record.id] = prefix
            self._prefixes.move_to_end(stored.record.id)
            while len(self._cache) > self._max:
                self._cache.popitem(last=False)
            while len(self._prefixes) > self._max:
                self._prefixes.popitem(last=False)
        elif self._ttl_ms > 0:  # unknown or revoked: remember briefly, bounded like the cache
            self._misses[prefix] = now
            while len(self._misses) > self._max:
                self._misses.popitem(last=False)
        return stored

    def invalidate(self, key_id: str) -> None:
        self._changes["made"] += 1
        for prefix in [p for p, (s, _) in self._cache.items() if s.record.id == key_id]:
            del self._cache[prefix]

    def _key_made(self) -> None:
        """After a key was (or may have been) made: a prefix that was unknown a moment ago may be
        the new key's. A lookup that read before now is not kept, and none that ended is."""
        self._changes["made"] += 1
        self._misses.clear()

    # --- admin operations: the ledger does the transaction, this drops stale cache entries ---

    async def create_key(self, spec: KeySpec, *, actor: str, now: int) -> NewKey:
        try:
            return await self._ledger.create_key(spec, pepper=self._pepper, actor=actor, now=now)
        finally:
            self._key_made()

    async def create_key_once(self, spec: KeySpec, *, actor: str, now: int) -> NewKey | None:
        """None when a key of that name, kind and scope exists; two callers never both create it."""
        try:
            return await self._ledger.create_key_once(
                spec, pepper=self._pepper, actor=actor, now=now
            )
        finally:
            self._key_made()

    async def revoke_key(self, key_id: str, *, actor: str, now: int) -> KeyRecord:
        try:
            return await self._ledger.revoke_key(key_id, actor=actor, now=now)
        finally:
            self.invalidate(key_id)

    def through(self, ledger: AdminLedger) -> "KeyService":
        """The same service and caches, writing through another view of the ledger."""
        view = copy(self)
        view._ledger = ledger
        return view

    async def rotate_key(
        self, key_id: str, *, grace_ms: int, actor: str, now: int, revoke_old: bool = False
    ) -> NewKey:
        try:
            return await self._ledger.rotate_key(
                key_id,
                grace_ms=grace_ms,
                pepper=self._pepper,
                actor=actor,
                now=now,
                revoke_old=revoke_old,
            )
        finally:
            self.invalidate(key_id)
            self._key_made()

    async def update_key(
        self, key_id: str, decide: Callable[[KeyRecord], KeyChange], *, actor: str, now: int
    ) -> KeyRecord:
        try:
            return await self._ledger.update_key(key_id, decide, actor=actor, now=now)
        finally:
            self.invalidate(key_id)

    async def set_key_policy(
        self, policy: KeyPolicy, *, name: str | None = None, actor: str, now: int
    ) -> KeyRecord:
        try:
            return await self._ledger.set_key_policy(policy, name=name, actor=actor, now=now)
        finally:
            self.invalidate(policy.id)
