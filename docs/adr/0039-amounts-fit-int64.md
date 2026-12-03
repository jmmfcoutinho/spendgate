# ADR-0039: Every stored amount and every stored sum fits int64

**Status:** Accepted (amends [ADR-0004](0004-integer-money.md), integer money)
**Date:** 2026-11-30

## Context

Money is integer nano-units in `BIGINT` columns, so an amount is at most 2^63 - 1 nano, about 9.22
billion units of the ledger currency. One call's cost was checked against that. The sums were not:
`spent`, `held` and `overrun` of a period were added to in SQL, with nothing to say what happens
when the result does not fit. The two backends answered differently, both badly:

- SQLite turns the column into a float. The row then reads as an error: every later call on that
  budget is refused `ledger_unavailable`, every list of budgets fails, and a `held` that comes back
  under 2^63 is off by about a thousand nano, so the last hold fails on the column's CHECK.
- Postgres refuses the statement. The settlement fails after the provider was contacted, the hold
  stays pending until the sweeper charges it, the reported usage is neither booked nor flagged
  (M-03, C-22), and the next call is admitted.

One answer with an absurd usage figure on a budget that has already spent something is enough; so
is an exchange rate too large for its column, and grants that add up to more than a column holds.
The sweeper ran its rows in one loop, so one row that fails ended the pass for all of them.

## Decision

**1. What is configured must fit, or is refused where it is entered (M-21).** The largest amount is
9223372036.854775807. A cap, a grant, a session budget, a key limit, a session limit, an exchange
rate and a catalog price (after its multipliers, in its own currency and in the ledger's) above it
are refused with the error each entry point already has: `invalid_request` from the admin API, a
config error at load, `CatalogError`, `MoneyError`/`ValueError`/`GuardError` in library mode, exit 1
from the CLI. So is a cap or a grant that would take the *effective* cap above it, now or at any
later instant at which grants overlap. No new error code. What is stored already stays readable,
listable, patchable (a limit may stay as it is, never become another one that does not fit; a cap
may be lowered), rotatable and revocable. An effective cap stored above the limit counts as the
limit, and a key whose stored session limit could not be enforced starts no new session.

**2. A sum stops at int64, and stopping there means full (M-22).** A hold is admitted only if
`spent + held + worst` is within the effective cap, which is at most int64, so `held` is always
exact and never capped. `spent`, `overrun`, the overrun of a reservation and the counters are capped
in SQL: `min(sum, 2^63 - 1)`. Excess is computed in Python and capped the same way.

When a charge does not fit on top of what the period has spent:

- the hold leaves `held`, and `spent` becomes 2^63 - 1: everything the column can say;
- the `calls` row and the reservation keep the exact charge and usage, and the call is flagged for
  review (C-22: `review_required_at`, the event, the metric and a warning in the log). Where no
  request is there to report it, a hold that the sweeper expires or a settlement that the ledger
  takes only on a later retry, there is the flag and the warning, but no event and no metric;
- the cap breach is judged by the exact sum, not by the capped column, which could never be above a
  cap of 2^63 - 1: a strict budget is blocked (`overrun_review`) until `ack-overrun`, across
  periods, as after any overrun that breaches the cap. That includes a charge inside its own hold,
  when the overrun of another call took the room;
- a period whose `spent + held` is 2^63 - 1 admits nothing, not even a hold of 0, whatever the cap,
  the acknowledgements and the `strict_overrun` setting. `spent` never goes down, so this is final
  for the period. A lifetime budget that gets there is replaced by a new one.

*Why this is the fail-closed direction.* The alternatives were to refuse the settlement (the hold
stays, the usage is lost), to book the hold alone (the bug) or to book the part that fits, and leave
the period like any other. The last one is not enough: with the cap near the top, a later settle
below its hold brings `spent + held` back under the cap, and the next call is admitted although the
true sum is above it. Letting `spent` alone reach the top, whatever is still held, makes the top
absorbing: for every later call the barrier is the one an unbounded counter would give, or a higher
one. It can be higher than exact only for a hold of 0 on a budget whose cap is 2^63 - 1.

A single call whose own figures do not fit int64 is unchanged, and is not booked as reported. What
happens depends on which figure it is:

- the counters fit and their price does not: unreadable usage (CR-04), charged the full hold and
  flagged for review;
- a counter is one the adapter cannot keep (above int64, or more audio than its own bound): it reads
  the usage as absent, so the call is charged the full hold and is NOT flagged: nothing tells it from
  an answer without usage. A counter the adapter keeps and the ledger cannot store (audio whose
  milliseconds do not fit) is the first case.

In both the budget is not blocked and the next call is admitted if the cap allows it. Whether an
adapter should tell a counter it cannot store from one that is absent is left to its own decision.

**3. The sweeper passes over what it cannot process (M-23).** Each hold is its own transaction, as
before; one that fails is named in the result, stays held (so it keeps counting against the cap) and
is tried again by the next pass. Pages are by key, so a batch full of such holds does not hide the
ones behind it. A ledger that does not answer still ends the pass with its error. `serve` logs
`sweep_failed` and counts `spendgate_ledger_errors_total{op="sweep"}`; library mode logs an error.
Both name the first ten rows with the exception's class, never its message. A budget that the
sweeper blocks, when a hold it charges fills a period, is reported as any other (`blocked`), also
when the pass ends early: the error then carries what the pass had committed (`SweepStopped`), as
such a row is never due again and a block is reported once. Lost is only the report of a pass that is
cancelled (a shutdown) or whose process dies, and of a commit whose answer never arrived; the block
and the flag on the call are in the ledger.

**4. Rows that earlier releases damaged are recoverable without a migration.** A float in
`spent` or `overrun` passed int64, so it reads as 2^63 - 1, which is what this release would have
stored. `held` is by definition the sum of the pending holds: a `held` that is a float, or too small
for a hold that leaves it, is added up again from them, exactly and under the budget's lock, at the
next settle (a late one too, when it books an overrun), release or sweep of that budget. A `PATCH`
of the budget (`budgets set`) does it at once, for every period, also for a `held` that is wrong but
looks healthy, and writes a `budget.repair` audit row with the numbers before and after, if any
changed; a grant or `ack-overrun` does not. The repair writes the whole row, so where it reads is
load-bearing for `spent` as much as for `held`: read before the budget lock, the row it writes back
would undo the charge of a settlement that committed while it waited. The same holds for the reads
of a settle, a release and a sweep, which repair too. Until the repair a period whose `held` is a
float refuses holds; one whose `held` is a wrong integer admits what that number leaves room for. A
migration was the other way: it would have made every Postgres operator run a step for rows only
SQLite can have, and a CHECK could not keep the next overflow out (ADR-0018).

**5. Usage reports stay exact.** A report whose sum does not fit is run again as the sums of the high
and the low 32 bits. Figures in a report can be above int64.

## Consequences

- Configurations that set a value above the limit no longer load: such a value never worked, or
  worked until the first call that met it. Integer settings above 2^63 - 1 are refused likewise.
- A hostile or broken provider that reports usage worth billions can fill a budget and stop it.
  That was so before this change (M-03 books what is reported); now it is the same on both backends,
  stops only that budget and is one refusal away from being visible.
- New fields on ledger results (`Settlement.full`; `failed`, `alerts` and `full` on `SweepResult`),
  one log event (`sweep_row_failed`) and one audit action (`budget.repair`). No
  schema, endpoint or error-code change, and no new dependency. A rollback to 0.6.1 needs nothing,
  but 0.6.1 damages a full period again as soon as it books on it.
- A hold and a settlement cost the same statements and round trips as before. Expiring a hold costs
  one more statement per budget; a late settle costs fewer.
