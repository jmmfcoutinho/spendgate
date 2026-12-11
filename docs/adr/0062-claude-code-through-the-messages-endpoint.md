# ADR-0062: Anthropic's coding agent through the Messages endpoint

**Status:** Proposed (extends the `/v1/messages` allowlist of protocol.md 2.7; adds an endpoint)
**Date:** 2026-12-11

## Context

Anthropic's coding agent, the `claude` CLI, and the Claude Agent SDK, which runs it, speak only the
Anthropic Messages API. A user wants them to run through spendgate to a company LiteLLM proxy: an
Anthropic-compatible server that serves `/v1/messages`, takes its key as `Authorization: Bearer`
and expects LiteLLM model names such as `anthropic/claude-sonnet-5-5` as they are.

A recorder captured what the client sends (observed 2026-12-11, CLI 2.1.341 and claude-agent-sdk
0.2.192, which bundles CLI 2.1.345: `-p`, `--output-format stream-json`, an interactive session in
auto permission mode, `/context`, the SDK's `query` and client, and forced 400, 401, 402, 403, 429
and 529 answers). Up to 0.9.1 spendgate refused every turn before the hold:

- Each call is `POST /v1/messages?beta=true`, always streamed, with `anthropic-version: 2023-06-01`
  and up to 14 `anthropic-beta` values. `/context` sends `POST /v1/messages/count_tokens?beta=true`
  (24 calls), with only `model`, `messages` and `tools`. The key comes in `x-api-key`
  (`ANTHROPIC_API_KEY`) or as `Authorization: Bearer` (`ANTHROPIC_AUTH_TOKEN`), never both.
- Every main turn has `context_management: {edits: [{type: clear_thinking_20251015, keep: all}]}`,
  `thinking: {type: adaptive, display: omitted | updates}`, `output_config: {effort}` (title
  requests add a JSON-schema `format`), `metadata.user_id` holding a JSON document as a string,
  and a `role: "system"` message carrying a message-level `output_config: {effort}`. A tool has no
  `type`; one has `defer_loading: true`. Interactive auto mode's first turn adds a `safeguards`
  field (an Anthropic-side classifier review) with the `dangerous-tool-use` beta.
- `max_tokens` is 128,000 on every main turn and 32,000 on a small-model request.
- The adapter sent its credential in `x-api-key` only; `bearer_token` failed at the first call.
- After a 400 the client retries six times within 0.02 s with fewer features, so a refusal of an
  ordinary turn costs the user features, not only a round trip.

Anthropic's token counting page (platform.claude.com/docs/en/build-with-claude/token-counting, read
2026-12-11): "Token counting is **free to use** but subject to requests per minute rate limits",
and "Token counting and message creation have separate and independent rate limits." The client's
gateway compatibility page (code.claude.com/docs/en/llm-gateway-protocol, read 2026-12-11) calls
`count_tokens` optional (without it the client estimates by characters), says each credential
variable maps to one header, and that the client falls back to its own classifier requests when the
gateway answers 400 to `safeguards`.

## Decision

1. **Bearer auth for `anthropic` deployments.** `auth: bearer_token` sends the credential as
   `Authorization: Bearer`; `api_key` (the default) sends `x-api-key`; never both. The load refuses
   `bearer_token` on `api.anthropic.com` and its subdomains (spendgate sends Anthropic's API an API
   key in `x-api-key`; from memory, not confirmed against a source here: Anthropic's API also takes
   OAuth access tokens as `Authorization: Bearer`, which spendgate does not store) and `sigv4` on
   any `anthropic` deployment. Error answers keep the billing rule
   of M-28: a host other than Anthropic's own made no promise that they are free.
2. **The query string is dropped.** Routing matches the path; the upstream URL is the deployment's
   `base_url` plus a fixed path. A test pins that `?beta=true` reaches neither the provider nor the
   checks.
3. **`POST /v1/messages/count_tokens`, never billed (M-53).** An endpoint that is not `billed`
   (`pipeline.model.Endpoint`) leaves the hold path in `Pipeline._handle` for `pipeline.counting`:
   the key as on every call (either header); the model routed and allowed for the key, labels and
   the session header checked (`steps.route_call`); a catalog entry in force whose mode serves
   messages; the adapter's allowlist of a message without `max_tokens`, `stream`, `stop_sequences`,
   `metadata` and sampling; the stops a hold would find, read by a new read-only
   `MoneyLedger.stopped` (the key's scope chain read whole, disabled scopes, a kill switch on the
   chain, the key or one it replaced, the model under any route key, every candidate provider; a
   session switch is not read, since only a hold enters a session); the key's request rate and
   concurrency (not its token rate: a count produces no tokens). Anthropic documents counting as
   free on its own API only, so a count is sent only to a deployment on `api.anthropic.com` (or a
   subdomain) or to one whose operator set `forward_count_tokens: true` (on the deployment or its
   `anthropic` provider block; any other provider fails the load), because they know the server
   does not bill counts. A route with neither refuses the count with `invalid_request`, naming
   `forward_count_tokens`, before any contact; the client then estimates the count itself, as its
   gateway page describes. The count is sent to the first such deployment that is not cooling, at
   `base_url` plus `/v1/messages/count_tokens`, with the same auth, version and beta headers and
   the deployment's model name, and its answer changes no breaker. Each count sent is reported to
   the observer and logged as one `count` line (request id, key prefix, route, deployment,
   provider, the status answered and the upstream's), never with its body. A 2xx is relayed only when its `input_tokens` is a count; anything else is an error
   (502, or the provider's error mapped as on `/v1/messages`), never a number spendgate made up.
   Nothing is held, charged or written to the ledger; the cost header says zero.
4. **What the recorded client sends is accepted, field by field.**
   - `messages` may hold `role: "system"` entries: text blocks or a string, plus an `output_config`
     with `effort` only; with that `output_config` the content may be empty (`[]`).
   - `context_management.edits` takes only the edits that clear input: `clear_tool_uses_20250919`
     (`trigger` of `input_tokens` or `tool_uses`, `keep` of `tool_uses`, `clear_at_least` of
     `input_tokens`, each `{type, value}` with a whole number; `exclude_tools`, a list of names;
     `clear_tool_inputs`, a boolean or a list of names) and `clear_thinking_20251015` (`keep` of
     `all` or `{type: thinking_turns, value}`). The hold is sized on the body as sent, before
     anything is cleared, so clearing only lowers the bill against it (M-53).
   - Tools may carry `eager_input_streaming`, `defer_loading` and `input_examples` besides
     `strict` and `cache_control`; a deferred definition is not loaded, an example is held as the
     bytes it is.
   - `metadata.user_id` is any string of at most 1,024 characters (it is still used for attribution
     only when it fits the label charset).
5. **Refused by name, as what spendgate cannot price:** `compact_*` context edits (server-side
   compaction runs extra model calls billed in `usage.iterations`), `safeguards` (Anthropic's
   documentation read here says nothing of what the review costs), server tools (the message
   names the tool type: billed per use), `document` blocks (a PDF is billed per page as text and
   images, which the hold cannot bound), and, as before, `mcp_servers`, `container`, `speed`,
   `inference_geo`, `service_tier` and top-level `cache_control`.
6. **Betas stay the operator's list.** `anthropic.allowed_betas` is authoritative and the body is
   still checked field by field. The load refuses a beta spendgate knows changes the price and
   cannot price, by prefix: `context-1m-`, `fast-mode-`, `compact-`, `code-execution-`, `skills-`
   and `mcp-client-`. A refused beta is named in the error, which points to
   `anthropic.allowed_betas`. The recipe lists the 14 values the recorded sessions sent.
7. **The adapter is split.** The request checks move to `providers/anthropic_request.py`; the
   adapter module keeps translation, usage, errors and billing (ADR-0007 limits).

## Consequences

- The recorded sessions run unchanged through a LiteLLM proxy, buffered or streamed, tool loops
  included, charged from usage with cache reads and writes at their own prices
  (`tests/integration/test_cli_through_litellm.py`; shapes in
  `tests/contract/providers/anthropic/test_cli_shapes.py` and its fixture, the first recorded turn
  with every text replaced).
- Auto permission mode's first interactive turn is refused (`safeguards`); the client falls back to
  its own classifier requests, which are ordinary, priced calls. `-p`, the SDK and the other
  permission modes are not affected.
- `max_tokens: 128000` makes every turn hold 128,000 output tokens. A key's `max_output_tokens`
  refuses a larger request (413) rather than lowering it (M-09, M-15 unchanged), so an operator sets
  the same cap on the key and in the client (`CLAUDE_CODE_MAX_OUTPUT_TOKENS`, named on the client's
  gateway page).
- A token count costs no money but takes a place in the key's request rate and concurrency, and a
  provider answer that is not a count reaches the client as an error.
- Behind a LiteLLM proxy or another compatible server, counts are refused until the operator sets
  `forward_count_tokens: true` on that deployment; until then the client estimates its counts.
- `MoneyLedger` has a ninth method; test doubles built on `MoneyLedgerProxy` inherit it.
- Cache writes are charged per lifetime where the answer reports the split
  ([ADR-0064](0064-cache-write-prices-per-ttl.md), M-54): the bundled Anthropic entries price
  five-minute and one-hour writes each at its own price. Writes the answer does not split (no
  split, one that cannot be read, an answer that reports `usage.iterations`, a LiteLLM stream) are
  booked at the one-hour price, above their bill when they were five-minute writes.

## Rejected

- **Holding and releasing a count at zero.** It would run the whole money path for nothing, count
  a step against a session's `max_steps` and leave a call row per count.
- **Lowering a client's `max_tokens` to the key's cap.** It would change the model's answer behind
  the client's back and is a change to M-09 and M-15 of its own; a refusal names the cap.
- **A built-in "client preset" for the betas.** The list changes with every client release; the
  operator's list stays the one place, and the body checks are what protect the bill.
- **Forwarding the client's query string.** Nothing in it is needed upstream, and an unchecked query
  could reach a proxy that reads it.

## Open questions

- Whether `safeguards` (the server-side classifier review) is billed, and how. Until Anthropic
  documents it, it stays refused.
- What `afk-mode`, `thinking-token-count`, `redact-thinking`, `per-turn-control`,
  `mid-conversation-tool-changes` and `dangerous-tool-use` change at Anthropic, and whether that
  changes the price: not looked up. An allowed beta is forwarded as a header, so it can change what
  the server does without a body field; the recipe marks these six "not looked up: allow only if
  you accept that".
- A five-minute and a one-hour cache write price in the catalog would book the client's writes
  exactly. Answered by [ADR-0064](0064-cache-write-prices-per-ttl.md): each is charged at its own
  price where the answer reports the split, the rest at the one-hour price.
- Which Anthropic-compatible servers leave a count unbilled. Anthropic's own API does, by its
  documentation; what a LiteLLM proxy (1.113.2 or another) does with `count_tokens` for its
  backends (answer it itself or forward it, and whether a backend bills it) was not looked up.
  Counts reach such a server only where its operator sets `forward_count_tokens: true`; one that
  billed them would see them unbooked here, as M-53 and the threat model (TH-43) record.
