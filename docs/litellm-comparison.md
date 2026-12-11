# spendgate and LiteLLM

[LiteLLM](https://github.com/BerriAI/litellm) is a widely used gateway and SDK that puts many
providers behind one OpenAI-style interface, with routing, keys, budgets and a management UI.
spendgate does less, on purpose. This page says which to pick and why, using only what we could
check. We read LiteLLM's source (the main branch as of 2026-11-11) while designing spendgate, and
re-read the documentation pages cited below on 2026-11-22. LiteLLM changes quickly, so check its
current documentation before relying on any line here.

## Short version

- **Choose LiteLLM** when you need breadth: many providers and models, rich routing (fallbacks
  and load balancing across models), and a full-featured proxy with an admin UI, and you can run
  the larger service that comes with it.
- **Choose spendgate** when the requirement is a budget that holds: a small codebase you can read
  in an afternoon, a design that refuses what it cannot price, and a stated, tested account of
  who pays when a call goes wrong.
- They are not exclusive. A guard in front of any OpenAI-compatible upstream is a legitimate setup
  if you accept that spendgate prices only what its catalog and adapters know; see
  [running spendgate in front of LiteLLM](#running-spendgate-in-front-of-litellm).

## Where they differ

Sources for the LiteLLM column: the source code read on 2026-11-11 (rows that say "we read"), and
the documentation pages [users and budgets](https://docs.litellm.ai/docs/proxy/users),
[alerting](https://docs.litellm.ai/docs/proxy/alerting),
[enterprise](https://docs.litellm.ai/docs/enterprise),
[caching](https://docs.litellm.ai/docs/proxy/caching) and
[reliability](https://docs.litellm.ai/docs/proxy/reliability) as they read on 2026-11-22 (rows that
say "documented").

| | LiteLLM | spendgate |
|---|---|---|
| Aim | One interface to many providers, plus a management layer | Hard spend limits for a few providers |
| Providers | Far more than spendgate | Seven adapters: OpenAI, Azure OpenAI, Anthropic, Bedrock, Google, Azure Speech, ElevenLabs |
| Routing | Fallbacks and balancing across deployments and models | Ordered deployments of one catalog id only; no cross-model fallback |
| Budget check | Reserves the worst case before the call and settles after; the admission check we read was an increment-then-compare, not an atomic check-and-set | One database transaction checks and holds every budget on the scope chain at once |
| Unpriced model | When we read it, a model without price data was not reserved against and was recorded at cost 0 | Refused with `model_not_priced` before any provider contact |
| Fail closed | Options exist (`fail_closed_*`) and were off by default | The default and not switchable by price data; opt-outs are explicit config keys, logged at start |
| Cancelled call | Settled to its input-token cost | Charged the full hold if the request was sent and no usage was seen |
| End-user (customer) budgets | Documented: a budget keyed on the request's `user` field, without a key per customer, shared across keys and teams ([users](https://docs.litellm.ai/docs/proxy/users)) | A `user:` scope with its own budget, reached through a key on that scope. The `X-Spendgate-User` header and the body's `user` field are labels for reports only and never choose a budget |
| Team budgets | Documented: team budgets, with per-member limits inside a team ([users](https://docs.litellm.ai/docs/proxy/users)) | No team object: a budget on any scope of the chain (organisation, project, service, user, session), and every budget on the chain is held at once |
| Budget windows | Documented: `budget_duration` resets a budget after a duration such as `30d`; resets are checked periodically ([users](https://docs.litellm.ai/docs/proxy/users)) | `period: none` (lifetime), `day` or `month`, reset at UTC calendar boundaries; no custom durations |
| Soft-budget alerts | Documented: a `soft_budget` alerts before the hard limit, sent to Slack and other webhooks ([alerting](https://docs.litellm.ai/docs/proxy/alerting)); soft-budget email alerts are listed as an enterprise feature ([enterprise](https://docs.litellm.ai/docs/enterprise)) | `soft_pct` (default 80) marks a budget past its threshold in `spendgate status` and the admin API and writes a `spendgate.budget` warning; with `alerts.webhook` the warning is also posted, signed, to one HTTPS endpoint ([operations](operations.md#budget-warning-webhook)). No Slack or email integration |
| Admin UI and SSO | Documented: an admin UI; SSO for it is free up to 5 users, then needs an enterprise licence ([enterprise](https://docs.litellm.ai/docs/enterprise)) | No UI and no SSO: a CLI and an [admin API](admin-openapi.yaml) on its own listener, with scoped admin keys |
| Guardrails and caching | Documented: guardrails (some open source, some enterprise; [enterprise](https://docs.litellm.ai/docs/enterprise)) and response caching ([caching](https://docs.litellm.ai/docs/proxy/caching)) | Out of scope. Nothing is cached and content is not inspected: every allowed request is forwarded, priced and charged |
| Budgets without a database server | Documented: budgets require a database, and the setup lists Postgres; without one, the global budget does not block ([users](https://docs.litellm.ai/docs/proxy/users)) | Budgets always live in a ledger, but for one host that is a SQLite file, and library mode needs no server at all. Postgres only to share a ledger |
| Size | A large codebase (one proxy module was about 23,000 lines at that commit) | At most six runtime dependencies; module and function size limits enforced in CI |
| Operating footprint | A proxy service with a database; the budget path we read used a Redis-style counter store, which several instances share | One process; SQLite for a host, Postgres to share; no Redis |
| Supply chain | Not assessed here | At most six runtime dependencies; PyPI release by trusted publishing (no token); container image built in CI from the tag, with SBOM and provenance, signed keyless with cosign; base images pinned by digest ([verifying the image](deploy/local.md#container-image)) |
| Telemetry | Not assessed here | None, ever |
| Maturity | Large user base and many integrations | New (pre-1.0), local deployments only, smaller test and user base |

The rows about LiteLLM's behaviour describe the code we read, or the documentation as it read, on
the dates above; they are the reason spendgate exists, not a claim that LiteLLM is unsuitable for
other jobs.

## What spendgate does not do

- Cover providers beyond its seven, or Realtime and hosted tools.
- Route across different models, or balance load by latency.
- Offer a web UI or SSO; administration is a CLI and an [admin API](admin-openapi.yaml).
- Send alerts through Slack or email; budget warnings go to the log and, optionally, one signed
  webhook, and metrics and status are there to alert from.
- Cache responses, or inspect content (guardrails, PII masking, moderation).
- Share rate limits (requests, tokens, concurrency) between instances; budgets are exact in the
  ledger, but those limits are per process.
- Protect against whoever controls the host, or against code that holds a provider key (see
  [how money is protected](how-money-is-protected.md) and the [threat model](threat-model.md)).

## Running spendgate in front of LiteLLM

If you already run LiteLLM for breadth, spendgate can sit in front of it as the budget guard: apps
call spendgate with a spendgate key, and spendgate calls LiteLLM's OpenAI-compatible endpoint as if
it were OpenAI. spendgate holds and settles each call; LiteLLM picks the provider. Three things
keep the money right:

1. **Point the `openai` provider at LiteLLM.** Set `providers.openai.base_url` to LiteLLM's
   OpenAI-compatible root and `credential` to a LiteLLM key. The URL must be `https`, or `http`
   to `localhost`, `127.0.0.1` or `[::1]` only; anything else fails `check-config` ("must be an
   https:// URL (http:// only for localhost)"). In Docker Compose that means LiteLLM serves TLS,
   or runs in spendgate's network namespace so it is on spendgate's loopback: a plain
   `http://litellm:4000` service name is refused.
2. **Price each route with an override entry carrying the real model's prices.** A route whose
   catalog id has no price fails `check-config` and `serve`, and LiteLLM's model group names are
   not in the bundled catalog. Write
   one [override entry](catalog-how-to.md) per group you route, named `openai/<group name>`, with
   the prices and output limit of the model the group really calls (copy them from that model's
   bundled entry or its provider's page, and set `source_url` to that page). If a group can reach
   several models, take the highest price for each meter (input, cached input, output and any
   other meter) and the largest `max_output_tokens` across all of them, even when no single model
   has that combination: spendgate cannot see which one LiteLLM chose, so the entry must cover the
   worst of each. For an Anthropic model include `cache_write_per_mtok` at the 1-hour price, as its
   bundled entry has it, and `cache_write_5m_per_mtok` and `cache_write_1h_per_mtok` so that the
   writes LiteLLM reports by lifetime are booked at their own price (M-54): LiteLLM can cache prompts by itself, and the cache writes it reports are
   booked at that price, or cost at least the hold on an entry without one, which can be half the
   bill (M-50, [ADR-0060](adr/0060-cache-writes-wherever-they-are-reported.md)). `check-config`,
   `serve` and library mode warn at start about each such route.
3. **Disable LiteLLM's cross-model fallbacks for those routes.** A fallback to another model is
   billed at that model's price while spendgate charges the price of the route. Leave the groups
   out of LiteLLM's `fallbacks`, `context_window_fallbacks`, `content_policy_fallbacks` and
   `default_fallbacks`, or set `disable_fallbacks: true` in the metadata of the LiteLLM key that
   spendgate uses ([reliability](https://docs.litellm.ai/docs/proxy/reliability)). The
   per-request form does not help here: spendgate refuses body fields outside its allowlist, so a
   client cannot send it through.

A sketch with made-up numbers and names (`team-chat` is a LiteLLM model group):

```yaml
# litellm-prices.yaml: one entry per LiteLLM model group, at the real model's prices
catalog_version: 1
models:
  - id: openai/team-chat
    mode: chat
    currency: USD
    effective_from: "2026-11-22"
    source_url: https://example.com/pricing   # the real model's provider page
    verified: false
    checked_on: "2026-11-22"
    meters: {input_per_mtok: "1.50", output_per_mtok: "6"}
    limits: {max_output_tokens: 16384}
```

```yaml
# in spendgate.yaml
catalog: {paths: [./litellm-prices.yaml]}
providers:
  openai: {base_url: "https://litellm.internal.example/v1", credential: "env:LITELLM_API_KEY"}
models:
  team-chat: {catalog_id: openai/team-chat, deployments: [{provider: openai}]}
```

Settlement uses the usage LiteLLM returns, priced with your entry. An answer that names no
service tier costs the entry's own price; if the account behind LiteLLM runs a dearer tier by
default (OpenAI Fast, Azure priority processing), price the entry at that tier
([catalog how-to](catalog-how-to.md#account-defaults-that-change-the-price), ADR-0053). What
spendgate cannot see stays outside its guarantee: a call LiteLLM retries upstream is booked once,
and a price copied wrong is charged wrong. Keep LiteLLM's own retries low, and keep LiteLLM on
spendgate's side of the perimeter (only spendgate may reach it, over TLS or spendgate's loopback
as in step 1), so apps cannot call LiteLLM directly.

### Model names as a LiteLLM app sends them

An app built on the LiteLLM SDK names models such as `anthropic/claude-sonnet-5-5` or
`gemini/gemini-3.1-pro-preview`, and the LiteLLM proxy expects the same names. A route key may
contain `/`, so route each name as it is sent
([ADR-0057](adr/0057-route-keys-with-slashes.md)):

```yaml
models:
  anthropic/claude-sonnet-5-5:          # the name the app sends
    catalog_id: openai/anthropic/claude-sonnet-5-5
    deployments: [{provider: openai}]   # sends the catalog id's model part: the same name
  gemini/gemini-3.1-pro-preview:
    catalog_id: openai/litellm-gemini-3.1-pro
    deployments: [{provider: openai, model: gemini/gemini-3.1-pro-preview}]
```

- **Names.** A name is looked up as a route key first, then as a catalog id. A name without a route
  is refused (`model_not_allowed`) before anything is held or sent. A route key that is another
  route's catalog id is refused at start, so one name never means two prices. What goes upstream is
  `deployments[].model`, by default the model part of the catalog id. Each catalog id needs its
  override entry, as in step 2.
- **What matches what.** A key's `allowed_models` matches the route key or the catalog id, so a glob
  such as `anthropic/*` also admits the route `anthropic/claude-sonnet-5-5`. Budget `model_filter`s
  match the catalog id: write `openai/anthropic/*`, not `anthropic/*`. `check-config` warns about a
  bootstrap budget whose filter matches no routed catalog id. A kill switch by model names a catalog
  id and stops every route to it; one on a catalog id that is also a route key, such as
  `anthropic/claude-sonnet-5-5`, stops that route's model too, under all its names (M-49,
  [ADR-0059](adr/0059-a-model-switch-stops-every-name-of-the-model.md)).
- **Output ceiling.** LiteLLM must honour `max_completion_tokens`, the one ceiling spendgate forwards
  ([protocol.md](protocol.md) 2.1). LiteLLM 1.113.0 sends it to Anthropic as `max_tokens` (read in
  its source, not tested against a running proxy here).
- **Thinking.** `thinking` (`type`, `budget_tokens`, `display`) is accepted on chat completions to
  an OpenAI-compatible server and forwarded as sent. `budget_tokens` must be below the output
  ceiling, and the hold is sized on the ceiling as without it (M-48,
  [ADR-0058](adr/0058-thinking-on-chat-completions.md)).
- **Agent loops.** An app may append the model's answer to its history as LiteLLM returned it:
  Claude's `reasoning_content`, `thinking_blocks` and `provider_specific_fields`, and Gemini 3's
  thought signatures on tool calls, are accepted on assistant messages and held at no less than
  their bytes (M-42, [ADR-0061](adr/0061-message-history-and-prompt-caching-on-chat.md)).
- **Prompt caching.** `cache_control` on content parts, messages and tools is accepted only on a
  route whose catalog entry prices `cache_write_per_mtok`; a `ttl: 1h` mark needs
  `cache_write_1h_per_mtok`, or that price at least twice the input price (the one-hour write
  price, M-54). Elsewhere it is refused before the hold (M-51,
  [ADR-0061](adr/0061-message-history-and-prompt-caching-on-chat.md)).
- **Sessions.** Send the `X-Spendgate-Session` header on each call, for example with the LiteLLM
  SDK's `extra_headers` argument, for session limits to apply.

### Response caching in a LiteLLM proxy

A LiteLLM proxy with its response cache on answers a byte-identical request from the cache without
calling the provider, and replays the first answer's `usage`. Priced from that usage, four
identical calls would be booked four times while the provider billed one. Declare a LiteLLM proxy
you run, whose cache hits you are not billed for, with `upstream: litellm` on its `openai` or
`anthropic` provider block (or deployment); a hosted LiteLLM-based gateway may bill cache hits, and
spendgate would book them at zero. The load refuses `upstream: litellm` on `api.openai.com`, an
Azure OpenAI host and `api.anthropic.com`. A 2xx that
carries LiteLLM's `x-litellm-cache-key` and an `x-litellm-response-cost` of exactly zero is then
settled at zero, its replayed usage recorded but not priced (M-52,
[ADR-0063](adr/0063-litellm-response-cache-hits-and-upstream-headers.md)).

- Both signals are needed. LiteLLM also states a cost of 0 for a model it has no price for, so a
  zero alone is priced as before; so is a missing or malformed header, and any answer on an
  `upstream: direct` deployment (the default).
- spendgate keeps charging its own catalog price, never LiteLLM's stated cost: that cost is recorded
  per call (`upstream_cost_nano`, with `upstream_model_id` from `x-litellm-model-id`) so the two can
  be compared.
- A provider's own prompt cache is different: the provider is called and bills the cached reads it
  reports, and they are booked at the entry's cache-read price.
- `relay_upstream_headers: [x-litellm-model-id, x-litellm-response-cost]` passes those headers on to
  clients (names from a fixed list of LiteLLM's, in configuration.md; a value that may hold a URL or
  a credential is left out); `GET /admin/v1/usage` and `spendgate usage` count the hits (`cache_hits`).
- Read in LiteLLM 1.113.2's source and observed on a running 1.113.2 proxy; recheck on an upgrade.
### The `claude` CLI through a LiteLLM proxy

Anthropic's coding agent, the `claude` CLI (npm `@anthropic-ai/claude-code`), and the Claude Agent
SDK, which runs it, speak only the Anthropic Messages API. They run through spendgate to a company
LiteLLM proxy that serves `/v1/messages`, wants `Authorization: Bearer` and names models the
LiteLLM way ([ADR-0062](adr/0062-claude-code-through-the-messages-endpoint.md)). What the client
sends was recorded on 2026-12-11 with CLI 2.1.341 and claude-agent-sdk 0.2.192 (CLI 2.1.345); the
client changes what it sends between releases, so check a new release against a test session.

**spendgate.yaml.** Route each name the client may send: `--model` (or `ANTHROPIC_MODEL`) as typed,
the client's default model when none is given (`claude-opus-5-5` in the recording), and the model of
its background requests (titles), which is the main model unless `ANTHROPIC_DEFAULT_HAIKU_MODEL` (or
`ANTHROPIC_SMALL_FAST_MODEL`, seen in the recording) names another:

```yaml
providers:
  anthropic:
    base_url: https://litellm.example.com   # the LiteLLM proxy, never api.anthropic.com
    auth: bearer_token                      # sends Authorization: Bearer <credential>
    credential: env:LITELLM_KEY
    # forward_count_tokens: true            # only if this proxy does not bill counts (see Paths)
models:
  anthropic/claude-sonnet-5-5:              # the name as the client sends it
    catalog_id: anthropic/claude-sonnet-5-5 # the bundled Anthropic price, cache reads and writes
    deployments: [{provider: anthropic, model: anthropic/claude-sonnet-5-5}]
  claude-opus-5-5:                          # the client's default model, if it may be used
    catalog_id: anthropic/claude-opus-5-5
    deployments: [{provider: anthropic, model: anthropic/claude-opus-5-5}]
anthropic:
  allowed_betas:                            # what the recorded sessions sent (all 14)
    - claude-code-20250219
    - interleaved-thinking-2025-05-14
    - context-management-2025-06-27
    - per-turn-control-2026-07-01  # not looked up: allow only if you accept that
    - mid-conversation-tool-changes-2026-07-01  # not looked up: allow only if you accept that
    - thinking-token-count-2026-05-13  # not looked up: allow only if you accept that
    - advanced-tool-use-2025-11-20
    - effort-2025-11-24
    - thinking-display-updates-2026-08-18
    - structured-outputs-2025-12-15
    - redact-thinking-2026-02-12  # not looked up: allow only if you accept that
    - token-counting-2024-11-01
    - dangerous-tool-use-2026-09-03  # not looked up: allow only if you accept that
    - afk-mode-2026-01-31  # not looked up: allow only if you accept that
```

`allowed_betas` is the operator's list, and an allowed beta is forwarded upstream as the client sent
it. The request body is still checked field by field, so a beta lets through no body field spendgate
cannot price; a beta can still change what the server does, and what it bills, without any field. In the recording, plain `-p` turns sent the first
eight; the Agent SDK and `--output-format stream-json` add `thinking-display-updates`; interactive
sessions add `dangerous-tool-use` and `afk-mode`; title requests add `structured-outputs` (and, when
interactive, `redact-thinking`); token counts send `claude-code`, `interleaved-thinking`,
`context-management` and `token-counting`. The body fields the recorded betas use are each checked
as one that changes no price (thinking, effort and structured output are output tokens the hold
covers, context editing that only clears input, deferred tool definitions) or refused. Six of the
betas are marked "not looked up" in the list: `afk-mode-2026-01-31`,
`thinking-token-count-2026-05-13`, `redact-thinking-2026-02-12`, `per-turn-control-2026-07-01`,
`mid-conversation-tool-changes-2026-07-01` and `dangerous-tool-use-2026-09-03`. What they change at
Anthropic, and whether that changes the price, was not looked up (an open question in ADR-0062):
allow them only if you accept that. A beta that spendgate knows changes the
price (`context-1m-*`, `fast-mode-*`, `compact-*`, `code-execution-*`, `skills-*`, `mcp-client-*`) fails
the load. An unlisted beta is refused, named, with a pointer to `anthropic.allowed_betas`; the client
then retries with fewer features.

**The client's environment.**

```bash
export ANTHROPIC_BASE_URL=https://spendgate.example.com   # spendgate, not LiteLLM
export ANTHROPIC_AUTH_TOKEN=sg-ab12-...                   # sent as Authorization: Bearer
# or: export ANTHROPIC_API_KEY=sg-ab12-...                # sent as x-api-key
export ANTHROPIC_CUSTOM_HEADERS="X-Spendgate-Session: my-task"   # session limits (see Sessions)
export ANTHROPIC_MODEL=anthropic/claude-sonnet-5-5        # or --model
export ANTHROPIC_DEFAULT_HAIKU_MODEL=anthropic/claude-sonnet-5-5   # background requests
export CLAUDE_CODE_MAX_OUTPUT_TOKENS=32000                # see Output ceiling
```

spendgate takes its `sg-` key in either header (the same key in both, as an `apiKeyHelper` sends
it, is accepted too). The names `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_API_KEY`,
`ANTHROPIC_CUSTOM_HEADERS`, `ANTHROPIC_DEFAULT_HAIKU_MODEL` and `CLAUDE_CODE_MAX_OUTPUT_TOKENS` are
from the client's gateway pages (code.claude.com/docs, read 2026-12-11); `ANTHROPIC_MODEL` is from
memory and `ANTHROPIC_SMALL_FAST_MODEL` was seen in the recording.

- **Paths.** Every call is `POST /v1/messages?beta=true`, streamed; `/context` also sends
  `POST /v1/messages/count_tokens?beta=true`. The query is dropped, never forwarded. A token count
  is free on Anthropic's own API, so spendgate relays it and never holds, charges or books it; the
  key, the model, its kill switches and the key's request rate apply (M-53). Because a count is
  never booked, spendgate sends it to a server other than `api.anthropic.com` only when that
  deployment (or its provider block) has `forward_count_tokens: true`; otherwise the count is
  refused (`invalid_request`, 400) before any contact and the client estimates it locally. Set
  `forward_count_tokens: true` on the LiteLLM deployment only if your LiteLLM proxy does not bill
  counts: what LiteLLM 1.113.2 does with `count_tokens` for its backends was not looked up.
- **What is charged.** The usage each answer reports, at the route's catalog entry: cache reads at
  the cache read price, cache writes at the price of their lifetime where the answer reports the
  split and the entry prices it ([ADR-0064](adr/0064-cache-write-prices-per-ttl.md); the bundled
  Anthropic entries do). Writes without a split, including those of an answer that reports
  `usage.iterations` and of a LiteLLM stream, are booked at `cache_write_per_mtok` (the one-hour
  price on the bundled entries): above the bill for a five-minute write, never below.
- **Output ceiling.** The client asks for `max_tokens: 128000` on every turn (32,000 on a small-model
  request), and the hold is sized on it: 128,000 output tokens of Opus 5.5 is 2.56 USD held per
  call. A key's `limits.max_output_tokens` (or `defaults.max_output_tokens`) caps that, but a request
  above the cap is refused (`request_too_large`, 413, naming the cap), not lowered. So set the same
  cap on both sides: `max_output_tokens: 32000` on the key and `CLAUDE_CODE_MAX_OUTPUT_TOKENS=32000`
  on the client.
- **Sessions.** `ANTHROPIC_CUSTOM_HEADERS` sends `X-Spendgate-Session` on every call; give the agent's
  key `session_defaults` and `session_required: true` (protocol.md section 3).
- **When the money runs out.** A spent budget is `budget_exhausted` (402, Anthropic's
  `billing_error` shape), which the client does not retry: the session stops with the message. A
  key's rate limit is 429, and `kill_switch` and `ledger_unavailable` are 503: the client retries
  those with backoff (429 and 529 for minutes in the recording).
- **Refused, with a message that names the field.** The `safeguards` field of interactive auto
  permission mode (an Anthropic-side classifier review whose billing is not documented; the client
  then falls back to its own classifier requests, billed as ordinary calls, so other permission
  modes, `-p` and the SDK are unaffected), server-side compaction (`compact_*` context edits, which
  run model calls billed in `usage.iterations`), server tools such as web search and web fetch
  (billed per use; the WebSearch and WebFetch tool definitions the client sends are custom tools and
  are accepted, but a request the client makes with a server tool when the model uses one is
  refused; not exercised in the recording),
  documents (PDF pages, billed as text and images the hold cannot bound), and image or document
  sources by URL or file id.

## Switching

Both expose OpenAI-compatible endpoints (spendgate also Anthropic's), so moving a client is
mostly a base URL and key change. Model names, spend history and keys do not carry over: map your
models to catalog ids in `spendgate.yaml` and create new virtual keys.
