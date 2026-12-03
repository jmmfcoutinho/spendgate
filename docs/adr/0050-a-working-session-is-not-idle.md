# ADR-0050: A session is idle only when none of its calls ran lately

**Status:** Accepted (changes the idle rule of [protocol.md](../protocol.md) and
[ledger-state-machine.md](../ledger-state-machine.md))
**Date:** 2026-12-02

## Context

A key's `session_defaults.idle_seconds` ends a session that has been idle that long: the next call
with the same session id closes the old session row and starts a fresh one, with a fresh session
budget, step counter and time limit. The shared budgets above still apply, and every new or
restarted session counts towards `max_new_sessions_per_hour`.

Idle was measured from the session's last hold: `now - last_activity_at > idle_seconds`, where
`last_activity_at` is set only when a hold is admitted. A session that is still working could
therefore count as idle and restart with a new session budget:

- a session whose last call was still in flight, held, when the next call came;
- a session whose calls each ran longer than `idle_seconds`, one after the other.

The session budget then bounded each restart rather than the session, on both ledgers; only the
shared budgets and `max_new_sessions_per_hour` still bounded what the session spent.

## Decision

- **A session is idle only when none of its calls started, ran or ended within `idle_seconds`
  (M-44).** When a restart is due by the last hold, the hold that would restart it first reads
  whether the session has a reservation still pending or one that finished (settled, released or
  expired) at or after `now - idle_seconds`. If it has, the session continues: its budget, steps and
  time limit go on applying, and no new-session slot is used. If not, it restarts as before.
- **The read runs only on the restart path.** It runs under the key row lock every session call
  already takes first, and the session's row lock taken right after it, before the switches are read
  (a stop on the session waits for that lock, ADR-0045). It takes no new lock and stops at the first
  matching row. When the session
  really is idle there is no match, so the read goes through all it may have to: on Postgres, which
  chose a sequential scan, about 97 ms on a table of 1.2 million reservations (200,000 of them in
  that session), held under the key lock. The cost grows with the table, not with the session, and
  it is paid on every hold that finds a restart due: once per real restart, and again on each hold
  while `max_new_sessions_per_hour` refuses the restart. A settle racing it leaves its call either
  pending or just finished, and both count, as long as the clocks agree: a settler whose clock lags
  behind the gateway's records an earlier finish, and shrinks the idle window by that lag. The
  decision stays in `core` (`gate_session(..., active=...)` and `restart_cutoff`), so both backends
  run the same flow.
- **Limits come first, as before.** A session that hit its budget, step or time limit stays closed
  whether or not a call of it is active.

We considered tracking the last finish on the session row (a write on every settle, and a lock
order to keep on the settle path), and refusing the restart while a call is in flight only (it does
not cover calls that follow each other with no pause). Counting the session's own reservations
covers both cases with one read and no write.

## Consequences

- A session keeps its budget, steps and time limit for as long as it works, however long each call
  takes. An agent whose calls run longer than `idle_seconds` no longer gets a fresh session when
  the next call comes; a session that reaches its own budget is refused (`session_limit_reached`)
  where it used to restart. Set `idle_seconds` to the pause after which work counts as a new
  session, not to the length of a call.
- A hold left pending by a gateway that stopped keeps its session from going idle until the sweeper
  expires it, and for `idle_seconds` after that.
- One extra read on the restart path only, which can take as long as a scan of the reservations
  table (above). No schema change and no migration; config, endpoints and error codes are unchanged.
- Tests: T-SESS-11 in `tests/contract/test_ledger_session_idle.py` (SQLite and Postgres) and the
  `test_m44_*` cases in `tests/unit/test_sessions.py`.
