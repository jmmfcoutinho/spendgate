# ADR-0063: LiteLLM response-cache hits and upstream headers

**Status:** Proposed
**Date:** 2026-12-11

## Context

A company runs spendgate in front of its LiteLLM proxy: an `openai` deployment (and, with bearer
auth on the `anthropic` adapter, an `anthropic` one) whose `base_url` is the proxy. LiteLLM has a
response cache: a byte-identical request is answered from it without calling the provider. The
cached answer replays the first answer's `usage`, so up to 0.9.1 spendgate priced it again: four
identical calls were booked four times while the provider billed one. The headers that tell which
LiteLLM deployment served a call and what LiteLLM says it cost were neither recorded nor relayed.

What LiteLLM does was read from its source and observed (non-stream and stream
`/v1/chat/completions` for OpenAI and Anthropic models, and `/v1/messages` both ways): observed on
2026-12-11 against a local LiteLLM 1.113.2 proxy with its in-memory response cache and a fake
upstream; source lines cited are from the litellm 1.113.2 wheel:

- **The hit signal is `x-litellm-cache-key`.** `get_custom_headers` sets it from the answer's
  hidden `cache_key` (`litellm/proxy/common_request_processing.py:3088`) and drops every header
  whose value is empty, `None` or `"None"` (`:3057`, applied at the end of the function). The
  caching handler stamps `cache_key` on an answer only in its hit branches
  (`litellm/caching/caching_handler.py:542` and `:759`); a stream's pre-stream metadata carries
  `cache_key: ""` (`litellm/llms/custom_httpx/llm_http_handler.py:765`), so a miss has none.
  Observed: present on every hit, absent on every miss, on every endpoint, streamed or not. There
  is no `x-litellm-cache-hit` header.
- **A hit states a cost of `0.0`.** `_response_cost_header_value` returns 0.0 whenever the answer
  is a cache hit (`common_request_processing.py:2394`), written by `cost_headers` as
  `x-litellm-response-cost` (`:2432`, `:2446`). Observed: `0.0` on every hit; a priced miss states
  its cost (`0.0096` in the issue, `0.0003` and `0.00068` in the recording).
- **A zero is not a hit.** LiteLLM states 0 for a model it cannot price (`cost_headers` drops the
  header only when it knows the price is unknown, `:2432` to `:2441`), and a streamed miss sends no
  cost header at all while its component headers (`-original`, `-input`, `-output`) read `0.0`.
- **The body is a replay.** A hit replays the first answer's `usage` byte for byte (and the SSE
  verbatim on `/v1/messages`); an OpenAI-shaped stream hit is re-chunked with the same final usage,
  which even carries `usage.cost`, the first answer's cost. A provider's own prompt cache is
  something else: the provider is called and bills the reads it reports (`cached_tokens`,
  `cache_read_input_tokens`), with no cache key header.
- Every answer carries `x-litellm-model-id` (the LiteLLM deployment's id) and `x-litellm-call-id`
  (new on a hit too). Concurrent identical requests are not merged: each reaches the provider.

## Decision

1. **`upstream: direct | litellm`** (default `direct`) under `providers.<slug>`, overridable per
   deployment like `base_url` and `auth`. `litellm` means a LiteLLM proxy you run, whose cache hits
   you are not billed for: a hosted LiteLLM-based gateway may bill cache hits, and spendgate would
   book them at zero. `litellm` is allowed only for `openai` and `anthropic` and refused at config
   load elsewhere, and refused on a deployment (its own setting or its provider's) whose
   `base_url` is a provider's own API: `api.openai.com`, an Azure OpenAI host or
   `api.anthropic.com` (`core.hosts`, the hosts the billing rule of M-28 uses), which bill every
   answer. It reaches the pipeline on `Deployment.upstream`. A
   `direct` deployment's LiteLLM headers are never read.
2. **The cache-hit rule (M-52).** On a `litellm` deployment a 2xx answer is a response-cache hit
   only when `x-litellm-cache-key` has a clean value (below) and `x-litellm-response-cost` is plain
   decimal text (`[0-9]{1,30}(.[0-9]{1,30})?([eE][-+]?[0-9]{1,3})?`, read with `Decimal`, never a
   float) equal to exactly zero. A missing, malformed (a sign, NaN, inf, a list, out of int64),
   non-zero cost, or no cache key, is no hit. The decision is the pure `core.upstream_facts`; it is
   applied where a buffered answer's usage is read (`forward_results.worth`) and where a stream's
   row is written (`StreamBody._record`, from the stream's head), by `settle.upstream_reading`,
   for every adapter.
3. **A hit costs nothing.** Its reading is a cost of zero; the replayed usage is kept on the row,
   not priced. The call settles at zero, which ends its hold; the row says `cache_hit`. The output
   ceiling and hold are unchanged: whether a call will be a hit is not known before it is sent.
   The adapter's floor still applies: a hit stream cut before its end, or one whose usage is
   doubtful (M-39), costs the hold as M-13 says, `cache_hit` recorded. Only an answer that ended
   as it should is free.
4. **LiteLLM's stated cost is recorded, never charged.** Every `litellm` row keeps
   `upstream_model_id` (`x-litellm-model-id`) and `upstream_cost_nano` (`x-litellm-response-cost`
   in USD nano, rounded up; NULL when absent or malformed). spendgate keeps charging its own price,
   so the drift between the two is visible. The per-call log line carries `cache_hit`,
   `upstream_model_id` and `upstream_cost`.
5. **Clean values only.** A header value is kept (stored, logged, relayed) only when it is 1 to 200
   printable ASCII characters; otherwise it is NULL or left out.
6. **Relaying.** `relay_upstream_headers` (per provider, overridable per deployment, default empty)
   names headers copied from the upstream answer (a stream's head) onto the client's. The names
   are chosen, each at most once, from a fixed list of LiteLLM's: `x-litellm-model-id`,
   `x-litellm-model-name`, `x-litellm-model-group`, `x-litellm-response-cost`,
   `x-litellm-cache-key`, `x-litellm-call-id`, `x-litellm-version`,
   `x-litellm-response-duration-ms`, `x-litellm-attempted-retries` and
   `x-litellm-attempted-fallbacks`. Any other name is refused at config load with a message that
   lists them: a filter on the name alone would pass `x-litellm-model-api-base`, whose value is a
   backend URL that can hold a user and password or an `?api-key=` query. A value is copied only
   when it is clean (above) and, as a second check, holds none of `@`, `://`, `key=`, `token=`,
   `secret` or `password` (any case); otherwise that header is left out. spendgate's own headers
   are set after them and win.
7. **Schema.** Migration 0006 adds the nullable `calls.cache_hit`, `calls.upstream_model_id` and
   `calls.upstream_cost_nano` on both backends, with no backfill: an expand step that the previous
   release runs on. New rows store `cache_hit` 0 or 1.
8. **`GET /usage`** counts the hits in each row (`cache_hits`) and in the total
   (`total_cache_hits`); they are among `calls` and add nothing to the cost on either basis. Their
   replayed tokens are summed as reported. `spendgate usage` shows a `CACHE_HITS` column.

## Consequences

- Behind a LiteLLM response cache, repeated identical calls cost what the provider billed. A hit
  still takes its hold for the length of the call, so a budget near its cap may refuse a call that
  turns out to be a hit.
- The trust boundary moves: on an `upstream: litellm` deployment the LiteLLM proxy can make a call
  free by sending both headers. It is the operator's own server, named in their config, and it
  already decides what reaches the provider; a `direct` deployment is unaffected
  (threat-model.md, TH-42 and C-43).
- A LiteLLM version that sent the cache key on misses would make a miss of an unpriced model look
  like a hit. 1.113.2 does not; the rule is tied to it and needs checking on a LiteLLM upgrade.
- `tpm` (M-34) counts a hit's replayed tokens: conservative, the limit is about the caller.
- The new headers are relayed only when the operator lists them; the default answer is unchanged.
  A LiteLLM header not on the list (a new one, or one that names a backend) needs a change here
  before it can be relayed.
- A deployment on OpenAI's, Azure OpenAI's or Anthropic's own API cannot be marked `litellm`, so
  their headers never make a call free. A hosted LiteLLM-based gateway on another host can be:
  configuring it `litellm` is the operator's statement that its cache hits are not billed.

## Rejected

- **Charging LiteLLM's stated cost.** LiteLLM states 0 for a model it cannot price, and its price
  data is not spendgate's catalog: a zero from an unknown price would under-charge (fail open).
- **A zero cost alone, or the cache key alone, as the signal.** The first is an unpriced model; the
  second would trust a header no price backs. Both are required.
- **Reading the body's `usage.cost` or the component cost headers.** The body replays the first
  answer's cost, and a streamed miss's components read 0.0.
- **Lowering the hold for a likely hit.** Nothing before the send says the answer will be cached.
- **Reading LiteLLM headers on every `openai` deployment.** Any server could then send them; the
  operator says which deployment is a LiteLLM proxy.
