# ruff: noqa: S608  (statements splice module-level constants only, never input)
"""SQL for usage scope lookups and retention purges, shared by both backends (see `sql`).

Kept apart from `sql` so each module stays readable; the same rules apply: `:name` parameters,
values never formatted into statement text, f-strings splice module-level constants only.
"""

SCOPE_REF = "SELECT path FROM scopes WHERE id = :ref OR path = :ref"
RETENTION_GET = "SELECT value FROM ledger_meta WHERE key = 'retention_boundary'"
# Monotonic: a shorter retention later cannot move the boundary back over deleted days.
RETENTION_SET = """INSERT INTO ledger_meta (key, value) VALUES ('retention_boundary', :boundary)
  ON CONFLICT (key) DO UPDATE SET value = CASE
    WHEN CAST(excluded.value AS BIGINT) > CAST(ledger_meta.value AS BIGINT) THEN excluded.value
    ELSE ledger_meta.value END"""
# Row-value IN keeps each batch bounded without a driver-specific DELETE ... LIMIT.
CALLS_PURGE = """DELETE FROM calls WHERE (request_id, attempt) IN (
  SELECT request_id, attempt FROM calls WHERE finished_at < :boundary
  ORDER BY finished_at, request_id, attempt LIMIT :n) RETURNING 1 AS n"""
# Chosen once and locked: every gateway runs retention, and what another one, or a call, does
# between two statements must not change which rows they are about. A row someone else has locked
# is passed by.
RES_OLD = """SELECT id FROM reservations WHERE state <> 'pending'
  AND finished_at < :boundary ORDER BY finished_at, id LIMIT :n $SKIP_LOCKED"""
RES_ITEMS_PURGE = "DELETE FROM reservation_items WHERE reservation_id IN ($JSON_IDS)"
RES_PURGE = "DELETE FROM reservations WHERE id IN ($JSON_IDS)"
# Never a session with a pending hold, nor one that something else still refers to (a key or a
# scope placed on it, ADR-0041): its DELETE would fail and take the whole batch, every batch, with
# it. Nor one that a switch or a disable stops: its name would be free for a new session that
# nothing stops (ADR-0045). A session's budgets and reservations go with it.
_UNUSED = """NOT EXISTS (SELECT 1 FROM reservations r WHERE r.session_id = scopes.id
                  AND r.state = 'pending')
  AND NOT EXISTS (SELECT 1 FROM keys k WHERE k.scope_id = scopes.id)
  AND NOT EXISTS (SELECT 1 FROM scopes c WHERE c.parent_id = scopes.id)
  AND scopes.disabled_at IS NULL
  AND NOT EXISTS (SELECT 1 FROM kill_switches s WHERE s.target_kind = 'scope'
                  AND s.target_ref = scopes.id AND s.cleared_at IS NULL)"""
_OLD_SESSION = f"kind = 'session' AND closed_at < :boundary AND {_UNUSED}"
SESSIONS_OLD = f"SELECT id FROM scopes WHERE {_OLD_SESSION} ORDER BY closed_at, id LIMIT :n"
# A session is closed by the next call that names it, so one that was left never is. These were
# over at the boundary by their own limits (`core.sessions.gate_session`): that call could only
# restart or refuse it. One that a call could continue is never deleted, or its limits would be
# given out again. Divided, not multiplied: a stored limit may be any 64-bit number. No index: read
# in id order, each page from where the last one ended.
_OVER_SESSION = f"""kind = 'session' AND closed_at IS NULL AND last_activity_at < :boundary
  AND (step_count >= max_steps OR (:boundary - last_activity_at) / 1000 > idle_seconds
       OR (:boundary - started_at) / 1000 > max_seconds)
  AND {_UNUSED}"""
SESSIONS_OVER = f"SELECT id FROM scopes WHERE id > :after AND {_OVER_SESSION} ORDER BY id LIMIT :n"
# Each is asked again under its row's lock, which engaging a switch or disabling it takes first, and
# a call on the session too: a stop or a call that came in since the list was read keeps it. Two
# statements: the second one's snapshot is younger than the lock. One that is locked now (by another
# gateway's retention, say) is left for the next run.
SESSION_PURGE_LOCK = "SELECT id FROM scopes WHERE id = :id $SKIP_LOCKED"
SESSION_STILL_OLD = f"SELECT id FROM scopes WHERE id = :id AND {_OLD_SESSION}"
SESSION_STILL_OVER = f"SELECT id FROM scopes WHERE id = :id AND {_OVER_SESSION}"
_SESSION_BUDGETS = "SELECT id FROM budgets WHERE scope_id = :id"
SESSION_PURGE = (
    "DELETE FROM reservation_items WHERE reservation_id IN "
    "(SELECT id FROM reservations WHERE session_id = :id)",
    "DELETE FROM reservations WHERE session_id = :id",
    f"DELETE FROM reservation_items WHERE budget_id IN ({_SESSION_BUDGETS})",
    f"DELETE FROM budget_periods WHERE budget_id IN ({_SESSION_BUDGETS})",
    f"DELETE FROM budget_grants WHERE budget_id IN ({_SESSION_BUDGETS})",
    "DELETE FROM budgets WHERE scope_id = :id",
    "DELETE FROM scopes WHERE id = :id",
)
