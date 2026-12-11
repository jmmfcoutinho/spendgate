# ADR-0061: Message history and prompt caching on chat completions

**Status:** Proposed (extends [ADR-0058](0058-thinking-on-chat-completions.md); amends
[ADR-0049](0049-hold-covers-what-is-sent.md) for the fields below); decision 3 amended by
[ADR-0064](0064-cache-write-prices-per-ttl.md): a `ttl: 1h` mark is also accepted where the entry
has `cache_write_1h_per_mtok`
**Date:** 2026-12-09

## Context

An agent app built on the LiteLLM SDK (Claude Opus and Sonnet 5.5, Gemini 3) reaches spendgate's
`/v1/chat/completions` as an OpenAI-compatible server. A sweep ran the real SDK (1.113.0 and
1.80.17) against a recorder and checked every body it sent against the chat allowlist. Up to 0.9.0
spendgate refused, before the hold, almost every agent loop and every cached prompt:

- The app appends the model's answer to its history as LiteLLM returned it (LiteLLM's documented
  pattern). For Claude that message carries `reasoning_content`, `thinking_blocks` and
  `provider_specific_fields` (`citations`, `thinking_blocks`); for Gemini 3, each tool call carries
  `provider_specific_fields.thought_signature`, which the model needs back on the next turn.
- Prompt caching is set with `cache_control` on content parts, messages and tool definitions, in
  the shape the `/v1/messages` adapter already accepts.
- Small knobs: `top_k`, `prompt_cache_key`, `safety_identifier`, `output_config.effort`, an image
  URL given as a string or with a `format`, and `thinking.display` `updates`.

All of these are sent upstream and billed as input. A signature stands for thinking the provider may
bill above the text the app sees, and a cache write is billed above the input price.

## Decision

1. **History on assistant messages only.** An `assistant` message may carry `reasoning_content` (a
   string or null), `thinking_blocks` (a list of `{type: thinking, thinking, signature}` or
   `{type: redacted_thinking, data}`, each string required, nothing else) and
   `provider_specific_fields` with only `citations` (null), `thinking_blocks` (as above), `refusal`
   and `reasoning_content` (strings or null). A tool call may carry `provider_specific_fields` with
   exactly `{thought_signature: string}`. Any other key is refused with its full path, among them
   `server_tool_calls`, `web_search_results`, `tool_results`, `compaction_blocks`,
   `context_management` and `container`; so is any of these fields on another role.
2. **The hold covers them (M-42).** Every string in `reasoning_content`, `thinking_blocks` and
   `thought_signature`, keys included, is held at the larger of its UTF-8 bytes and its count with
   the safety margin, each string apart (`Input.add_opaque`). The bytes bound the tokens of what a
   signature stands for, as for the signatures and encrypted reasoning the estimate already counts
   at their bytes.
3. **Prompt caching where cache writes are priced (M-51).** `cache_control` is accepted on content
   parts, on messages of every role and on tool definitions (`tools[i].cache_control`), as
   `{type: ephemeral}` with an optional `ttl` of `5m` or `1h` (one check, shared with the
   `/v1/messages` adapter). It is accepted only when the route's catalog entry prices
   `cache_write_per_mtok`; otherwise it is refused `invalid_request` before the hold, `param` naming
   the first mark. A mark with `ttl: 1h` is accepted only where that price is at least twice the
   entry's input price, what Anthropic bills a one-hour write (`CleanRequest.cache_write_one_hour`):
   an entry with the 5-minute price (1.25 times) would hold and book it below its bill. The same
   rule holds on `/v1/messages`, where an operator's `anthropic/` entry may carry the 5-minute price.
   The pipeline tells the adapter through `CleanRequest.cache_write_priced`, which is
   false for a direct caller, so `translate` refuses alike. The hold prices the whole prompt at the
   dearest input meter, the cache write price included, so a prompt written to the cache in full is
   covered. Top-level `cache_control` stays refused, as on `/v1/messages`.
4. **`thinking.display` may be `updates`**, with `enabled` and `adaptive` only (amends ADR-0058,
   decision 1). It is a beta value: the server behind spendgate must send Anthropic's beta header.
   It is billed as the other display values are.
5. **Images.** `image_url` may be the URL string itself, under the same rule as `image_url.url`
   (inline base64 of a priced image type; a remote URL only with `fail_open.allow_remote_media`).
   `image_url.format` may be `image/png`, `image/jpeg`, `image/webp` or `image/gif` (M-14); any
   other value is refused.
6. **Small parameters.** `top_k` is a positive integer. `prompt_cache_key` and `safety_identifier`
   are strings of 1 to 256 characters (our bound, not a provider's). `output_config` holds only
   `effort`. `effort` and `reasoning_effort` are one of `none`, `minimal`, `low`, `medium`, `high`,
   `xhigh` and `max`; an object or any other value is refused (it was passed through unchecked).
7. **Unchanged, still refused:** `service_tier`, `speed`, `prompt_cache_retention`, `prediction`,
   `web_search_options` and hosted tools, `context_management`,
   `include_server_side_tool_invocations`, file and document parts, audio, `store: true`,
   `functions` and `function_call`.

## Consequences

- The recorded Claude and Gemini 3 tool loops and cached agent turns run unchanged
  (`tests/integration/test_litellm_agent_loops.py`, bodies in `tests/data/litellm_sweep/`).
- Thinking text and signatures in history hold more than the same text as plain content: prose at
  its bytes is several times its heuristic count. Holds rise for agent loops; charges
  do not, since they come from usage.
- `cache_write_per_mtok` on a chat entry now means that the server behind the route bills cache
  writes per token at that price and nothing else for a cache mark. A `1h` mark needs the one-hour
  write price (twice the input), as Anthropic entries carry (M-27); with the 5-minute price only
  5-minute marks are served. An entry without it refuses cache marks.
- A refusal inside `tool_calls[k].function` now names its full path (it named the bare key).
- OpenAI's own hosts and Azure OpenAI do not take these fields. They are not refused there before
  sending: such a rejection is charged as M-28 says.
- What LiteLLM sends was observed in the sweep. What the providers bill for history thinking, cache
  writes and `display: updates` is taken from their documentation as the maintainer read it; it is
  not re-read for this record.

## Rejected

- **Dropping the history fields before forwarding.** Claude needs a tool loop's thinking blocks
  back, and Gemini 3 its thought signatures (from memory of their documentation, not re-read for
  this record); the app would break.
- **Holding history text at the heuristic.** A signature may stand for more thinking than the text
  shows, and the provider bills it as input; bytes are the bound the estimate already uses for
  opaque fields.
- **Accepting `cache_control` on every route.** A route whose entry has no write price would book a
  cache write at the input price.
- **Checking the cache price in the pipeline alone.** The adapter would then accept a mark from a
  direct caller; a flag the pipeline sets keeps the check in the adapter and fails closed.
