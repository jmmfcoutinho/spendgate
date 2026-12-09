# ADR-0058: `thinking` on chat completions to an OpenAI-compatible server

**Status:** Proposed
**Date:** 2026-12-09

## Context

The LiteLLM SDK forwards a top-level `thinking` object (`{"type": "enabled", "budget_tokens": N}`)
on chat completions to an OpenAI-compatible proxy, for Claude models among others (#189). Up to
0.8.0 the chat allowlist had no such field, so the call was refused `invalid_request` before the
hold. The Messages endpoint already accepts `thinking` (`type`, `budget_tokens`, `display`).

`thinking` is not an OpenAI field. What it does depends on the server, so it may be accepted only
where the hold covers it whatever the server makes of it. The hold is sized on the one output ceiling
spendgate forwards (`max_completion_tokens`, M-15), and the upstream must honour it (protocol.md
2.1). Thinking tokens are output tokens inside that ceiling: Anthropic requires `budget_tokens` below
`max_tokens`. LiteLLM 1.113.0, read in its source: it sends `max_completion_tokens` to Anthropic as
`max_tokens`, lowers a `budget_tokens` at or above `max_tokens` to `max_tokens - 1` rather than
raising `max_tokens`, and for Gemini adds the thoughts to `completion_tokens`.

## Decision

1. `thinking` is accepted on `/v1/chat/completions` by the `openai` adapter and forwarded as sent.
   It may hold only `type` (`enabled`, `adaptive` or `disabled`), `budget_tokens` (an integer of at
   least 1) and `display` (a string). Anything else is `invalid_request`, `param` naming the field,
   before the hold.
2. `budget_tokens` must be below the resolved output ceiling, the one that is held and forwarded
   (M-48). So a server that passes the field on cannot be asked for more thinking than the ceiling
   allows, whatever it does with it.
3. The hold is unchanged: its output part is the ceiling, and the field's own bytes count as input,
   like every byte that is sent (M-42). Usage is read as for any chat answer: `completion_tokens` is
   booked.
4. Refused where the provider does not take the field, so it is never sent there: by
   `azure_openai` before the hold, and on OpenAI's own hosts (`api.openai.com` and its data residency
   hosts) when the deployment is picked, before anything is sent (the hold is released at 0).
5. Not on `/v1/responses`, which keeps its own `reasoning` field.

## Consequences

- An app that sends `thinking` through LiteLLM works without a change on its side.
- A route with an OpenAI-hosted deployment refuses `thinking` after its hold is taken (the
  deployment is known only then); nothing is sent and the hold is released.
- Whether a given server bounds thinking by the forwarded ceiling stays the operator's check, as for
  every other output: protocol.md 2.1 already makes honouring that ceiling a requirement.

## Rejected

- **Holding the budget on top of the ceiling.** It would double-count what the ceiling already
  covers wherever the server honours it, and would not help where it does not.
- **A per-deployment opt-in key.** The rule in decision 2 keeps the hold sound on every server that
  honours the ceiling, which every OpenAI-compatible deployment must already do; a key would add
  configuration without adding safety.
