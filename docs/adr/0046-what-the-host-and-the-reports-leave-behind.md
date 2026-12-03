# ADR-0046: Reports leave the calls their connection, and a command says what it has left

**Status:** Accepted (amends [ADR-0032](0032-bootstrap-secrets-file.md), [ADR-0040](0040-admin-key-lifecycle.md) and [ADR-0015](0015-readiness-and-shutdown.md))
**Date:** 2026-12-01

## Context

A review of the admin API, the CLI and the retention job found places where a small authority or an
ordinary failure reached further than the documents say:

- a budget report locked every budget it listed, one after the other, until it had read them all, and
  any report had a connection the calls wait for: on SQLite the only one;
- `/status` read every budget there is, and callers make budgets: one for each session they open;
- a key write took a lock that shut out the calls of that key, and could deadlock with them;
- `migrate --bootstrap` met some configuration errors, and any interruption, after it had created
  keys whose secrets it had not yet handed over, and bootstrap never creates a key again; a lost answer
  to a COMMIT left such a key without a word;
- gateways that ran retention at the same moment failed each other's batches on Postgres;
- a session that no call closed was kept for ever, with the id its caller chose;
- several answers and records did not match what had happened, or what the documents promise.

## Decision

**Reports** take no row lock, and what they read from the ledger does not grow with the number of
sessions. Their statements may see a call that settles in between; a report is not a money decision.

- *Alerts.* `/status` finds the budgets that may be due an alert in SQL, reads at most 500 of them (those
  awaiting review first) and says when there were more (`budget_alerts_truncated`). Sessions' own budgets
  are no longer among them: a caller makes as many as it likes, and a full one only ends its session.
- *Lists.* Keys are read a page at a time; scopes, calls, audit and usage already were.
- *Their own way to the ledger.* Usage, calls, audit, scopes, keys and status may take as long as there
  are rows to look at (usage adds up every call of the window), so they do not stand in the calls' way.
  On SQLite they have a second, read-only connection with one thread, opened by the first of them, and
  run one at a time; each waits for its turn as long as for a connection (`pool_timeout_seconds`, then
  503). They checkpoint nothing: the calls' connection does, as before, and now cuts the log back to
  64 MiB when it starts it over (`journal_size_limit`); with reports that never pause it stays near
  that size. On Postgres they have at most half of the pool's
  connections (at least one) and wait for a place as long as for a connection.

So a report holds up no call of its gateway, on SQLite and on a Postgres pool of two connections or more.
That is all this claims: on a Postgres pool of one a report still holds up the calls (below), and on
SQLite every write still takes the file's write lock in turn with the writes of other processes.

What of this is **public behaviour**, and so kept: `/status` (and `spendgate status`) lists at most 500
budgets that may be due an alert, sets `budget_alerts_truncated` when there were more, and never lists a
session's own budget; `/keys` is read a page at a time. A report that cannot reach the ledger is answered
like any request the ledger cannot serve: 503 `ledger_unavailable` with `Retry-After`, exit 5 in the CLI.
How many connections reports have, and which, is not public: it may change.

What an operator sees:

- *A small Postgres pool.* Reports have `pool_max // 2` connections, at least one. With `pool_max: 2` or
  `3` one report runs at a time and the calls have the rest. With `pool_max: 1` the one connection is the
  reports' too: while a report runs, a call waits for it, and after `pool_timeout_seconds` it is refused
  as when the ledger is away (503, no provider is called). That is how every report behaved before, on
  any pool. By default a report's statements may run for 60 s and a call waits 10 s: a gateway whose admin
  API is used needs `pool_max: 2` or more for reports to hold up no call.
- *The reports' way is taken.* On Postgres a report waits for a place as long as for a connection, then
  gets 503 (the log says "too many reports are running"); with a place it may wait for a connection as
  long again. On SQLite one report runs at a time and the next waits for its turn as long, then gets 503;
  one that has begun is never given up. Calls do not wait for them.
- *Readers elsewhere.* A connection of another process that keeps a snapshot (a `--local` report, a
  backup, `sqlite3` at a prompt) keeps the log from starting over until it ends, so the log grows
  meanwhile; it holds up no call and no report.
- *The reports' way breaks.* On Postgres a report whose statement fails gets 503 and its place is free at
  once; one whose connection the server ends is run again on another connection, like any transaction
  (up to three times more, then 503). On SQLite a report whose connection cannot be opened gets 503, and the next
  report tries to open it again; one that fails on it gets 503 and the connection is kept. The calls'
  connection is not touched either way.

**Key writes** lock the key's row `FOR NO KEY UPDATE`, the lock their `UPDATE` takes anyway. It still
keeps out every other write of the key, the check of an acting admin key and the count of new sessions
(M-20). It lets through the foreign-key check of a hold. Nothing needs the stronger lock: admission does
not read the key's row, a key's id never changes and no key is ever deleted.

**Bootstrap.**

- What the configuration alone decides is checked before any row is written, by the same types that
  make the rows: scope paths, budgets and (for `migrate`) keys. `check-config` runs the same check. A
  section that cannot be applied exits 3 and names each entry. `serve` checks the scopes and budgets
  it applies, not the keys, so a key it would never create does not stop a running deployment.
- A key is created by name at most once: the lookup and the insert are one transaction under the lock
  of its scope's row, so two runs at once do not both create it. A scope or a budget another run has just
  made is used. Any other conflict is one line and exit 1.
- A secret leaves, to the terminal or the file, before the next key is made. If that fails the error
  names the key and the command that gets a usable one (exit 1).
- When the ledger goes away while a key is being made, the key is looked up as soon as the ledger
  answers (five times, a second apart). If it is there, the error names it and the same command (exit 1);
  if not, it says so; if the ledger stays away, it says that it does not know (exit 5 both). The same for
  `admin-keys rotate`.
- Every run names the live keys of the section that it did not make, with the command that gets a usable
  secret: after a run that was lost, "no key to create" alone would read like success.
- SIGINT and SIGTERM are handled from the first step of `migrate`. Until keys are made they end it. From
  then on they do not interrupt a key: the one being made is finished and handed over and no other is
  started. Either way the command exits 5: no signal looks like success.
- The secrets file is removed only when nothing is in it. Its directory is synced too.

**Retention.** A session that no call closed is deleted when, at the retention boundary, its own limits
had ended it (`idle_seconds`, `max_seconds` or `max_steps`) and no call had used it since: the next call
could only have restarted or refused it. Any other open session is kept: deleting it would give its
budget and steps out again.

**What that gives out.** A deleted session's id is new to the ledger, so a call that names it is admitted
to a fresh session, with a fresh budget, steps and time, also when the old one had been refused for good.
This was so for closed sessions and is now for these. It is chosen: the refusal lasts for the retention
window, not for ever; the id buys nothing that any other new id would not, within
`max_new_sessions_per_hour` and the shared budgets, which keep everything that was spent. A session limit
that must hold for longer than `ledger.retention_days` needs a longer window, or a budget on a scope.

Every gateway runs retention. A batch is chosen once and locked, and rows another process has locked are
passed by, so gateways that run it at once share the work.

**Records and answers.** An audit row carries the request id of the change (the column and the API
field existed) and a budget's row its `model_filter`. A key changed through a process is never put back
in its cache by a lookup that had read the row before. SIGHUP re-reads the budget webhook's signing
secret. `serve` closes the ledger after a SIGTERM also when it is not PID 1, and exits 0. No path is
redirected; `/livez/`, `/readyz/` and `/metrics/` answer as without the slash. What the ledger cannot
store is `invalid_request`.

### Alternatives rejected

- **Page `/status`.** Its readers want to know whether something is wrong, not a list; and a page of
  sessions' budgets would hide the shared ones behind them.
- **Cache the alerts for some seconds.** Cheaper still, but `/status` is what an operator polls in an
  incident, and it bounds one report of six.
- **An index of the scopes that are no sessions.** A migration, to save what is a scan inside the
  database, on a connection of its own.
- **Check the bootstrap keys when the configuration loads.** Simpler, but `serve` and every `--local`
  command would refuse a configuration that runs today, over a key they do not create.
- **Checkpoint the log from the reports' thread between two reports.** With `TRUNCATE` it took the
  writer's lock and then waited for every reader, in any process: each hold stopped behind a backup or a
  `--local` report, for up to 30 s. `PASSIVE` waits for nobody, but it took the calls' own checkpoints'
  turn, and the log grew more than with none (4.7 MB against 0.2 MB, after every report, in one run).
- **All bootstrap keys in one transaction.** Then a failure creates none, but a commit whose secrets
  cannot be handed over loses all of them instead of one.
- **A unique constraint on a key's name.** A rotation keeps the name, so it is not unique.
- **Delete every session idle for the retention window.** With a short window that would reset a
  session budget meant to last.

## Consequences

- A configuration that `check-config` accepted and bootstrap could not apply now fails the check. One
  case is a configuration that exists and works: a `bootstrap.budgets` cap over 2^63 - 1 nano-units
  (9,223,372,036.854775807) that is in the file beside rows made from an earlier, smaller value. `check-config`,
  `migrate --bootstrap` and `serve` refuse it: lower the cap.
- `migrate`, with or without `--bootstrap`, interrupted with Ctrl-C or SIGTERM exits 5, not 0 or by the
  signal.
- `spendgate status` and `/status` no longer show the budgets of sessions.
- A SQLite ledger has two connections open once a report has run. A report waits for the one before it
  at most `ledger.pool_timeout_seconds`, which SQLite now reads too, then gets 503.
- On Postgres with `pool_max: 1` a report still holds up the calls, as before.
- `serve` stopped by SIGTERM outside a container exits 0, where it died of the signal.
- `spendgate admin-keys revoke` and `expire` exit 0 when the change was made and only the look
  afterwards failed; it says so.
- Admin requests with a NUL character or a number over 64 bits get 400.
- Sessions without `idle_seconds` and `max_seconds` still stay until a call closes them.
- No migration, configuration, endpoint or dependency change. Test ids T-ADM-18 to T-ADM-28.
