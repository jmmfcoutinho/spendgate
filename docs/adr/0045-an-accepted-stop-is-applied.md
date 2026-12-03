# ADR-0045: A stop that is accepted is applied, or it is refused

**Status:** Accepted (amends [ADR-0015](0015-readiness-and-shutdown.md), [ADR-0041](0041-the-whole-scope-chain.md); extends [ADR-0040](0040-admin-key-lifecycle.md))
**Date:** 2026-12-01

## Context

An operator engages a kill switch (or a program disables a scope) in an incident and reads "engaged".
Several calls went on all the same:

- **A session.** A `scope` switch or `disable_scope` on a session scope was accepted and stopped
  nothing: both were read on the key's chain, never on the session itself.
- **A hold that was waiting.** On Postgres the hold read the switches first and then queued for its
  locks, up to `lock_timeout` each. A switch that committed meanwhile was not seen. On SQLite holds and
  switches are serialised by the file lock. A disabled scope was also compared with the time the call
  arrived, on the caller's clock, so a wait or a slow clock hid it.
- **A stream waiting for its provider's first byte** was not stopped by a switch, by its session's time
  limit or by the loss of its hold. It ran as long as the provider took, and then started.
- **An open stream of a scope that was disabled** was not stopped at all.
- **A beat that could not read the switches** counted as one that found none: no log line, nothing in
  `spendgate_heartbeat_failures_total`, and streams ran on for as long as the renewals worked.
- **A call waiting to be sent**, for a cooling deployment or between two attempts, was sent anyway.
- The documents promised more than all this: "in-flight streams end at the next event", "running
  streams end within one heartbeat".

## Decision

**A stop binds new calls, on both ledgers (M-29).** The hold reads the switches and the chain, session
included, again after its last lock and behind a **fence**. Holds share the fence until they commit; a
write that stops something conflicts with all of them. So of a hold and a stop, the one that commits
second has seen the first, and once the stop has answered, no later commit of a hold has missed it.

- On Postgres the fence is a table lock on `kill_switches`: `SHARE` for a hold, `ROW EXCLUSIVE` for a
  stop, which is what inserting a switch takes anyway. It is last in the lock order on both sides. A
  hold takes its key row (`FOR KEY SHARE`, what the reservation's foreign key takes) before the budgets
  and the fence, so it waits for nothing while it has the fence, and goes out with the budget locks, so
  it makes no more round trips than before. Admin changes of a key lock it `FOR NO KEY UPDATE`: a
  `FOR UPDATE` would never be granted on a key that always has a hold. SQLite needs none of this: it
  has one writer.
- A stop, and lifting one, sends its write, the fence and the COMMIT in one batch, after the audit row.
  Every hold of every instance waits while the fence is taken, so it is never held over a round trip to
  a gateway. (A libpq without pipeline mode sends the three one after the other.)
- A stop waits for the holds that are between their last lock and their COMMIT: one round trip of that
  instance, or two when the hold crosses a soft threshold. Holds that start meanwhile queue behind the
  stop. If one of the first hangs, the stop fails after `lock_timeout` (2 s by default), with
  `ledger_unavailable`, and is not engaged, and admission is paused for that long; the hung hold is
  ended by `idle_in_transaction_session_timeout` (10 s by default, in spendgate's own sessions). If the
  connection breaks while the COMMIT is out, the answer is `ledger_unavailable` too and the switch may
  be in: look before repeating it.
- The admin key behind the request is checked, and its row locked, when the transaction starts, and its
  expiry once more as the last batch goes out. **A gap stays, on Postgres only:** that batch may then
  wait for the fence, so a key that expires during the wait can still engage or lift a switch, or
  disable a scope (which only stops more), at most `lock_timeout` (2 s by default) after its expiry. A revoked key cannot: the revoke waits for the row
  the write has locked. SQLite has no such wait: it takes its one writer before the key is checked.
- A session is judged before its gate and under its row lock, so an idle one cannot restart out of its
  stop. Retention keeps a session while it is stopped, since a deleted name starts afresh: it locks
  the row and asks again before it deletes, and leaves a row that is locked for its next run.
- A disabled scope is disabled whatever the time in `disabled_at`. Nothing in the API or the CLI sets
  one in advance; a Python caller that passed a future time now gets it at once.

**One that could stop nothing is refused (M-30).** The ledger, which the admin API, the CLI and Python
all go through, refuses a switch on a scope or a key that does not exist (`not_found`), on an admin key
(ADR-0040) and, like `disable_scope`, on a session row that an idle restart has already replaced
(`invalid_request`, saying to name the running session by its path: a switch on that one also stops the
calls still open in the rows its restarts left behind). Engaging takes the session's row lock, so it
cannot lose a race with the restart: the hold locks that row (`FOR UPDATE`) in its first batch, right
after the key row and before it reads the switches, and keeps it until it commits, so a stop on it
waits and then finds the row replaced. A switch written without that lock, by hand or by an instance of
0.6.1 or older, takes only the fence. Behind the fence a restarting hold checks the switches against the
row it renamed too, and is refused and rolled back if one names it (T-KIL-07): that catches such a switch
when it commits before the hold reaches the fence. One that commits later, queued behind the fence, and
any `disable_scope` of 0.6.1 or older (no row lock, no fence) lands on the renamed row and stops nothing:
stop sessions through the ledger, and check a switch written by hand (see operations). The lock order is
unchanged.

Providers and models are names the ledger does not know. The admin API, and so the CLI, refuses a
provider spendgate has no adapter for and a model that is not in the catalog. It accepts one that no
configured deployment uses: such a switch stops nothing until one does. A Python caller of the ledger
may name anything.

**It reaches the calls in flight at a beat (M-31).** Each instance reads the switches once every
`heartbeat_seconds` and judges the calls it had when that read began. A call admitted just before the
stop, whose hold had not answered by then, is judged by the beat after. So a call in flight ends within
two heartbeats of the stop (40 s by default), usually one, plus what a beat itself takes when the
ledger is slow: it runs its steps one after the other, and the renewal comes first.

The hold returns the chain it was admitted
on, so every call is watched from its hold on, on the chain that admitted it. A disabled scope counts
as a switch on it.

| Where the call is | What a stop does | Charge |
|---|---|---|
| not sent (token refresh, a cooling deployment, between attempts, queued for a connection, connecting) | ends it, nothing is sent | 0: released |
| buffered, sent | lets it finish; no further attempt | its usage, as always |
| stream, sent, no head yet | closes the connection, ends it | full hold |
| stream, the head of an error is in, its body is not | closes the connection, ends it | 0 if it is one of the `free_statuses` (429, 529), else full hold |
| stream, open | closes the connection, ends it | final usage if seen, else full hold |

The same holds for a session's time limit (streams only) and for a hold that a renewal finds gone. The
last was charged in full by the sweeper, which is final: a call that was not sent yet costs its hold all
the same, and its answer never says 0.

*When a request has left* is asked of the transport: httpcore reports each step of a request, and all of
connecting, TLS and asking a proxy for a tunnel comes before the request's headers. Whatever is not
known to come before them counts as sent. Only a client spendgate builds is asked (the gateway's, and
library mode's unless you pass it a `client`): with any other, a call counts as sent from the start of
its attempt. What has not left costs nothing whoever ends it: a stop, a client that leaves, the deadline.

*The charge of a stream stopped before its head.* It was sent, so the provider may have done the work
and bill it, and nothing it reported is known: that is the case M-13 charges in full, whoever ends
the call (a client that leaves at that moment pays the same). It is not `not_processed`, so a release
would be wrong. It is also what the same stream costs when it is stopped just after its head.
The row is `stream_broken` with the reason as its `error_code`.

*A buffered call that was sent* is left alone on purpose: the provider does that work whether or not
anybody reads the answer, so a cut saves nothing and charges the full hold where usage would be less.

The client of a call stopped before its stream began gets a plain error: `kill_switch` (503),
`session_limit_reached` (402) or, when its hold was lost or the switches cannot be read,
`upstream_unavailable` (502) if it was sent and `ledger_unavailable` (503) if not. `x-should-retry` is
`false` on all but the last. A `kill_switch` answer may therefore carry a cost: the header says so. When
the sweeper had charged the hold already, no answer says that it cost nothing.

**A read that fails is a failed beat (M-32).** It is logged (`heartbeat step failed
step=watch_streams`) and counted in `spendgate_heartbeat_failures_total{step="watch_streams"}`. A call is
ended as if a switch named it, with the new `error_code` `switches_unreadable`, at the first failed beat
that is at least a lease after the last good check of that call (the one in its hold is the first) and
at least the second failed beat in a row. With the defaults that is the third failed beat. With a
heartbeat above half a lease it is the second, so up to two heartbeats after that check: one failed
read never ends a call.

**The lease of a waiting stream** is the one the ledger wrote, moved only by renewals that returned it
(#125): a head slower than a lease no longer ends the stream.

## Options left to the maintainer

Built as described above; each can be changed without touching the rest.

- *How long a stream runs unread.* A lease, and at least two failed beats (built): about as long as an
  unrenewed lease lasts. One beat: like a failed renewal, but a single statement timeout would then
  charge every open stream in
  full. Never: what was there before, without the silence. A config key was not added.
- *A stream that was sent and waits for its head.* Cut at the beat (built). Cut when it opens: the same
  full hold, but a head that turns out to be a free 429 or a 4xx costs nothing, and the provider works
  on until then, up to `max_request_seconds`.
- *Sent buffered calls.* Finish (built). Cut: bounds the wait, always costs the full hold.
- *A session switch* stops one session of one key. The caller can open another under another name,
  within `max_new_sessions_per_hour`. Refusing session targets altogether would be simpler; stop
  a key or a scope to stop a caller.

## Alternatives rejected

- **Read the switches again after the locks, without a fence.** A switch can still commit between
  that read and the hold's COMMIT, and a paused process makes that gap as long as the pause.
- **An advisory lock.** The same, but a switch inserted by an older version or by hand would not
  take it.
- **`SERIALIZABLE` holds.** Aborts and retries on the hottest rows.
- **Check before every chunk.** A ledger read per chunk; the beat bounds it well enough.
- **Check the admin key again once the fence is granted** (closes the gap above). It takes one more
  round trip with the fence held, so a pause of the instance that stops (a garbage collection, a
  starved CPU) stalls every hold of every instance. Measured on Postgres: the fence was held about
  6 ms, at most 20 ms, with no pause, and holds were within noise; with one pause there of 0.5 s, every
  concurrent hold waited 0.5 s; of 3 s, they failed with `ledger_unavailable` after `lock_timeout`, and
  such a pause lasts up to `idle_in_transaction_session_timeout` (10 s). Checking it with the database's
  clock in the last batch would cost nothing, but mixes the database's clock with the gateway's, by
  which ADR-0040 judges an expiry.

## Consequences

- **This change depends on the circuit breaker's probe permit (ADR-0043).** A call the beat stops may
  be the one probe a half-open breaker lets through. Its place must be given back when it ends: with
  no result, the breaker would wait for one that never comes and refuse every call to that deployment
  until the gateway restarts. ADR-0043's permit gives it back whatever ends the call; ship the two
  together. T-BRK-01 (`tests/integration/test_kill_probe.py`) checks it, and is skipped where the
  permit is missing.
- Migration: none. Configuration: none. New `calls.error_code` value `switches_unreadable`; `lease_lost`,
  `kill_switch` and `session_time` now also appear on calls whose stream never started.
- **Switches engaged on sessions before this release start to work** when it is installed, except those
  on a session that was restarted since: lift them and name the running one.
- **Rolling upgrade.** Until the last instance of 0.6.1 or older is gone: its holds do not take the
  fence and keep the old race; a switch it engages is fenced (the insert takes the lock), a scope it
  disables is not; its retention still deletes a stopped session, whose name is then free (only one
  closed for longer than `retention_days`). An admin change of a busy key sent to it may time out, as
  it locks the key against the new instances' holds: send it, a revoke above all, to a new instance.
- A database role without `UPDATE`, `DELETE` or `TRUNCATE` on `kill_switches` (any one of them) cannot
  hold: `SELECT` and `INSERT` do not allow the fence. Nor can one without `UPDATE` on `keys`, which the
  row lock needs. See the upgrade steps in operations.
- Each beat with calls in flight now reads the switches, also when only buffered calls are.
- Cost, measured on a busy laptop against a Postgres next to it: 13% fewer holds and settles a second
  when they spread over 16 budgets, within noise on one budget. Admin changes of a key no longer stop
  that key's holds.
- A session that leaves a transaction open after writing to `kill_switches` stops admission everywhere
  until it ends: every hold waits `lock_timeout` and is refused, and while all pool connections wait,
  renewals and the switch read queue behind them. spendgate never does (see above). By hand, use the
  CLI, or one statement in autocommit: psql has no `idle_in_transaction_session_timeout` of its own.
