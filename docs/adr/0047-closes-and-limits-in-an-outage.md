# ADR-0047: Closes, renewals and limits when the ledger is slow or away

**Status:** Accepted (amends [ADR-0012](0012-bounded-ledger-waits.md), bounded ledger waits)
**Date:** 2026-12-01

## Context

A close the ledger does not take is kept in memory and retried at each heartbeat; the sweeper is the
backstop, and charges the hold. Five things around it did not keep what the documents promise:

- the retries ran one by one before the lease renewal, those of holds that never committed for ten
  leases, so a ledger that refused many holds had its renewals wait behind that work;
- a close was dropped ten leases after it failed. If its usage cost more than its hold, the sweeper's
  charge did not cover it and the rest was never booked (M-03);
- a failed hold was given back inside the caller's own task, so a client that left meanwhile took
  the give-back with it: its concurrency slot stayed counted until a restart, and a hold whose
  COMMIT reply was lost was charged in full for a call that was never sent (NF-03);
- the reads behind the budget headers had no deadline: a ledger that stopped answering hung a call
  whose money was already settled;
- every pass of the sweep locked, in one transaction, every budget that ever had an expired grant.

Two more did not need an outage. Holds sort budget ids in the application and the other transitions
left the order to the database, which disagrees under a linguistic collation and deadlocks. And the
count that replaces a call's `tpm` estimate once it is answered had only the text tokens in it.

## Decision

1. **The renewal goes first (M-36).** Retries follow it in the same heartbeat step, also when the
   ledger refused it; only if stopping a stream raises does the step end there, logged, until the
   next beat. A round starts no try once it has taken a quarter of what the lease leaves beside a
   heartbeat (10 s by default), so it delays the next renewal by that and one try at most; a try is
   not cut off. The kinds of close take turns, three settles, one release of a call that was answered,
   one refused call, and the next round goes on where the last one stopped, so closes of one kind that
   are stuck (a locked budget row, 2 s a try) never keep the others from being tried. Refused calls
   get one turn in five: their hold most often never committed and an outage leaves many, while a real
   close that waits too long is swept in full. When the ledger says that there is no such hold, the
   close is retried for one lease (its COMMIT may still be running), then dropped.
2. **A charge above its hold is kept until it is booked (M-03)**, or until the process stops. Any
   other close is dropped after ten leases as before: the sweeper's charge covers it. If retention
   or a restored backup took the hold, or the swept call's row, nothing can be booked: the close is
   dropped with an error line that names the request. The line is judged by the charge the ledger
   reports it kept (ADR-0037): a retry whose earlier try was booked but lost its reply finds the
   charge booked and writes none. A pipeline that closes tries what is left once
   more, after its drain, and gives that up after the hold's deadline. The drain (closing the open
   streams, waiting for the closes and give-backs still running) has the same deadline (#169): a
   close still running then is cancelled and kept with the others, so that round tries it. Every
   close is state-guarded: a cut try that did reach the ledger makes the next one a no-op, and a
   hold that no try reaches is swept after its lease, as after a kill.
3. **A give-back has its own task (M-35)**, and frees the call's limits itself. A hold that did
   commit is released at 0 if the ledger takes that before the lease ends; later it is swept.
4. **The reads behind a budget header are given up on after the hold's deadline**; then there is no
   header. On Postgres, cancelling the read can take up to about 10 s more (psycopg waits that long
   for the server to confirm it). A stream takes the scope chain its watch has read within that
   deadline.
5. **The pass over expired grants compares without a lock (M-37)** and then normalises each budget
   whose excess is not recorded in its own transaction. Admission normalises first in any case, so
   what the pass has not reached yet admits nothing it should not.
6. **Every transition locks budgets in code point order (M-38)**, which is how the application sorts
   ids: `COLLATE "C"` on Postgres, the default on SQLite. No migration.
7. **`tpm` counts every token of an answer (M-34)**: text and audio, input and output. An answer that
   counts no tokens (speech billed by characters, audio billed by the minute) keeps its estimate,
   as an answer without usage does.

## Consequences

- A key with a `tpm` limit and audio traffic is limited by what it uses. It may see `rate_limited`
  where it did not: the limit then was not the one configured. For speech billed by tokens, whose
  answer reports none, a key's calls a minute fall to about `tpm` divided by the output ceiling: 1
  with a `tpm` of 600 and a ceiling of 500, where 4 and more passed. A call billed by other units
  alone, whose estimate is no tokens, counts one token for its minute.
- `spendgate_unsettled_closes` can stay above 0 after an outage longer than ten leases, until the
  charge is booked.
- Each call refused while the ledger fails keeps an entry of about 330 bytes until its close is
  tried. It is dropped only by a try: during an outage they add up, and after it they take one turn
  in five while others wait.
- A shutdown that still has such closes takes up to the hold's deadline (10 s) longer when the ledger
  is away or silent; on Postgres up to about 10 s more to cancel the try. On SQLite a try cannot be
  cancelled: after the round, closing the ledger waits for the try, up to its busy timeout (30 s),
  after a `SIGTERM` as after a `SIGINT` (`serve` closes the ledger after both, ADR-0046). The drain
  before it is bounded the same way (#169), so a pipeline's close (`aclose`, library mode's
  `close`) ends within twice the hold's deadline, on Postgres about 10 s more for each, whatever the
  ledger does: `serve` stops within `server.graceful_shutdown_seconds` plus 60 s
  ([operations](../operations.md#draining-on-restart)). A settle the drain cuts that the last round
  cannot make either is charged the full hold by the sweeper, where the ledger would have booked its
  usage: only when the ledger stays silent for the whole stop. Usage above the hold is then not
  booked; the stop logs `a charge above its hold was not booked, the pipeline stopped before the ledger took it`, with the request id and the amount. Closing a SQLite ledger waits
  for the one try that holds its connection; the tries queued behind it give up without starting.
- Until every instance runs this release, a mixed fleet on a linguistic collation can still deadlock:
  the older ones lock in the other order. The transaction is retried, as before.
- No schema, endpoint, config or error-code change, and no new dependency. One more error line on
  `spendgate.pipeline`. A hold and a settlement cost the same statements and round trips.
