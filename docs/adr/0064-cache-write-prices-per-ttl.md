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
3. **The adapters fill the split only when the answer gives it.** Anthropic, plain and streamed:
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
- Not guaranteed: that the split a server reports is the one it bills. LiteLLM 1.113.2 adds writes
  of the `usage.iterations` entries that carry no split to the 5-minute count
  (`transformation.py`, lines 3303-3316): if those were 1-hour writes, a proxy route whose entry
  prices `cache_write_5m_per_mtok` books them at the 5-minute price. Anthropic sends `iterations`
  for server-side features (from memory, not checked) that spendgate refuses on both endpoints
  (`context_management`); a proxy could still add them by its own config. An entry without the
  5-minute meter is not exposed.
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
- **Reading the split in the Bedrock adapter.** Not read from AWS's documentation for this change;
  Bedrock entries keep one price, the dearer.
