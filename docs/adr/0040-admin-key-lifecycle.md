# ADR-0040: Admin keys are listed, stopped and rotated on the host, and nowhere else

**Status:** Accepted (corrects [ADR-0032](0032-bootstrap-secrets-file.md), consequences)
**Date:** 2026-11-30

## Context

Admin keys (`sga-`) can mint virtual keys, raise budgets and lift kill switches. They are created by
`spendgate migrate --bootstrap`. Nothing shipped could end one:

- The admin API manages virtual keys only: revoke, rotate and `PATCH` answer `not_found` for an
  admin key. The `--local` commands run the same handlers, so the host got the same answer,
  although ADR-0032 told operators to use `spendgate keys rotate|revoke --local`.
- A `key` kill switch naming an admin key was accepted (201, "engaged") and changed nothing: a
  switch stops calls to providers, and an admin key makes none. An operator in an incident was told
  the key had been stopped.
- Removing the entry from `bootstrap.keys` changes nothing (bootstrap is create-only), no setting
  gave a bootstrap key an expiry, and a new pepper ends every key, the applications' included.
- An admin request is authenticated before its body is read, and the admin API puts no limit on how
  long a body takes. So even a revoke written straight to the ledger did not stop a request opened
  before it: its sender could finish the body, and the write, at any later time.

## Decision

- **A host-side command group, `spendgate admin-keys list|revoke|rotate|expire --local`.** It opens
  the ledger in `--config` directly, which is the host's authority already documented for `--local`
  (whoever holds the ledger and the pepper can do all of this anyway). `--local` is required; without
  it the command exits 2 and sends nothing. A key is named by its id or by its prefix (the middle of
  `sga-<prefix>-<secret>`, which is all an operator with a leaked string has). The argument is never
  echoed, in case the whole secret was pasted. Only admin keys match.
- **`revoke`** ends the key for good. Once it has answered, no write of that key commits on any
  gateway (see the check in the write's transaction, below). A gateway that has the key cached still
  lets its requests in, so answers its reads, for up to the key cache TTL (5 s); a read let in before
  that may finish after it. Revoking a revoked key succeeds and changes nothing.
- **`rotate`** issues a replacement with the same name, scopes and expiry. The grace period is 0
  unless `--grace-seconds` asks for one (at most 7 days): for a leaked key, an hour of grace by
  default would be a success message for a key that still works. With grace 0 the old key is revoked,
  not only expired, in the same transaction that makes the new one, because an expiry is judged by each
  gateway's own clock and a revoke is not: whatever happens to the secret after that (a full disk, an
  interrupt), the old key has stopped, and the error names the new key to rotate again. The
  secret goes to stderr only when that is a terminal, else to `--secrets-file` (a new 0600 file); with
  neither, or when the file cannot be created, it exits before any key is changed (ADR-0032).
- **`expire --at`** sets the expiry. It follows the rule for virtual keys: on a key that expired or
  was replaced the expiry only moves earlier. A revoked key is refused.
- **Every change is audited** in the same transaction, under the actor `cli`, as any `--local` change.
- **Nothing is added to the admin API.** No admin key can list, read, revoke, rotate, expire or mint
  another one over HTTP, whatever its scopes. Otherwise a leaked `keys:write` key could revoke the
  operator's keys, or rotate one and keep the replacement.
- **A kill switch that names an admin key is refused** (`invalid_request`, 400) by the ledger flow,
  whoever calls it; the message names the command that works. `keys revoke|rotate|update` on an id the
  API does not know print the same pointer after `not_found`.
- **Global and scope switches keep their meaning:** they stop provider calls and never the admin API,
  which is what lifts them.
- **A body is followed by a second look at the key.** After a request body has arrived, and before
  the handler acts on it, the key is checked again for revocation and expiry through the same cached
  lookup as authentication. `--local` requests have no key and skip it.
- **The key is checked a last time inside the transaction of every admin write.** Whatever was
  checked before it, a write still has to wait for the ledger, and whoever sends enough of them
  decides how long: a review had thousands of queued writes commit up to 106 s after the revoke,
  dated before it. So each write first locks and reads its key's row, refuses (`unauthorized`) a key
  revoked or expired by then, and takes its time, and that of its audit row, from the clock at that
  point. The lock is held until the write commits: a write either commits before the revoke, which
  waits for it, or sees it. A lock does not stop the clock, so the expiry is checked once more when
  the write has done everything but commit, after any wait for another row. While one admin key's
  row is locked no write of it locks another's: an admin key it names is refused as not found before
  any lock, else two keys that name each other would deadlock and the revoke of either with them. One wrapper around the transaction does this, so a new write cannot
  forget it.
- **One admin key has at most 8 requests running at once per gateway process**, reads included,
  counted from when their body has arrived; more are refused `rate_limited` (429, `Retry-After: 1`)
  before their handler runs. What a refused request has cost by then is its authentication: nothing in
  the ledger while the key is cached, one read of the key's row for each request that arrives in the
  moment the cached entry has run out (there is no single flight). Writes are counted so that a revoke
  finds a short line of them at the key's row. Reads take no lock a host command waits for; they are
  counted because they fill the gateway's own line (the Postgres pool, the SQLite thread queue) at the
  cost of other keys and of calls.
- **`revoke` tries the revoke itself again** while the ledger cannot take it, up to 15 times, and says
  so (a closed stderr does not stop it). Opening the ledger and finding the key are not tried again: they
  fail with nothing changed, after the ledger's own timeout (30 s for a locked SQLite file). On Postgres it
  waits at most 2 s for the key's row (`lock_timeout`) at each attempt. If all fail it exits 5 and says
  the key is not known to be revoked: run it again until it answers. An interrupted `admin-keys` command exits 5 too, never 0.
- **Bootstrap is unchanged.** It finds existing keys by name, kind and scope, revoked, expired and
  rotated ones included, so it neither recreates nor revives a stopped admin key. Now tested. To
  make a fresh one (say, after revoking the last), declare it under a new name.

### First rejected, then taken

**Checking the key inside every admin write's transaction** was rejected at first: the TTL was thought
to bound the delay, for less change. It does not. The TTL bounds how old a check can be when a request
is let in, not how long the request then waits for the ledger, and that wait is the sender's to choose.
The cost turned out small: one primary-key read per admin write, not measurable on SQLite and about
0.8 ms on Postgres (from 4.3 to 5.1 ms, on a busy machine). On Postgres the writes of **one** admin
key no longer run in parallel (eight at once went from about 380 to 200 writes a second); writes
of different keys still do.

### Alternatives rejected

- **Apply the kill switch to admin keys.** Then `budgets:write` could stop any admin key over HTTP: a
  leaked one could lock the operator out, and the operator could lock out themselves with the key
  needed to lift it.
- **Let the API manage admin keys under a new admin scope.** Needs a config, API and stored-scope
  change, and whoever leaks that scope's key holds all of them. The host path has no such key.
- **Let the `keys` handlers accept admin keys when the caller is `--local`.** Less code, but it puts
  the branch into the HTTP handlers, where one wrong flag exposes every admin key, and it would print
  rotated secrets as `keys rotate` does.
- **Make bootstrap revoke keys whose entry was removed.** A typo in a config would end live keys.

## Consequences

- An operator can stop a leaked admin key with one command on the host, without touching any other
  key. It needs access to the host, its config and its secrets, as every `--local` command does.
- A `key` kill switch naming an admin key now fails where it used to "succeed". Switches of that kind
  engaged before upgrading stay listed and still stop nothing: revoke those keys.
- An admin request whose key is revoked or expires while its body is in flight gets 401, and so does a
  write whose key is revoked or expires before the write has done everything but commit.
- A client that sends more than 8 admin requests at once on one key gets 429 for the rest.
- Not stopped by a revoke: what the key already did. Virtual keys it created or rotated, budgets and
  grants it changed and switches it lifted stay (runbook in
  [operations](../operations.md#a-leaked-admin-key)).
- Virtual keys behave as before. No ledger schema, configuration, endpoint, error code or dependency
  change. Test ids T-ADM-08 to T-ADM-12.
