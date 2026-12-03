# ADR-0041: The whole scope chain or no call, and key changes judged on the key as locked

**Status:** Accepted (amends [ADR-0030](0030-session-budgets-only-narrow.md); extends [ADR-0040](0040-admin-key-lifecycle.md))
**Date:** 2026-11-30

## Context

Budgets, scope kill switches and disabled scopes are found by walking from a call's scope up to its
org. A review found four ways around what the admin API promises.

- **The walk could stop before the org.** It was cut at six links. Scopes an admin creates are at
  most four deep and a session adds one, but a key could be created on a session scope, its sessions
  nested under that session, and so on. `keys:write` alone, the role that must not grant spend room,
  could in five calls put the org (its budget, its kill switch) beyond the end of the walk.
- **`PATCH /keys/{id}` was not one step.** It read the key, checked the change against what it read,
  and wrote the whole policy back in another transaction, so it could restore a session budget that
  a `budgets:write` holder had lowered in between. And the rule compared one call at a time:
  removing `session_defaults` and putting them back raised a bound that one call may not raise.
- **It applied the expiry first**, so a body refused for another field had already ended the key
  (0.6.0 and 0.6.1).
- **Handlers used a time taken before the body arrived**, and the body had no deadline. A request
  held open for hours could still clear the expiry of a key that had expired meanwhile, and its
  audit row carried the time it was opened.

## Decision

**The chain (M-24).**

- One statement reads the links and their budgets together, so a budget is only ever found on a
  link of the chain that was checked. The walk stays bounded (a cycle ends), and its result counts
  only if it is whole: it reaches an org with no parent, and every scope is strictly below its parent
  in `org > project > service > user > session`. A chain cut short, out of order or circular is
  refused `forbidden` (`details.reason` `scope_chain`) before the session, the budgets or anything
  else is touched. No walk, however long, is admitted on part of its chain.
- A call with a session reads the chain again from the session row and requires the same, and that
  the session hangs directly from the key's scope.
- The stream watch uses the chain the hold returned (ADR-0045; it had its own walk before, which
  refused a missing link). A session row that is gone when its clock is read ends the call
  `ledger_unavailable` before anything is sent, as when the read fails.

**Keys and session scopes.** A session belongs to one key and is created by its calls. Three options
were weighed for a key placed on one:

1. *Allow it and walk further.* Any bound can be nested past, and an unbounded walk makes the cost of
   each admission the caller's choice.
2. *Allow it, but no sessions below.* Six links at most. But such a key spends against the session's
   budget without its step, time or idle limits, and while it exists the session cannot be purged.
   Nothing documents a use.
3. ***Refuse it* (chosen).** No key is created or rotated on a session scope, nor put there through the
   ledger's own `add_key_record`
   (`invalid_request`), so sessions never nest.

A key that already is on a session scope is refused on every call, `forbidden` with `details.reason`
`key_on_session`, whatever its chain looks like; leaving some of them working would leave a chain
nobody can promise to walk. It can still be listed, read, changed, expired and revoked, not
rotated. `GET /admin/v1/keys?on_session=true` (`spendgate keys list --on-session`, which reads every page) finds
them all.
Scopes and calls below a nested session keep their history; holds still open settle as they were
taken.

**Retention.** Keys are never deleted, so a session with a key on it, revoked or not, or with a scope
below it, can never be deleted either. It used to make the whole batch of the purge fail, at every
run, so no closed session was ever purged again. The purge now passes such a session by and deletes
the rest; that one row (with its budget) stays. Its calls and reservations age out as any other's.

**Key changes.** `PATCH /keys/{id}` locks the key, decides on the row it locked and writes it, all in
one transaction: a refusal at any step changes nothing and writes no audit row. The rule of ADR-0030
is now what its sentence says: without `budgets:write` a caller may **only narrow** what sessions can
spend: the session budget, the new-session bound and `session_required`. The other session limits
(`max_steps`, `max_seconds`, `idle_seconds`) stay `keys:write`'s to set, change and clear, as ADR-0030
says, also where they happen to hold spending down. Setting, raising **or clearing** `session_defaults.budget_nano`, raising or lifting
`max_new_sessions_per_hour`, and dropping `session_required` are refused (`forbidden`, `param` naming
the field). A key without session defaults compares as a new key's defaults (no budget, 60 an hour,
not required) on both sides of the change, so a sequence of calls gets exactly as far as one call.

**Body, key, clock: in that order.** An admin request is authenticated, its body is read within 1 MiB
and `server.body_read_timeout_seconds` (30 by default; 408 after that, and, as on the data plane, for a
body that brings less than 1 KiB in a 5-second window before it is complete), the key
is checked again, the clock is read, and only then does the handler run. Handlers cannot get a body
or a time any other way, so this holds for every one of them, also those that take no body. What
happens after that, waiting for the ledger included, is bounded by ADR-0040: the key is checked and
the time read again inside each write's transaction.

## Consequences

- A deployment with keys on session scopes finds them refused after upgrading. Create a key on the
  scope the session is under instead, and revoke the old one.
- `keys:write` without `budgets:write` can no longer clear a session budget or `session_required`, and
  a PATCH of `session_defaults` must repeat the stored `budget_nano` and `max_new_sessions_per_hour`
  (the object is replaced as a whole). Give such changes to a key that also holds `budgets:write`.
- Still possible, as before: a `keys:write` holder can create another key on the same scope, without
  session limits, inside the same shared budgets (TH-02).
- Usage reports attribute past calls of nested sessions deeper than four scopes to no project or
  service. `by=scope` and the scope filter use paths and include them.
- An admin body that takes longer than the deadline, or trickles, gets 408.
- No migration, configuration or dependency change; one new query parameter. Admission sends one
  statement fewer.
