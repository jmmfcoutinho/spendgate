-- compatible_with_previous: true
-- ADR-0063: what an `upstream: litellm` deployment's headers said about each attempt. Nullable, no
-- backfill: rows written before this step, and by the previous release, keep NULL ("not recorded").
ALTER TABLE calls ADD COLUMN cache_hit INTEGER;            -- 1: a LiteLLM response-cache hit, charged 0 (M-52)
ALTER TABLE calls ADD COLUMN upstream_model_id TEXT;       -- x-litellm-model-id, printable ASCII, at most 200
ALTER TABLE calls ADD COLUMN upstream_cost_nano BIGINT;    -- x-litellm-response-cost as USD nano, rounded up; recorded, never charged
