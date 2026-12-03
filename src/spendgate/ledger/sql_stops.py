"""SQL of what stops calls whatever their budgets (`ledger.stops`, ADR-0045), for both backends.

The same rules as in `sql`: `:name` parameters, values never formatted into statement text.
"""

SCOPE_STOP_LOCK = "SELECT kind, name FROM scopes WHERE id = :id $NO_KEY_LOCK"
# The fence between holds and the writes that stop calls (ADR-0045). Holds share it; a write that
# stops something conflicts with all of them and waits for their COMMIT. ROW EXCLUSIVE is what the
# INSERT of a switch takes anyway, so one made by an older version, or by hand, is fenced too. Last
# in the lock order on both sides. Nothing on SQLite, which has one writer.
STOP_FENCE_HOLD = "$STOP_FENCE_HOLD"
STOP_FENCE_WRITE = "$STOP_FENCE_WRITE"
# What the watch of the calls in flight reads for the scopes in `:ids`, as switches on them: the
# disabled ones, and the sessions from before an idle restart whose successor (the row that has
# their old path now; `SESSION_RENAME` added `#started_at`) is disabled or killed.
SCOPES_DISABLED = """SELECT 'scope' AS target_kind, id AS target_ref FROM scopes
  WHERE id IN ($JSON_IDS) AND disabled_at IS NOT NULL ORDER BY id"""
SESSIONS_STOPPED_BY_NAME = """SELECT 'scope' AS target_kind, o.id AS target_ref FROM scopes o
  JOIN scopes c ON c.kind = 'session'
    AND c.path = substr(o.path, 1, length(o.path) - length(CAST(o.started_at AS TEXT)) - 1)
  WHERE o.id IN ($JSON_IDS) AND o.kind = 'session'
    AND substr(o.name, length(o.name) - length(CAST(o.started_at AS TEXT)), 1) = '#'
    AND (c.disabled_at IS NOT NULL OR EXISTS (SELECT 1 FROM kill_switches k
      WHERE k.target_kind = 'scope' AND k.target_ref = c.id AND k.cleared_at IS NULL))
  ORDER BY o.id"""

# --- kill switches --------------------------------------------------------------------------------

KILL_ACTIVE = (
    "SELECT id, target_kind, target_ref FROM kill_switches WHERE cleared_at IS NULL ORDER BY id"
)
KILL_INSERT = """INSERT INTO kill_switches
  (id, target_kind, target_ref, reason, created_by, created_at)
  VALUES (:id, :kind, :ref, :reason, :actor, :now)"""
KILL_GET = "SELECT id FROM kill_switches WHERE id = :id"
KILL_LIFT = "UPDATE kill_switches SET cleared_at = :now WHERE id = :id AND cleared_at IS NULL"
KILL_LIST = """SELECT id, target_kind, target_ref, reason, created_by, created_at, cleared_at
  FROM kill_switches WHERE cleared_at IS NULL ORDER BY created_at, id"""
KILL_GLOBAL = """SELECT 1 AS x FROM kill_switches
  WHERE target_kind = 'global' AND cleared_at IS NULL LIMIT 1"""
