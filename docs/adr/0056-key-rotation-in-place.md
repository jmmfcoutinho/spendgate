# ADR-0056: A virtual key rotates in place

**Status:** Accepted (amends [ADR-0030](0030-session-budgets-only-narrow.md) for virtual keys: a
rotation no longer makes a new key, so there is no lineage to follow for keys rotated from 0.8.0 on)
**Date:** 2026-12-06

## Context

Up to 0.7.x, `spendgate keys rotate` and `POST /admin/v1/keys/{key_id}/rotate` issued a new key (new
id, new prefix) with the old key's settings, set the old key's expiry to the end of a grace period
(one hour by default) and linked the two (`replaces_key_id`) so that a key kill switch on the old key
also stopped the new one (M-18). That had costs an operator could notice:

- The key's id changed, so anything that named it (dashboards, usage queries by key, kill switches,
  scripts) had to follow the new id, and its limits were counted afresh on the new key.
- Rotating again during the grace period added one more live key each time, each with the old
  key's expiry: several keys worked until then, and the operator had to revoke the extra ones.
- An operator rotating because a secret leaked had to remember to pass `--grace-seconds 0`, or the
  leaked secret kept working for an hour.

Other gateways (LiteLLM's key regenerate, for one) keep the key and change only its secret.

## Decision

1. A virtual key rotates **in place**. The key keeps its row: id, prefix, name, scope, limits,
   allowed models, counters, expiry and history. Only its secret changes, so the key format
   `sg-<prefix>-<secret>` keeps its prefix and the lookup by prefix is unchanged. The response (API
   and CLI) returns the same key id with the new secret, once.
2. The secret a rotation replaces is kept as a hash (HMAC, like the current one) in a new table,
   `key_retired_secrets (key_id, secret_hash, retire_at)` (migration 0005 on SQLite and Postgres,
   an expand step with no foreign key, so 0.7.x still starts on it). A call authenticates with the current secret, or with a retired one before its
   `retire_at`, and only while the key itself is unrevoked, unexpired and not stopped by a key kill
   switch: those are on the key, so they bind every secret. Every candidate is compared in constant
   time and none is skipped on a match.
3. **No grace by default.** The old secret stops at once unless a grace is given (`--grace-seconds`,
   `grace_seconds`, at most seven days as before). A grace never outlives the key's own expiry.
4. **Rotating again is always allowed.** A retired secret still in its grace keeps its own deadline,
   except that a rotation **with no grace ends every retired secret of the key at once**, so a
   "rotate now" after a leak leaves only the newest secret working.
5. One `key.rotate` audit row on the key (no `key.create`); it records when the old secret stops
   (`grace_until`), never a secret or a hash.
6. A gateway process that cached the key before another process rotated it reads the key again when
   a presented secret does not match, at most once a second per key: the new secret works at once
   there, unless a mismatch on that key already used the re-read in the last second, in which case
   it can be refused for up to a second; and a client retrying a wrong secret costs one ledger read
   a second, as an unknown prefix does (SR-11). The end of a retired secret is seen by other processes within the key cache
   TTL (5 s), the bound a revoke already has (T-AUTH-03). The check after a request body has arrived
   (`still_active`) also requires the secret that authenticated the call to be still live.

**Unchanged.** Admin keys (`spendgate admin-keys rotate`, [ADR-0040](0040-admin-key-lifecycle.md))
still rotate into a new key that stops the old one at once unless told. Keys rotated before 0.8.0
(separate rows linked by `replaces_key_id`) keep working until their expiry, a key kill switch still
follows that lineage (M-18), and their expiry can still only be moved earlier. A key rotated in place
is not "replaced", so its expiry can be set, moved or cleared like any key's. A revoked or expired key
is still not rotated (`conflict`), nor is a key on a session scope (ADR-0041). There is no
scheduled rotation.

## Consequences

- Breaking for scripts that expected a new key id from a rotation, or relied on the old one-hour
  grace: pass a grace to keep the old overlap.
- Retired secrets past their deadline are deleted by the key's next rotation; until then they are
  refused. The table holds hashes only; a rolled-back 0.7.x ignores it (the key then accepts only its
  newest secret).
- A process that has not yet seen a rotation without grace may accept the old secret for up to the
  key cache TTL, as it may a revoked key.
- The number of retired secrets per key is not capped: only an admin key with `keys:write` can add
  them, and each lasts at most seven days and is deleted by the key's next rotation once ended.

## Rejected

- **Keep new rows, default the grace to 0.** Fixes the leaked-secret default but keeps the id churn,
  the extra live keys and the lineage on every rotation.
- **One previous secret column on `keys`.** Simpler, but a second rotation during a grace would have
  to either cut the first retired secret short or refuse the rotation.
