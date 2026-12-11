-- compatible_with_previous: true
-- ADR-0064 (M-54): the cache writes an answer reported as 5-minute and as 1-hour writes, both part of
-- `tokens_cache_write`. NULL on calls recorded before this migration, or by the previous release
-- running on this schema; the code writes 0 when the answer gives no split. No CHECK: an added
-- constraint is a contract step (ADR-0018), and the values are counts the adapters have read.
ALTER TABLE calls ADD COLUMN tokens_cache_write_5m BIGINT;
ALTER TABLE calls ADD COLUMN tokens_cache_write_1h BIGINT;
