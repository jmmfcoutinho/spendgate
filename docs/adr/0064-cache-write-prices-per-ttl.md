# ADR-0064: Cache writes are priced by their lifetime

**Status:** Proposed (amends [ADR-0060](0060-cache-writes-wherever-they-are-reported.md), decision 3,
and [ADR-0061](0061-message-history-and-prompt-caching-on-chat.md), decision 3)
**Date:** 2026-12-11

## Context

Anthropic bills a prompt-cache write by its lifetime: a 5-minute write (`cache_control:
{type: ephemeral}`, the default `ttl`) at 1.25 times the input price, a 1-hour write (`ttl: 1h`) at
twice it. Those are the prices the bundled entries' notes record from Anthropic's pricing page
(platform.claude.com/docs/en/about-claude/pricing, read 2026-11-13 and 2026-11-26); they were not
read again for this record.

The catalog had one write meter, `cache_write_per_mtok`. The bundled Anthropic entries store the
1-hour price there, so that 1-hour marks are served (M-51) and no write is booked below its bill
(ADR-0060, decision 3). A user reported the cost: every 5-minute write, the default, was booked 60%
above its bill (2 / 1.25).

Both answer shapes already say how many writes were of each lifetime:

- Anthropic: `usage.cache_creation: {ephemeral_5m_input_tokens, ephemeral_1h_input_tokens}` beside
  `cache_creation_input_tokens`, their sum; in a stream, in `message_start` (the recorded live
  answers in `tests/contract/providers/anthropic/fixtures/` carry it; the live stream's
  `message_delta` repeats the total, not the split).
- A LiteLLM proxy (OpenAI chat shape): `prompt_tokens_details.cache_creation_token_details` with the
  same two counts, and `ephemeral_30m_input_tokens` and `ephemeral_12h_input_tokens` beside them.
  Read in the 1.113.2 wheel's source, not run: the field is declared in `litellm/types/utils.py`
  (class `CacheCreationTokenDetails`, lines 1909-1913; on `PromptTokensDetailsWrapper` at line
  1972), filled from Anthropic's `cache_creation` in
  `litellm/llms/anthropic/chat/transformation.py` (lines 3319-3332 and 3403-3408), and kept for a
  stream's final usage in `litellm/litellm_core_utils/streaming_chunk_builder_utils.py` (lines
  1083-1092).

## Decision

1. **Two optional meters**, `cache_write_5m_per_mtok` and `cache_write_1h_per_mtok`, beside
   `cache_write_per_mtok`, which stays and is the price of writes an answer does not split. Each is
   a decimal like the others. An entry that sets one must also set `cache_write_per_mtok`, at least
   as high as each one it sets: it is charged whenever the answer does not say the lifetime, so it
   may never be below what the write could have cost. A catalog or override that breaks this does
   not load (`core.held_meters.write_fallback_problem`; `schema.json` checks the presence only).
2. **Each part at its own price.** `core.cost.Usage` gains `cache_write_5m_tokens` and
   `cache_write_1h_tokens`, both part of `cache_write_tokens` (together at most it; anything else is
   not a usage). A 5-minute part is priced at `cache_write_5m_per_mtok`, else at
   `cache_write_per_mtok`; a 1-hour part at `cache_write_1h_per_mtok`, else at
   `cache_write_per_mtok`; the rest of the writes at `cache_write_per_mtok`, each falling back to
   the input price as before (ADR-0042). Long-context multipliers and service tiers apply to the new
   meters as to `cache_write_per_mtok` (the `in` side). An entry without the new meters charges
   every write at `cache_write_per_mtok`, exactly as before.
3. **The adapters fill the split only when the answer gives it** (and not at all in the cases of
   decisions 8 and 9). Anthropic, plain and streamed:
   from `usage.cache_creation`; a stream keeps each count at the most it was, as its other counts.
   A split that is not an object, holds a count that is neither null nor a count, or counts more
   than the writes together is no split: every write is unsplit, priced at the fallback, and the
   rest of the usage is read as before. An absent or null count is 0, which leaves more unsplit.
   An Anthropic stream that moves writes from one lifetime to the other between its events then
   counts more than the writes, and reads as no split. The OpenAI shape, plain and streamed: from
   `cache_creation_token_details`; there a present count that is no count already made the usage
   unreadable (M-50), and still does. A stream whose final usages move writes between lifetimes is
   doubtful (M-39), and its usage takes each part, the writes of each lifetime included, at the
   most it was.
4. **A 1-hour mark** is accepted, on chat and on `/v1/messages`, when the entry has
   `cache_write_1h_per_mtok`, or, as before, a `cache_write_per_mtok` of at least twice the input
   price; otherwise it is refused before the hold, naming the mark (amends ADR-0061, decision 3).
5. **The hold is unchanged.** It prices the whole prompt at the dearest input meter. The new meters
   are input meters, and the fallback is at least each of them, so the dearest is still
   `cache_write_per_mtok`: the dearest price the settle could apply, since an answer that does not
   split is charged at it. Holds do not shrink; only the charge becomes exact, and the settle gives
   back the difference.
6. **The ledger records the split per call**: `calls.tokens_cache_write_5m` and
   `tokens_cache_write_1h`, nullable (migration 0007, an expand step: NULL on calls recorded before
   it or by the previous release on the new schema). GET /usage rows and the calls list show them
   beside `tokens_cache_write`.
7. **The bundled Anthropic entries** (`anthropic/claude-*`) set `cache_write_5m_per_mtok` (1.25
   times input) and `cache_write_1h_per_mtok` (twice input) as their notes state, and keep the
   1-hour price in `cache_write_per_mtok`. The Bedrock entries are generated from AWS's price list,
   which this change did not read for the two prices, and the Converse adapter reads no split; they
   keep one price.
8. **No split where the answer reports iterations.** An answer, either shape, plain or streamed,
   whose usage holds a non-empty `iterations` field anywhere in it (server-side compaction and
   other features that run several model calls) is charged every write at `cache_write_per_mtok`;
   a value that is not a list counts too. LiteLLM 1.113.2 sums the writes of the iterations and
   counts those of an iteration without a `cache_creation` of its own as 5-minute writes
   (`llms/anthropic/chat/transformation.py`, `_aggregate_cache_creation_token_details`, lines
   3303-3316, used by `_resolve_cache_creation_token_details`, lines 3319-3332, ahead of the
   top-level `cache_creation`), and whether Anthropic's own top-level split covers the writes of
   every iteration was not checked. In a stream, one event that reports iterations voids the
   split of the whole stream.
9. **No split in an OpenAI-shaped stream.** Where LiteLLM 1.113.2 fills in
   `cache_creation_token_details` itself was read in its source (not run):
   - It fills in a split in one place only, the iterations sum above. Otherwise it passes the
     backend's own `cache_creation` through (`transformation.py`, lines 3326-3332), or reads a
     nested `cache_creation` a backend put in the prompt details (`types/utils.py`, lines
     2009-2010, `_nested_cache_creation_token_details`, lines 1916-1923). Bedrock Invoke and
     Vertex AI answers for Claude are read by subclasses of the same `AnthropicConfig`
     (`llms/bedrock/chat/invoke_transformations/anthropic_claude_transformation.py`, line 86;
     `llms/vertex_ai/vertex_ai_partner_models/anthropic/transformation.py`, line 83), so the same
     iterations sum applies. Bedrock Converse builds the split from AWS's `cacheDetails` and gives
     none unless its 5-minute and 1-hour parts add up to the writes
     (`llms/bedrock/chat/converse_transformation.py`, `_parse_cache_details`, lines 3016-3033).
     The other places that build the two counts are not the answer a client receives: the
     `/v1/messages` stream assembly for LiteLLM's own cost record fills an absent count with 0
     (`llms/anthropic/messages/stream_assembly.py`, lines 396-400), and a cost prediction
     (`llms/anthropic/prompt_cache_pricing.py`, lines 62-74). Searched across the whole package
     for `CacheCreationTokenDetails(`, `ephemeral_5m_input_tokens` and
     `cache_creation_token_details`.
   - A plain answer keeps `iterations` on its usage: `calculate_usage` passes it to `Usage`
     (`transformation.py`, line 3427), which sets every extra field as an attribute
     (`types/utils.py`, lines 2199-2200), so decision 8 sees it.
   - A stream's final usage, the one the client receives, is rebuilt from the chunks
     (`litellm_core_utils/streaming_handler.py`, lines 2717-2730, and line 2963 when async, from
     `stream_chunk_builder`;
     `streaming_chunk_builder_utils.py`, `ChunkProcessor.calculate_usage` from line 1206, a fresh
     `Usage()` at line 1218, from `UsagePerChunk`, lines 1100-1113, which has no `iterations`),
     while the split of the last chunk that had one is kept (lines 1083-1092). Usage on the
     earlier chunks is taken off them (`streaming_handler.py`, lines 3142-3151).

   So a stream's split may have been filled in from iterations that the stream no longer shows,
   and nothing in it tells the two apart: an OpenAI-shaped stream's
   `cache_creation_token_details` is not read, and every write in it is charged at
   `cache_write_per_mtok`. Its counts must still be counts (M-50). A plain OpenAI-shaped answer's
   split is read, unless it reports iterations (decision 8).

## Consequences

- A 5-minute write on a bundled Anthropic model is booked at 1.25 times the input price instead of
  twice it; a 1-hour write as before. Behind a LiteLLM proxy, an `openai/...` override that adds the
  two meters gets the same.
- The user asked for holds sized from the lifetime the request asks for. They are not: an answer
  may not report the split (an older proxy, a garbled field), and it is then charged at the
  fallback, which the hold must cover. The charge, which is what budgets keep, is exact.
- An operator may price 1-hour writes below twice the input (`cache_write_1h_per_mtok`), for a
  contract price, and 1-hour marks are then served on that entry.
- `spendgate migrate` is needed (migration 0007). The previous release runs on the new schema.
- Not guaranteed: that the split a server reports is the one it bills. Anthropic sends
  `iterations` for server-side features (from memory, not checked). Server-side compaction is
  refused on `/v1/messages`, but `context_management` is accepted there with the
  `clear_tool_uses_20250919` and `clear_thinking_20251015` edits
  ([ADR-0062](0062-claude-code-through-the-messages-endpoint.md)), and a proxy can add features by
  its own config. Decision 8 covers every answer that shows `iterations`; decision 9 covers
  LiteLLM streams, which may not. What remains trusted is a plain answer, or an Anthropic-shaped
  stream, that shows no iterations and whose split adds up.
- A LiteLLM stream's five-minute writes are booked at the fallback (the one-hour price on the
  bundled entries), as before this record; only plain LiteLLM answers get the 5-minute price.
- Not done: holding at the 5-minute price where the provider always reports the split (Anthropic's
  own API). It would lower holds for cached prompts; a possible follow-up.

## Rejected

- **Holding at the price of the lifetime the request marks.** The settle charges the fallback when
  the answer does not split, and a proxy may cache on its own whatever the request marks
  (ADR-0060): the hold would not cover it.
- **Replacing `cache_write_per_mtok` with the two meters.** Every override and older catalog would
  stop loading, and an answer without a split would have no price.
- **Making a garbled Anthropic split unreadable (the full hold).** The write count beside it is
  readable, and pricing it at the fallback is never below the bill; refusing the whole usage would
  charge the hold for a field that only lowers the price.
- **Trusting an OpenAI-shaped split whose 1-hour count is present, or that adds up to the
  writes.** LiteLLM's sum over iterations sets both counts and always adds up to the writes
  (`transformation.py`, lines 3309-3316), so neither tells it from the backend's own split.
- **Reading the split in the Bedrock adapter.** Not read from AWS's documentation for this change;
  Bedrock entries keep one price, the dearer.
