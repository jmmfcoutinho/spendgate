-- compatible_with_previous: true
-- ADR-0056: a virtual key rotates in place. The secret a rotation replaces keeps working until
-- `retire_at` (the grace the rotation gave), then never again. Only the hash is kept, as in `keys`.
CREATE TABLE key_retired_secrets (
  key_id       TEXT    NOT NULL,                   -- keys.id (no foreign key: an expand step adds none)
  secret_hash  TEXT    NOT NULL,                   -- hex HMAC-SHA256(pepper, secret); never the secret
  retire_at    BIGINT  NOT NULL                    -- valid while now < retire_at
);
CREATE INDEX key_retired_secrets_key ON key_retired_secrets (key_id);
