# ruff: noqa: S608  (statements splice module-level constants only, never input)
"""SQL of API keys (`ledger.key_flow`), for both backends.

The same rules as in `sql`: `:name` parameters, values never formatted into statement text.
"""

_KEY_COLS = """id, prefix, secret_hash, kind, scope_id, name, allowed_models, limits,
  session_defaults, admin_perms, created_at, expires_at, revoked_at, replaces_key_id"""
KEY_FULL_INSERT = """INSERT INTO keys (id, prefix, secret_hash, kind, scope_id, name,
  allowed_models, limits, session_defaults, admin_perms, created_at, expires_at, replaces_key_id)
  VALUES (:id, :prefix, :secret_hash, :kind, :scope_id, :name, :allowed_models, :limits,
  :session_defaults, :admin_perms, :now, :expires_at, :replaces_key_id)"""
KEY_BY_PREFIX = f"SELECT {_KEY_COLS} FROM keys WHERE prefix = :prefix"
KEY_GET = f"SELECT {_KEY_COLS} FROM keys WHERE id = :id"
# Every key write decides on this row. The lock its UPDATE takes, no more: it keeps every other
# write of the key out (and the new-session count). Not FOR UPDATE: plain holds have the row FOR
# KEY SHARE until they commit, so on a busy key that lock (a revoke's!) would never be granted; and
# no change of a key touches what foreign keys name.
KEY_LOCK = f"SELECT {_KEY_COLS} FROM keys WHERE id = :id $NO_KEY_LOCK"
# The actor of an admin write, locked for its transaction: a revoke comes before it or after it.
KEY_ACTOR_LOCK = "SELECT kind, revoked_at, expires_at FROM keys WHERE id = :id $NO_KEY_LOCK"
KEY_LIST = f"SELECT {_KEY_COLS} FROM keys WHERE kind = :kind ORDER BY created_at, id"
KEY_LIST_SCOPE = (
    f"SELECT {_KEY_COLS} FROM keys WHERE kind = :kind AND scope_id = :scope_id "
    "ORDER BY created_at, id"
)
# `on_session`: the keys placed on a session scope before that was refused (ADR-0041), which is how
# an operator finds them. Looked up per key: there may be very many more sessions than keys.
KEY_PAGE = f"""SELECT {_KEY_COLS} FROM keys WHERE kind = 'api'
  AND (CAST(:scope_id AS TEXT) IS NULL OR scope_id = CAST(:scope_id AS TEXT))
  AND (CAST(:revoked AS INTEGER) = 1 OR revoked_at IS NULL)
  AND (CAST(:on_session AS INTEGER) = 0 OR EXISTS
       (SELECT 1 FROM scopes s WHERE s.id = keys.scope_id AND s.kind = 'session'))
  ORDER BY created_at, id LIMIT :limit OFFSET :offset"""
# A named key is created once: its name is looked up while the scope's row is locked. A name is not
# unique (a rotation keeps it), so no constraint can do this.
KEYS_OF_SCOPE_LOCK = "SELECT id FROM scopes WHERE id = :id $NO_KEY_LOCK"
KEY_NAMED = "SELECT id FROM keys WHERE scope_id = :scope_id AND kind = :kind AND name = :name"
KEY_REVOKE = "UPDATE keys SET revoked_at = :now WHERE id = :id AND revoked_at IS NULL"
KEY_SET_EXPIRY = "UPDATE keys SET expires_at = :expires_at WHERE id = :id"
KEY_SUCCESSOR = "SELECT id FROM keys WHERE replaces_key_id = :id LIMIT 1"
KEY_SET_POLICY = """UPDATE keys SET name = :name, allowed_models = :allowed_models,
  limits = :limits, session_defaults = :session_defaults WHERE id = :id"""
# In-place rotation of a virtual key (ADR-0056): the key keeps its row and prefix, the secret it
# replaces is kept (hash only) until `retire_at`.
KEY_HASH = "SELECT secret_hash FROM keys WHERE id = :id"
KEY_SET_HASH = "UPDATE keys SET secret_hash = :secret_hash WHERE id = :id"
# The lookup of `KeyService`: the key, one row per retired secret (or one row with NULLs).
KEY_FIND = f"""SELECT {", ".join("k." + c.strip() for c in _KEY_COLS.split(","))},
  r.secret_hash AS retired_hash, r.retire_at FROM keys k
  LEFT JOIN key_retired_secrets r ON r.key_id = k.id WHERE k.prefix = :prefix"""
RETIRED_INSERT = """INSERT INTO key_retired_secrets (key_id, secret_hash, retire_at)
  VALUES (:key_id, :secret_hash, :retire_at)"""
RETIRED_DROP_ALL = "DELETE FROM key_retired_secrets WHERE key_id = :key_id"
RETIRED_DROP_ENDED = "DELETE FROM key_retired_secrets WHERE key_id = :key_id AND retire_at <= :now"
