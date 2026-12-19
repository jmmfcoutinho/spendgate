# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

**Upgrading from 0.10.0:** no migration. Changes that can be noticed:

- **`/v1/images/generations` and `/v1/images/edits` are no longer a 404.** A request there is now
  checked like any other: with a model no route serves, it gets the same error as on other paths.
  No key can make pictures until you add a `models:` route to a GPT Image model; a key's
  `allowed_models` then applies as usual. Consider `image_defaults` on that route: without it, a
  request that leaves size or quality to the model is held at about 0.89 USD a picture.
- **Gemini image routes.** A `google` route may now point at a Gemini image model; until you add
  one, nothing changes. Clients that send OpenAI's `size` must use Gemini's labels (`1K`, not
  `1024x1024`) and leave `n` and `quality` out. A Vertex AI deployment on such a route stops the
  start: only the Gemini API is served.

### Added

- **Image generation with OpenAI's GPT Image models (issue #202).** `POST /v1/images/generations`
  and `POST /v1/images/edits` (up to 16 reference pictures and a mask) on `openai` deployments.
  Each call is held before it is sent: `n` pictures at the output tokens OpenAI's own cost
  calculator gives for the requested size and quality, plus 25 percent, or at the largest size and
  the dearest quality when the request leaves them to the model (about 0.89 USD a picture on GPT
  Image 2.6); each reference picture and mask at the entry's `max_image_tokens` (1,920 on the
  bundled GPT Image entries, about 0.015 USD), and the prompt and pictures once per picture made,
  as OpenAI bills an edit's input. It is charged from the answer's usage, image tokens
  at their own prices, and at the full hold when the answer carries none. A size the API refuses,
  a quality the model's entry does not price, streaming and partial pictures are refused before
  anything is held or sent.
  `azure_openai` refuses both paths. Picture tokens are counted with the text tokens in the ledger's
  input and output tokens, the `call` log line and `spendgate_tokens_total` (M-55,
  [ADR-0065](docs/adr/0065-image-generation-mode.md)).
- **Image generation with Gemini's image models (issue #202).** The same two paths on a `google`
  route to the Gemini API, for `gemini-3.1-flash-lite-image`, `gemini-3.1-flash-image` and
  `gemini-nano-banana-2.1`: the OpenAI request becomes one `generateContent` call for picture
  output, and the pictures come back as `data[].b64_json` (JPEG) with an OpenAI-shaped `usage`.
  Each call is held at one picture's tokens at the requested `size` (`512`, `1K`, `2K` or `4K`, as
  the model takes them; the largest the entry prices when the size is left to the model) plus room
  for the model's thinking, and that ceiling is sent as `maxOutputTokens`, which Google enforces on
  the whole output: a 1K picture on Flash Lite Image holds about 0.064 USD. Reference pictures are
  held at 1,400 tokens each, from measured bills. It is charged from
  `usageMetadata`, output the answer does not call text at the picture price, and at the full hold
  when usage cannot be read. `n` above 1, `quality`, a mask, streaming and GPT Image fields Gemini
  does not take are refused before anything is held or sent; `aspect_ratio` (Gemini's 14 ratios)
  is passed on. An answer without a picture (stopped at the cap, or for safety) has an empty
  `data` list and is charged its usage. Vertex AI is not served: such a route does not load (M-56,
  [ADR-0066](docs/adr/0066-gemini-image-models.md)).
- **`models.<alias>.image_defaults`** (`size`, `quality` or both): on an image route, a request
  that leaves size or quality to the model (unset or `auto`) is sent with the route's value and
  held at it, not at the largest size and dearest quality; a value the client names is kept. Start
  refuses a value the route's catalog entry could not hold (M-55,
  [ADR-0065](docs/adr/0065-image-generation-mode.md)).
- **Catalog: mode `image`**, meters `image_input_per_mtok` and `image_output_per_mtok`, and
  `limits.image_output` (the calculator's patches and multipliers by quality, or, for Gemini,
  `sizes` and `extra_tokens`, with `output_per_mtok` for text and thinking); `schema.json` and
  [catalog-schema.md](docs/catalog-schema.md) describe them.
- **Bundled prices for GPT Image** (OpenAI's pricing page, read 2026-12-18): `gpt-image-2.6-sunburst`,
  `gpt-image-2.6-flare`, `gpt-image-2.5-sunburst`, `gpt-image-2.5-flare` and their 2026-09-08
  snapshots, and `gpt-image-2` and its 2026-04-21 snapshot (shut down 2027-02-10): text input 5,
  image input 8, image output 30 USD per 1M tokens; with the 10 percent uplift on OpenAI's data
  residency and FedRAMP hosts. Their `max_image_tokens` of 1,920 comes from eleven measured edits
  (OpenAI publishes no input rule for GPT Image): no reference picture billed more than 1,536
  tokens, and a mask billed none.
- **Bundled prices for three Gemini image models** (Google's pricing page, read 2026-12-19):
  `gemini-3.1-flash-lite-image` (0.25 input, 1.50 text and thinking, 30 picture output per 1M
  tokens), `gemini-3.1-flash-image` (0.50, 3, 60) and `gemini-nano-banana-2.1` (1.50, 7.50, 30),
  with Google's tokens per picture by size. The room for thinking and the reference-picture bound
  come from 33 measured calls (`docs/reviews/live-gemini-images-2026-12-19.md`).

### Changed

- **For contributors: assistant markers and assistant commit identities are allowed again.** CI no
  longer rejects commit messages or pull request text that carry an assistant's trailer, session
  link or "generated with" footer, tracked assistant-tool files, or a commit made under an
  assistant's git identity; the three check scripts, their git hooks and the `no-ai-traces` job are
  gone, and the `commit-messages` job is now `pull-request-text` (it still checks the description).
  Nothing changes for anyone running spendgate.

### Security

- Container image: shadow's `login.defs` and `passwd` are upgraded to Debian's fix for
  CVE-2026-150246 (a local privilege escalation through AccountsService and a symlink race in
  shadow-utils, as Trivy describes it), which the pinned `python:3.13-slim` digest predates. The
  image has no AccountsService and no setuid or setgid file, and runs as an unprivileged user; the
  0.10.0 images carry the old version.

## [0.10.0] - 2026-12-11

A feature release for teams that run agents through a LiteLLM proxy. Upgrade if you want Anthropic's
coding agent (the `claude` CLI) or the Claude Agent SDK to run through spendgate, if a LiteLLM proxy
with its response cache sits behind spendgate, or if your agents use Anthropic prompt caching: the
`claude` CLI and the Agent SDK now work through `/v1/messages`, including token counting; LiteLLM
response-cache hits are no longer billed; and 5-minute cache writes on the bundled Anthropic models
are charged at 1.25 times the input price instead of twice it. Two ledger migrations (0006 and 0007)
add columns only. No public issue is known and not fixed.

**Upgrading from 0.9.1:** run `spendgate migrate` (migrations 0006 and 0007 add nullable columns to
`calls`; expand steps, so 0.9.1 keeps running on the migrated schema). Changes that can be noticed:

- **Bundled Anthropic models: 5-minute cache writes cost less.** Every `anthropic/claude-*` entry
  now prices the two cache-write lifetimes apart (`cache_write_5m_per_mtok`,
  `cache_write_1h_per_mtok`). Writes an answer reports as 5-minute writes (the default
  `cache_control: {type: ephemeral}`) are booked at the 5-minute price instead of the 1-hour price,
  37.5% less for those tokens (Sonnet 5.5: 2.50 instead of 4 per million). 1-hour writes, writes an
  answer does not split, writes of answers that report `usage.iterations`, and writes in a LiteLLM
  proxy's OpenAI-shaped streamed answers (whose split LiteLLM may build itself) are booked at the
  1-hour price as before. Holds do not change.
- **Catalog overrides keep working unchanged.** An entry with only `cache_write_per_mtok` charges
  every write at that price, as before. An entry that sets one of the new meters must also set
  `cache_write_per_mtok` at least as high, or the catalog does not load.
- **Config that loaded may now fail to load.** An `anthropic` deployment (or `providers.anthropic`)
  with `auth: sigv4`, or with `auth: bearer_token` and a `base_url` on `api.anthropic.com`, is
  refused at start; both failed at the first call before. An `anthropic.allowed_betas` entry that
  starts with `context-1m-`, `fast-mode-`, `compact-`, `code-execution-`, `skills-` or `mcp-client-`
  is refused at start: those features change the price in ways the catalog cannot price. An empty
  string in `anthropic.allowed_betas` is refused too.
- **Behind a LiteLLM proxy with its response cache, nothing changes until you declare it:** add
  `upstream: litellm` to the `openai` or `anthropic` provider block (or deployment) whose `base_url`
  is your LiteLLM proxy. Its cache hits are then charged nothing instead of the replayed usage. Only
  do this for a LiteLLM proxy you run: such a server can make a call free by sending LiteLLM's
  cache-hit headers (ADR-0063). `upstream: litellm` is refused at start on `api.openai.com`, Azure
  OpenAI hosts and `api.anthropic.com`, and `relay_upstream_headers` takes only names from a fixed
  list of LiteLLM headers (`x-litellm-model-id`, `x-litellm-response-cost` and eight more).
- **`/v1/messages/count_tokens` was a 404 and is now served** for any key that may use the model,
  sent only to Anthropic's own API or to a deployment marked `forward_count_tokens: true` (set it on
  a LiteLLM deployment only if your proxy does not bill counts); elsewhere it is refused and the
  client estimates the count itself. It counts against the key's `rpm` and concurrency, not its
  `tpm`, kill switches apply to it, and each count sent is logged as a `count` line.
- **New fields in reports and logs.** `GET /admin/v1/usage` gains `cache_hits` per row,
  `total_cache_hits`, and the 5-minute and 1-hour cache-write token counts; `spendgate usage` a
  `CACHE_HITS` column; the `call` log line `cache_hit`, `upstream_model_id` and `upstream_cost`. A
  client or log pipeline that checks for exactly the documented fields must accept them.
- **The `claude` CLI asks for `max_tokens: 128000`.** A key with a lower `max_output_tokens` refuses
  such a request (413) as before; set `CLAUDE_CODE_MAX_OUTPUT_TOKENS` on the client to the key's cap.
- `MoneyLedger` (the money port) has a new read-only method, `stopped`; a custom implementation of
  the port must add it.

### Added

- **Anthropic's coding agent (the `claude` CLI) and the Claude Agent SDK through `/v1/messages`.**
  The requests they send (recorded 2026-12-11 with CLI 2.1.341 and claude-agent-sdk 0.2.192) are
  accepted on the first try and charged from usage, cache reads and writes at their own prices:
  `system` messages within the conversation (with a per-turn `output_config.effort`, content empty
  or not), `context_management` edits that only clear input (`clear_tool_uses_20250919`,
  `clear_thinking_20251015`, each field checked), tool definitions with `defer_loading`,
  `eager_input_streaming` and `input_examples`, and `metadata.user_id` as any string of up to 1,024
  characters. The recipe "The `claude` CLI through a LiteLLM proxy" in
  [litellm-comparison.md](docs/litellm-comparison.md) lists the routes, environment and the 14
  betas to allow ([ADR-0062](docs/adr/0062-claude-code-through-the-messages-endpoint.md)).
- **`POST /v1/messages/count_tokens`.** Anthropic does not bill token counting, so spendgate relays
  the count and never holds, charges or records it (M-53). It is sent only to Anthropic's own API or
  to a deployment marked with the new `forward_count_tokens: true`, and refused elsewhere. The key,
  the model, kill switches and disabled scopes, and the key's `rpm` and concurrency apply; an answer
  that is not a count is an error, never a made-up number; each count sent is logged.
- **`auth: bearer_token` for `anthropic` deployments**, which sends the credential as
  `Authorization: Bearer` (never also `x-api-key`), for an Anthropic-compatible proxy such as
  LiteLLM.
- `upstream: direct | litellm` (default `direct`) under `providers.<slug>` and per deployment, for
  `openai` and `anthropic`, for a LiteLLM proxy you run (refused on OpenAI's, Azure OpenAI's and
  Anthropic's own hosts). On `litellm`, a 2xx that carries LiteLLM's `x-litellm-cache-key` and an
  `x-litellm-response-cost` of exactly zero was answered from LiteLLM's response cache without
  calling the provider: it is settled at zero and its hold released, the replayed usage recorded
  but not priced. Before, four identical calls were booked four times while the provider billed
  one. A zero cost alone (LiteLLM's answer for a model it has no price for), a missing or malformed
  header, any other answer, and every `direct` deployment are priced from their usage as before.
  spendgate keeps charging its own price; LiteLLM's stated cost is never charged (M-52, ADR-0063).
- Each call row records `cache_hit`, `upstream_model_id` (`x-litellm-model-id`) and
  `upstream_cost_nano` (LiteLLM's stated cost in USD nano, rounded up), and the `call` log line
  carries them, so the drift between LiteLLM's prices and the catalog is visible. Only clean values
  (1 to 200 printable ASCII characters) are kept (ADR-0063).
- `relay_upstream_headers` (per provider and deployment, default none): LiteLLM headers from a fixed
  list (`x-litellm-model-id`, `x-litellm-response-cost`, `x-litellm-cache-key` and seven more) copied
  onto the client's answer, a stream's from its head. Any other name is refused at start, a value
  that looks like a URL or a credential is dropped, and spendgate's own headers always win
  (ADR-0063).
- Cache writes are charged by the lifetime the answer reports: two optional catalog meters,
  `cache_write_5m_per_mtok` and `cache_write_1h_per_mtok`, price the 5-minute and 1-hour writes that
  Anthropic (`usage.cache_creation`, buffered and streamed) and a LiteLLM proxy
  (`cache_creation_token_details`, buffered answers) report. Writes the answer does not split,
  splits in a way that cannot be read, writes of an answer that reports `usage.iterations`, and
  writes in a LiteLLM proxy's OpenAI-shaped streamed answers are charged at `cache_write_per_mtok`,
  which must be at least both. Long-context multipliers and service tiers apply to the new meters as
  to `cache_write_per_mtok` (M-54, [ADR-0064](docs/adr/0064-cache-write-prices-per-ttl.md)).
- The ledger records each call's 5-minute and 1-hour cache writes (`calls.tokens_cache_write_5m`,
  `tokens_cache_write_1h`, migration 0007), and GET /usage rows and totals sum them beside
  `tokens_cache_write`.

### Changed

- A query string on a data-plane path (`?beta=true`, which the Anthropic SDK's beta client sends) is
  pinned by tests as ignored and never forwarded.
- Refusals on `/v1/messages` now give the reason: a server tool names its type and that it is billed
  per use, a `document` block that PDF pages cannot be held, compaction (`compact_*` edits) that it
  runs extra billed model calls, and an unlisted beta names `anthropic.allowed_betas`.
  `context_management` is no longer refused as a whole; `safeguards` (Anthropic's classifier review
  in the CLI's interactive auto mode) is refused by name.
- `GET /admin/v1/usage` counts LiteLLM response-cache hits in each row (`cache_hits`) and in the
  result (`total_cache_hits`); `spendgate usage` shows them as `CACHE_HITS`; `GET
  /admin/v1/calls/{request_id}` shows each attempt's `cache_hit`, `upstream_model_id` and
  `upstream_cost_nano` (null on rows written before this release) (ADR-0063).
- The bundled `anthropic/claude-*` entries price 5-minute writes at 1.25 times the input price and
  1-hour writes at twice it, as their notes record from Anthropic's pricing page; a 5-minute write
  was booked at the 1-hour price, 60% above its bill (reported by a user). `cache_write_per_mtok`
  keeps the 1-hour price. Bedrock entries keep one price.
- A `ttl: 1h` cache mark, on chat and on `/v1/messages`, is also accepted where the route's entry
  has `cache_write_1h_per_mtok`, even below twice the input price (an operator's contract price);
  an entry with neither that nor a `cache_write_per_mtok` of at least twice the input price still
  refuses it before the hold. The refusal message now names both meters (M-54).

## [0.9.1] - 2026-12-09

A security release that also makes agent apps on LiteLLM work unchanged. Upgrade if an `openai`
deployment points at a LiteLLM proxy or another OpenAI-compatible server rather than OpenAI's own
hosts: the cache writes such a server reports could be booked below their bill, and if you route
`/v1/messages` through your own `anthropic/...` catalog entries priced for 5-minute cache writes, a
1-hour cache write could be too (see Security). Other setups were not found affected. Chat
completions now accept what an agent app on the LiteLLM SDK sends in a tool loop (thinking history,
Gemini 3 thought signatures), prompt caching where the route prices cache writes, `thinking`
`between_tools` and a few more fields (see Added); they now check `thinking` and `reasoning_effort`
values (see Changed). Read the note below before upgrading. No public issue is open. Two limits
stay, both in ADR-0060: on an entry without `cache_write_per_mtok` the hold can be below the bill
(now warned about at start), and a usage shape that LiteLLM 1.60.0 streams build would book reads
low, though such streams are charged their hold as far as LiteLLM's source shows.

**Upgrading from 0.9.0:** no ledger migration. Changes that can be noticed:

- **Cache writes on an entry without a write price can cost the hold, behind an OpenAI-compatible
  server.** On an `openai` deployment whose `base_url` is not OpenAI's own host (a LiteLLM proxy or
  another compatible server), a call whose answer reports cache writes, on a catalog entry without
  `cache_write_per_mtok`, now costs the larger of its hold and its usage. Most likely affected: an
  `openai/...` override for an Anthropic model behind a LiteLLM proxy. Add `cache_write_per_mtok` to
  such an entry, at the 1-hour price (twice the input price for the current Anthropic models; the
  bundled `anthropic/...` entries have it), and its writes are booked at that price instead. A server
  that bills writes at the input price can have `cache_write_per_mtok` at the input price. Calls
  whose answers report no writes are unchanged, and on OpenAI's own hosts, Azure OpenAI and the other
  providers an entry without a write price still books writes at its input price
  ([ADR-0060](docs/adr/0060-cache-writes-wherever-they-are-reported.md)). `check-config`, `serve`
  and library mode now warn about each such route whose entry has no `cache_write_per_mtok`: the
  hold can be about half the bill for a long prompt written for 1 hour.
- **Behind an OpenAI-compatible server, an answer whose input total is below its parts costs at
  least the hold.** On the same deployments, usage that counts more cached and written tokens than
  its input total (`prompt_tokens` or `input_tokens`) left the plain input unbooked; such a call now
  costs the larger of its hold and its usage. A LiteLLM answer that names writes at the top and has
  `text_tokens` is booked at least at that plain input. Answers whose counts fit are unchanged, and
  so are OpenAI's own hosts and Azure OpenAI.
- **`thinking` on chat.** A chat completion whose `thinking.display` is not `summarized`, `omitted`,
  `updates` or null is now refused, where 0.9.0 forwarded any string; a null `display`, which 0.9.0
  refused, is now accepted. `thinking.type` `between_tools` is accepted, and a `thinking` field the
  type does not take in Anthropic's reference is refused.
- **`reasoning_effort` on chat.** It must now be one of `none`, `minimal`, `low`, `medium`, `high`,
  `xhigh` and `max`. An object or any other value, which 0.9.0 forwarded unchecked, is refused
  `invalid_request` (`param` `reasoning_effort`) before the hold. Send one of those strings.
- **Prompt caching on chat.** An app that marks blocks with `cache_control` on
  `/v1/chat/completions` is served only on a route whose catalog entry prices
  `cache_write_per_mtok`; on any other route the call is refused before the hold, as in 0.9.0. To
  serve it, add the price to the route's entry. A mark with `ttl: 1h` is served only where that
  price is at least twice the input price, what a one-hour write is billed; elsewhere it is refused
  before the hold. Routes without cache marks are unchanged.
- **Holds for agent loops** that send LiteLLM's thinking history back are larger: those fields are
  held at their bytes. Charges are unchanged.

### Security

- A 1-hour cache write on `/v1/messages` is no longer held and booked below its bill. Anthropic bills
  it at twice the input price; an operator's `anthropic/...` catalog entry with the 5-minute write
  price (1.25 times) priced it below that. A `ttl: 1h` cache mark is now accepted only where the
  entry's `cache_write_per_mtok` is at least twice its input price, and refused before the hold
  elsewhere. The bundled Anthropic entries store the 1-hour price and are unchanged (M-51,
  [ADR-0061](docs/adr/0061-message-history-and-prompt-caching-on-chat.md)).
- Cache writes reported by a LiteLLM proxy are booked at their price. Behind an `openai` deployment
  that points at a LiteLLM proxy, the cache writes it reported for an Anthropic model were booked at
  the plain input price, or not at all, while Anthropic bills them at 1.25 times the input price (5
  minutes) or twice (1 hour); a budget could be passed by the difference. The reader took writes only
  from `prompt_tokens_details.cache_write_tokens`, which LiteLLM sends from 1.95.0 on; earlier
  versions report them as `cache_creation_tokens` or only as the top-level
  `cache_creation_input_tokens`, which 1.72.0 and 1.76.0 also leave out of `prompt_tokens` (read in
  LiteLLM's source). The reader now takes the largest count any of these fields gives, and books it at
  the entry's write price; behind an OpenAI-compatible server, an entry without one charges at least
  the hold, and so does usage that counts less input than its reads and writes (M-50, [ADR-0060](docs/adr/0060-cache-writes-wherever-they-are-reported.md)). Callers
  cannot add `cache_control` through spendgate, but a LiteLLM proxy can cache prompts on its own.
  Until upgraded, give every `openai/...` override for an Anthropic model `cache_write_per_mtok` and
  run LiteLLM 1.95.0 or later, or turn its prompt caching off.

### Added

- `/v1/chat/completions` accepts what an agent app on the LiteLLM SDK sends when it appends the
  model's answer to its history: on `assistant` messages, `reasoning_content`, `thinking_blocks` and
  `provider_specific_fields` (`citations` null, `thinking_blocks`, `refusal`, `reasoning_content`),
  and on tool calls Gemini 3's `provider_specific_fields.thought_signature`. 0.9.0 refused the second
  turn of every such tool loop. Each field is checked to its documented shape; any other key
  (`server_tool_calls`, `web_search_results`, `container`, ...) is refused naming its full path. The
  hold counts each of these strings at no less than its bytes, so the thinking a signature stands
  for is covered (M-42, [ADR-0061](docs/adr/0061-message-history-and-prompt-caching-on-chat.md)).
- `cache_control` (`{type: ephemeral}`, optional `ttl` `5m` or `1h`) on chat content parts, messages
  and tool definitions, where the route's catalog entry prices `cache_write_per_mtok`; elsewhere it
  is refused before the hold, naming the mark. A `ttl: 1h` mark also needs that price to be at least
  twice the input price, what Anthropic bills a one-hour write. The hold prices the whole prompt at the cache write
  price, so a prompt written to the cache in full stays within it. Top-level `cache_control` stays
  refused (M-51, [ADR-0061](docs/adr/0061-message-history-and-prompt-caching-on-chat.md)).
- Chat also accepts `top_k` (a positive integer), `prompt_cache_key` and `safety_identifier`
  (strings of 1 to 256 characters), `output_config` with only `effort`, an `image_url` given as the
  URL string (same inline-image rule) and `image_url.format` of a priced image type (`image/png`,
  `image/jpeg`, `image/webp`, `image/gif`), all of which 0.9.0 refused
  ([ADR-0061](docs/adr/0061-message-history-and-prompt-caching-on-chat.md)).

### Changed

- `thinking` on `/v1/chat/completions` accepts `type` `between_tools`, Claude Sonnet 5.5's lowest
  thinking setting (it rejects `disabled`), which 0.9.0 refused. Each type now takes only the fields
  Anthropic's Messages API reference gives it: `budget_tokens` only with `enabled`, `display` only
  with `enabled` or `adaptive`, and nothing else with `disabled` or `between_tools`. The provider
  refuses those combinations, so they are refused before the hold, where 0.9.0 could forward them
  and pay for the rejection (M-48, [ADR-0058](docs/adr/0058-thinking-on-chat-completions.md)).
- `thinking.display` on `/v1/chat/completions` must be `summarized`, `omitted`, `updates` or null,
  the values in Anthropic's Messages API reference (`updates` is a beta: the server behind spendgate
  must send its header); any other value is refused `invalid_request` (`param` `thinking.display`)
  before the hold. 0.9.0 forwarded any string, which could not change the price but was not checked
  (M-48, [ADR-0058](docs/adr/0058-thinking-on-chat-completions.md),
  [ADR-0061](docs/adr/0061-message-history-and-prompt-caching-on-chat.md)).
- `reasoning_effort` on `/v1/chat/completions` must be one of `none`, `minimal`, `low`, `medium`,
  `high`, `xhigh` and `max`; 0.9.0 passed any value through, an object included. Anything else is
  now refused before the hold
  ([ADR-0061](docs/adr/0061-message-history-and-prompt-caching-on-chat.md)).

### Fixed

- A refused field inside a chat tool call's `function` is now named by its full path
  (`messages[2].tool_calls[0].function.strict`); 0.9.0 named it by its bare key, as if it were a
  top-level field.

## [0.9.0] - 2026-12-09

A feature release. Upgrade if your apps name models the way LiteLLM does
(`anthropic/claude-sonnet-5-5`) or send `thinking` on chat completions to an OpenAI-compatible
server such as a LiteLLM proxy. Nothing else changes. No public issue is known and not fixed.

**Upgrading from 0.8.0:** no ledger migration. Nothing that worked stops working. Every route key
that was valid stays valid. A request with a route key containing `/`, or with `thinking` on chat to
an OpenAI-compatible server, used to be refused and is now served. `thinking` is still refused on
OpenAI's own hosts and on Azure OpenAI, as it was.

### Added

- A route key may contain `/`, so an app that names models the LiteLLM way
  (`anthropic/claude-sonnet-5-5`, `gemini/gemini-3.1-pro-preview`) can send those names to a LiteLLM
  proxy or another OpenAI-compatible server behind spendgate. Until now every such call was refused
  `model_not_allowed`. Each name still needs its route and a priced catalog entry (an `openai/...`
  override for a model behind the proxy); a name without a route is refused before anything is held
  or sent, as before. A route key that is the catalog id of another route is refused at start, so
  one name never means two prices. A key allow list glob such as `anthropic/*` also matches such a
  route; budget filters still match the catalog id. How to set it up:
  [litellm-comparison.md](docs/litellm-comparison.md#model-names-as-a-litellm-app-sends-them) (#188,
  [ADR-0057](docs/adr/0057-route-keys-with-slashes.md)).
- A kill switch by model stops a route whether it names the route's catalog id or the route key a
  client sends: a switch on `anthropic/claude-sonnet-5-5` stops the route of that name even when it is
  priced as `openai/anthropic/claude-sonnet-5-5`. It is checked in the hold and at each beat of a call
  in flight (M-49, [ADR-0059](docs/adr/0059-a-model-switch-stops-every-name-of-the-model.md)).
- `thinking` (`type`, `budget_tokens`, `display`) is accepted on `/v1/chat/completions` to an
  OpenAI-compatible server and forwarded as sent, so a LiteLLM app that asks Claude to think is no
  longer refused `invalid_request`. The hold is unchanged: thinking tokens are output tokens inside
  the one output ceiling that is held and forwarded, and `budget_tokens` must be below that ceiling or
  the call is refused before the hold. It is refused by `azure_openai` and on OpenAI's own hosts,
  which do not take the field, before anything is sent (#189, M-48,
  [ADR-0058](docs/adr/0058-thinking-on-chat-completions.md)).

## [0.8.0] - 2026-12-06

**Upgrading from 0.7.3:** one ledger migration, 0005 (additive: a `key_retired_secrets` table,
marked compatible, so 0.7.3 keeps running on the migrated schema). On SQLite it runs at start; on
Postgres run `spendgate migrate` first (or `serve --migrate`, or set `ledger.auto_migrate: true`),
or 0.8.0 refuses to start with the schema behind. Two defaults change, and both can be noticed:

- **JSON request bodies over 1 MiB are refused by default.** The default of
  `server.max_json_body_bytes` is now 1 MiB (1048576 bytes); it was 4 MiB (see Changed). A larger
  JSON body gets HTTP 413 with error code `request_too_large` and `details.max_body_bytes: 1048576`,
  before the body is read when its `Content-Length` says so, and once the read passes 1 MiB
  otherwise; nothing is held or sent upstream. Most likely affected: agent and chat clients with long
  histories (200,000 tokens is about 0.8 to 1 MB of JSON), inline images over about 750 KB (a
  base64 data URL is a third larger than the image), long documents pasted into one request, and
  large embedding batches. To keep the old cap, set `server.max_json_body_bytes: 4194304` (4 MiB),
  or any larger value. Transcription uploads keep their own cap, `server.max_body_bytes` (25 MiB).
- **Rotating a virtual key keeps the key and stops the old secret at once.** `spendgate keys
  rotate` and `POST /admin/v1/keys/{key_id}/rotate` now give the key a new secret and keep its id;
  scripts that read a new key id from the answer should keep using the old one. The old secret
  stops at once unless you pass a grace (`--grace-seconds`, `grace_seconds`); it used to keep
  working for one hour, so pass `--grace-seconds 3600` to keep that overlap. Rotating a key again
  is always allowed. Keys rotated before the upgrade keep working until their expiry, and a key
  kill switch on them still stops their replacement. Admin keys are unchanged.

### Changed

- The default JSON request body cap, `server.max_json_body_bytes`, is 1 MiB, down from 4 MiB, as
  [ADR-0055](docs/adr/0055-json-body-cap-and-gate-charge.md) decided for this release. A JSON body
  is parsed and rendered on the one event loop and takes up to about 50 times its size in memory
  before it is sent: at the default cap a maximum-size body now weighs 56 MiB in the request memory
  gate (224 MiB at 4 MiB), so about six fit in a process at once instead of one, and the worst
  bodies measured hold the event loop for about half a second instead of about two. The setting
  still raises the cap, with no other upper bound. Money is unchanged: a refused body is never
  sent and holds nothing, and admitted calls are held and charged as before (T-DOS-03).
- **Breaking: a virtual key rotates in place** ([ADR-0056](docs/adr/0056-key-rotation-in-place.md)).
  `spendgate keys rotate` and `POST /admin/v1/keys/{key_id}/rotate` give the key a new secret and
  keep its id, name, scope, limits, allowed models, counters, expiry and history; the answer names
  the same key id with the new secret. The old secret now stops at once unless a grace is given
  (`--grace-seconds`, `grace_seconds`, at most seven days, never past the key's expiry); it was one
  hour. Rotating again is always allowed: a secret still in its grace keeps its deadline, and a
  rotation without a grace ends every older secret of the key at once. Revoke, expiry and a key
  kill switch apply to every secret. One `key.rotate` audit row, no `key.create`. Admin keys
  (`spendgate admin-keys rotate`) are unchanged. Migration 0005 adds the `key_retired_secrets`
  table (hashes only). Tests: `tests/contract/test_key_rotation_in_place.py`.

## [0.7.3] - 2026-12-06

**Upgrading from 0.7.2:** no migration and no config change is needed. Things that can be noticed:

- Calls to Amazon Ergo 1.0 on Bedrock and to `gpt-5.6-sol` on Azure OpenAI and on the OpenAI API
  were refused as `model_not_priced`; they are now admitted and charged at the prices below (see
  Added). Budgets that route those models start spending.
- The container images no longer carry setuid or setgid files, so `su`, `passwd` and the like do
  nothing inside them (see Security). The gateway itself never used them.
- For contributors: the Docker tests run only with `make test-docker` (or `pytest -m docker`), and
  that target fails instead of skipping when Docker is missing (see Changed).

### Added

- **Bundled prices:** Amazon Ergo 1.0 on Bedrock, `bedrock/global.amazon.ergo-1.0` (1 / 0.03 / 1.25 /
  3 per million input, cached input, cache write and output tokens) and `bedrock/us.amazon.ergo-1.0`
  (1.1 / 0.033 / 1.375 / 3.3), in force from 2026-12-01. Calls to it were refused before
  (`model_not_priced`). AWS's Price List gives this model only bedrock-mantle prices, while its model
  card serves it on bedrock-runtime at the same prices; the Bedrock importer now reads those rows
  for a model its table marks so (`mantle_prices` in `scripts/bedrock_models.yaml`), so the price
  watch keeps these entries up to date. Every other model still reads only its bedrock-runtime rows.
- **Bundled prices:** `gpt-5.6-sol` on Azure OpenAI, `azure_openai/global.gpt-5.6-sol` (4 / 0.4 / 5
  / 20 per million input, cached input, cache write and output tokens) and
  `azure_openai/datazone.gpt-5.6-sol` (4.4 / 0.44 / 5.5 / 22 in the US and EU Data Zone Regions,
  4.8 / 0.48 / 6 / 24 in the Asia Pacific ones, 4.4 / 0.44 / 5.5 / 24 in southeastasia), with
  Azure's long-context prices over 272,000 input tokens, in force from 2026-12-01, as the Azure
  Retail Prices API lists them. The Azure importer left this model out while OpenAI's own price for
  it was promotional (until 2026-11-30); that period is over, so it is imported like the other
  GPT-5.6 models. Calls to it were refused before (`model_not_priced`). Regional Standard and the US
  Government Regions stay unpriced: Azure lists no long-context or cache-write price there.
- **Bundled prices:** `openai/gpt-5.6-sol` on the OpenAI API (5 / 0.5 / 6.25 / 30 per million
  input, cached input, cache write and output tokens; 10 / 1 / 12.5 / 45 over 272,000 input tokens),
  with the Fast, Priority and Flex tiers and the 10% data residency and FedRAMP uplift like the other
  GPT-5.6 models, in force from 2026-12-01, the day after OpenAI's promotional price ended. Calls to
  it were refused before (`model_not_priced`).

### Changed

- The Docker tests (`pytest -m docker`) used fixed names (the Compose projects `sg-perim` and
  `sg-guide`, the image tags `spendgate:core` and `spendgate:full`), so a run could replace your own
  image of that tag or remove a Compose project of that name. Each run now names and labels its own
  containers, networks, volumes and image tags, and removes only what it created; your own Docker
  objects are never touched. The README and guide tests use only the loopback servers they started.
  The local guide's Compose step, like the perimeter tests, now runs only with `-m docker`, so
  `make test` starts no container. Tests only; the package and the documented commands are unchanged.

### Fixed

- The price importers no longer read an empty or cut-short price file as "no prices". A Bedrock
  Region file without products, an Azure price list without any Azure OpenAI price and a Vertex
  snapshot without SKUs were read as a provider that had dropped those prices, so the price watch
  would have proposed removing them (for Azure, every entry). Each is now refused with an error
  naming the file, exit code 2 and no change to the catalog. The LiteLLM cross-check likewise
  refuses a file that lists no model of our providers, which it used to pass with nothing compared.
  Maintainer scripts only: the proxy fetches no prices at runtime.
- Documentation: `spendgate status` and `GET /admin/v1/status` show no deployment state (circuit
  breaker or cooldown), and the operations guide now says so and what to watch instead. The admin
  OpenAPI says that a usage `tag` filter without `=` is refused with `param` `by`. No behaviour
  changes; a test holds that `param` and the transcription `language` format to the code.
- A transcription `language` that is refused now says what is accepted (two or three lower-case
  letters) instead of "an ISO 639-1 code", which three-letter codes are not.

### Security

- Container image: no file keeps a setuid or setgid bit (`su`, `mount`, `passwd` and the other
  setuid tools of the base image), and the venv's lock file is no longer world-writable, so
  nothing in the image can raise a process's privileges or be changed by another user (T-CTR-03).
- Release build: the Dockerfile frontend (`# syntax=`), and the QEMU (`tonistiigi/binfmt`) and
  BuildKit (`moby/buildkit`) images the release job runs to build the arm64 image, are pinned by
  digest instead of floating tags, and the QEMU image is pulled fresh rather than restored from the
  Actions cache. A test fails on any of them left unpinned (T-SUP-01).

## [0.7.2] - 2026-12-05

**Upgrading from 0.7.1:** no migration and no config change is needed. Things that can be noticed:

- From 2026-12-15, a call to `gemini-4-argon` on the Gemini API is refused as past its deprecation
  date (see Fixed). Route `gemini-4-carbon` instead; Google serves `gemini-4-argon` requests with it
  from that day, at the same price. Vertex AI routes are not affected.
- Bedrock `global.openai.gpt-5.6-sol` and `us.openai.gpt-5.6-sol` calls cost more from 2026-12-01,
  as AWS now bills them (see Changed). Budgets sized on the old price run out sooner.

### Changed

- **Bundled prices (#168, price watch of 2026-12-05):** AWS's new prices for
  `bedrock/global.openai.gpt-5.6-sol` (5 / 0.5 / 6.25 / 30 per million input, cached input, cache
  write and output tokens; was 4 / 0.4 / 5 / 20) and `bedrock/us.openai.gpt-5.6-sol` (5.5 / 0.55 /
  6.875 / 33; was 4.4 / 0.44 / 5.5 / 22), in force from 2026-12-01, as the AWS Price List gives
  them. The older prices are kept with their dates. The other changed entries only have a new
  `checked_on` date.

### Fixed

- Google `gemini-4-argon` on the Gemini API is refused from 2026-12-15, the shutdown date on Google's
  deprecations page (read 2026-12-05); from that day Google routes its requests to `gemini-4-carbon`,
  at the same price, so route `gemini-4-carbon` instead. Before this the bundled catalog carried no
  date and would have charged calls that Google then served with another model. On Vertex AI it stays
  priced: Google's Vertex model page gives "October 13, 2027 or later".

## [0.7.1] - 2026-12-04

**Upgrading from 0.7.0:** no migration and no config change is needed. Things that can be noticed:

- Several large JSON bodies at once can now get 429 `rate_limited`. The request memory gate charges
  a JSON byte 56 times (see Changed), so at the 4 MiB cap one maximum-size body fits per process at
  a time, where three did; per key, a body over about 1.7 MiB is admitted only when that key has
  nothing else in flight. Have clients retry on 429, or run more replicas. The cap stays 4 MiB;
  0.8.0 lowers the default to 1 MiB ([ADR-0055](docs/adr/0055-json-body-cap-and-gate-charge.md)); to
  keep 4 MiB then, set `server.max_json_body_bytes: 4194304`.
- A Bedrock role without access to the model, or a Google `PERMISSION_DENIED` that is not about a
  key, project or billing, no longer opens the circuit breaker: each call fails with 502
  `upstream_unavailable` and traffic stays on that deployment (see Fixed, #147). Fix the access, or
  alert on `upstream_unavailable`.
- If the ledger can go silent (a paused or stalled Postgres), size the orchestrator's grace period
  for the stop's new bound: the `preStop` wait plus `server.graceful_shutdown_seconds` plus 60 s
  (100 s with the defaults and a 10 s `preStop`; it was 75 s and did not cover this case). With a
  ledger that answers or refuses, the bundled Compose file's 50 s is still enough.
- With a catalog override file, once a release carries a price change written by the importers (see
  Fixed, #172):
  - An override entry with the same `id`, `effective_from` and `regions` as a bundled entry the
    importers have since narrowed to fewer Regions no longer replaces it, and the catalog fails to
    load (`catalog documents overlap: ... lists region ... in two entries`): `check-config`, `serve`
    and library mode refuse it. Run `spendgate check-config` after upgrading; give the override the
    bundled entry's new `regions`, or its own `effective_from`.
  - When an id moves between one price for every Region and one price per Region, the importers now
    write Region-scoped copies of the old Region-less price and of the new one. A Region-scoped
    bundled entry prices its Region instead of a Region-less override, whatever the dates and
    without a warning ([catalog-how-to.md](docs/catalog-how-to.md), sections 3 and 8), so those
    Regions take the bundled price from that release on. Give your override the same `regions` to
    keep your price there.

### Added

- **A region-less catalog override that a bundled Region-scoped entry outranks is warned about.** A
  bundled entry scoped to a Region prices deployments in that Region instead of your region-less
  override of the same id, whatever the dates. `check-config`, `serve` and library mode now print
  one warning line, for Regions your deployments use, naming each such override, the bundled entry
  and those Regions while that applies today or later, and how to keep your price there (an override
  entry with the same `regions`; for an `openai/*` id, the `spendgate catalog draft` command with
  OpenAI's multiplier). Regions your own files already list, deployments without a Region and Vertex
  AI deployments are not named.

- **Refused admin requests are logged.** An admin API request refused with 401 (a missing, malformed
  or unknown admin key, a data-plane key, or a key revoked while the request ran) or 403 (the key
  lacks the operation's scope, or the operation's own rule refuses it) now writes one
  `admin_refused` WARNING line on the `spendgate.call` logger, and so does a refused `/metrics` on a
  shared port. The line names the reason, the method, the route template (never the raw path), the
  client's TCP peer address, and for a 401 the public prefix of a key-shaped token, for a 403 the
  key id when it can be read; never a token or secret. At most 10 lines a minute are written per
  status and reason; the rest are counted, and the next refused admin request after that minute
  writes the count as one `admin_refused_suppressed` line. Before, such a request left no trace at
  all. Logging only: nothing is refused, held or charged differently (T-LOG-06).
### Changed

- `spendgate serve` reads the client address from the connection, never from proxy headers:
  uvicorn no longer replaces it with `X-Forwarded-For` or the scheme with `X-Forwarded-Proto` when
  the peer is on loopback. The address appears only in the refused-admin-request lines above; calls,
  routing and money are unaffected.
- The request memory gate charges each JSON body byte 56 times instead of 32. The deeply nested
  shapes of the peak-memory tests take up to about 50 times their size before they are sent, so a
  burst the gate admitted at 32 could use more memory than it allowed for. The gate's default memory
  stays 384 MiB. At the 4 MiB JSON cap one maximum-size body (224 MiB) fits at a time, where three
  did; other requests that do not fit meanwhile get 429 `rate_limited`. Per key, a body over about
  1.7 MiB (a quarter of the gate, 96 MiB, divided by 56; it was about 3 MiB) is admitted only when
  that key has nothing else in flight. The gate grows with `max_json_body_bytes` above about 6.8 MiB
  instead of 12 MiB ([Request size and memory](docs/operations.md#request-size-and-memory)). No
  effect on money (ADR-0055,
  `test_t_dos_07_the_gate_charges_a_json_byte_at_least_the_peak_of_the_bodies_named_here`).

### Fixed

- The daily price watch no longer deletes a price when a provider changes it (#172). The Azure,
  Bedrock and Vertex importers wrote their block from the provider's current list only, so the
  entry with the old price and its `effective_from` disappeared: the `price_id` of past calls named
  an entry the catalog no longer had, and a lookup before the new date found no price
  (`model_not_priced`), as the proposed Bedrock `gpt-5.6-sol` change of 2026-12-04 showed. Now
  every Region keeps its old price up to the date of its new one, also when an id moves between
  one entry without `regions` and one entry per Region: a new price is a new entry with the
  provider's date, or the day after the bundled one when the provider dates it on or before that
  day, so a bundled price is never rewritten; the bundled entry stays, listing only the Regions it
  is kept for; and where an entry without `regions` and Region-scoped ones meet, a Region-scoped
  copy with the same `<id>@<date>` carries the price for its Region. An unchanged price keeps its
  date, compared Region by Region. The one price that cannot be kept is that of a Region no entry
  prices any more (a Region no longer sold, or any Region not listed once an id has only
  Region-scoped entries): an entry has no end date, so keeping it would go on charging the old
  price there. The watch's pull request lists those price ids under "older prices dropped", and an
  id whose older entries all stay under "new price" rather than "changed". `--check` now ignores
  every `checked_on`. No price changes. Maintainer scripts only: the proxy fetches no prices at
  runtime.
- **SIGTERM during `spendgate admin-keys rotate` no longer leaves an empty secrets file or loses
  the new secret.** The command had no SIGTERM handler, so a SIGTERM killed it at once: before the
  ledger change it left the empty `--secrets-file`, which refused the next run into the same path;
  after it, the old key was replaced (with the default `--grace-seconds 0`, revoked) and the new
  key's secret was neither written nor printed, with no message. SIGTERM now acts as Ctrl-C, which
  now also waits for the secret: before the new key is being made it ends the command, removes the
  empty file and changes nothing; once the key is being made it is only noted until the secret is
  written or printed, then the command exits 5 naming the new key and where its secret went, as
  `migrate --bootstrap` does (#170, T-ADM-08). If it happened to you: `spendgate admin-keys list
  --local`, then rotate the new key into a new path and delete the empty file.
- **A signal no longer loses the secret of a key made by `spendgate keys create` or `keys rotate`.**
  SIGTERM killed the command at once, and Ctrl-C ended it with exit 0 and no output, also when the
  admin API had already made the key: its secret, shown only in that answer, was never printed.
  Both now act alike: before the request they end the command with exit 5 and change nothing; once
  it is sent they wait until the answer, secret included, is printed, then exit 5 naming the new
  key. If it happened to you: `spendgate keys list`, revoke or rotate the key whose secret you did
  not get (#170, T-LOG-04).
- **A key created or rotated is never refused for a second by a lookup that overlapped it.** A
  gateway remembers for up to 1 s that a key prefix is unknown. A lookup of the new key's prefix
  that read the ledger before a create through the same process committed could store that "not
  found" after the create, and a rotation cleared the remembered prefixes before its write rather
  than after it. The new key would then be refused with 401 by that process for up to 1 s. Now a
  create or rotation counts as a change once the ledger call returns, as a revoke does. No caller in
  0.7.0 could present a new key that early, so this was not seen in use. Refusals only: nothing is
  charged or admitted differently (#171, T-ADM-23).
- Repeated Bedrock 401 or 403 answers raised the gateway's memory and it did not come back: each
  credential replacement (at most one per 30 s) resolved the AWS chain in a new botocore session,
  which parsed botocore's service and endpoint files again for the STS client of an assumed role or
  a web identity. Over 300 replacements in a test process, resident memory grew by about 108 MB;
  it now grows by about 4 MB. The sessions of one adapter now share botocore's data loader; each
  replacement still reads the config files again and asks the chain from nothing, so no credentials
  botocore resolved before come back. No effect on money (#175).
- Azure Speech signed in through Entra ID kept sending a token that Azure rejected with 403, so
  every transcription failed until the token expired by itself (up to about an hour). The Speech
  service answers a request without a valid token with 403 or 401, and only a 401 had the token
  replaced. A 403 now has it replaced too, in the background and at most once per 30 seconds, as a
  401 does; a 403 for an identity without its role therefore asks Entra once every 30 seconds while
  it lasts. Rejected calls stay free (#159, T-IDN-01).
- A compressed provider answer was expanded before the 64 MiB response cap and the stream limits
  saw it: httpx expands each chunk it reads in one go, so about 100 KB of gzip took 100 MiB, and a
  60 MiB answer that the cap accepted peaked at about 180 MiB. The answer is now read as it arrives
  and expanded at most 64 KiB at a time, so the cap and the stream limits count the expanded bytes
  and stop before the rest is expanded: the 60 MiB answer now peaks at about 65 MiB, and a gzip bomb
  ends as `response_too_large` (buffered) or `stream_limit_exceeded` (streamed). A buffered answer
  is also no longer copied once read. Requests to providers now say `Accept-Encoding: identity`
  (they named no coding before, so nothing changes for a provider that did not compress). An answer
  compressed anyway is read with one content coding at most, `gzip` or `deflate`, and nothing of the
  body is read after its compressed stream ends. Any other coding, or more than one, is now
  `decoding_error`, charged as an answer that was sent (M-13); that includes codings httpx used to
  ignore and pass through, such as `none` or `utf-8` (#155, T-PROV-04).
- A stop (`serve` after `SIGTERM`, or `aclose()` and `close()` in library mode) waited without end
  for a settle in flight, or for the settle of a stream still open, when the ledger was alive but
  did not answer: the process did not exit until the ledger answered or the orchestrator killed it,
  and a library caller had no limit at all. That wait now ends after the hold's deadline (10 s), as
  the last round after it already did, so `serve` stops within `server.graceful_shutdown_seconds`
  plus 60 s whatever the ledger does. A settle cut off there is tried once more in the last round;
  if the ledger stays silent, its hold stays pending and the sweeper charges it in full after its
  lease, as after a kill; usage above the hold is then not booked, and the stop logs `a charge above
  its hold was not booked, the pipeline stopped before the ledger took it` with the request id and
  the amount. A settle the ledger did take before the cut is not booked twice. Closing a SQLite
  ledger now waits for the one try that holds its connection, up to the busy timeout, and no longer
  for each try queued behind it (#169, ADR-0047, T-LED-09).
- With `ledger.backend.auth` kind `rds_iam`, repeated failed database logins raised the gateway's
  memory and it did not come back: after a failed login (at most once per 30 s) the next token was
  signed by a new botocore session and RDS client, which parsed botocore's service and endpoint
  files again (the RDS model, and STS for an assumed role or a web identity). Over 300 such
  replacements in a test process, resident memory grew by about 120 to 180 MB; it now grows by about
  8 MB. The sessions share botocore's data loader; each replacement still reads the config files
  again and resolves the credentials from nothing. No effect on money.
- `spendgate catalog import --from-litellm` checked its 32 MiB size cap only after httpx had
  expanded each compressed chunk of the download whole, so a small gzip body could take far more
  memory than the cap before it was refused. The download now asks for gzip only and expands it at
  most 64 KiB at a time, the cap counts the expanded bytes as they come, and reading stops at the
  cap. Any other content coding, or a gzip stream cut short, is refused as a failed download (exit
  5). No effect on money.
- A wrong ElevenLabs key now opens the deployment's circuit breaker again, and traffic moves to the
  next deployment. The API answers it with the generic code `unauthorized` and the reason only in
  the legacy `status` (`invalid_api_key`), which was not read, so each call failed with `502
  upstream_unavailable` and the breaker stayed closed. Such an answer is now free on any status, as
  the other wrong-key answers are (M-28): on a 401 nothing changes, while on another status (a 403
  with `unauthorized` and `invalid_api_key` or `missing_permissions`) it was charged the hold (#147,
  ADR-0048).
- The provider error codes that open a deployment's circuit breaker are now each confirmed by the
  provider's documentation, its SDK or a live answer, with the source in ADR-0033; most had been
  written from memory (#147). No longer counted, because a caller's request can cause them or no
  source shows them: Bedrock `AccessDeniedException` (streaming is a separate IAM action), Azure
  `PermissionDenied` and `AuthenticationTypeDisabled` (both documented as 401s, which still count)
  and OpenAI's codes on Azure, OpenAI `unsupported_country_region_territory`, and a Google
  `PERMISSION_DENIED` whose reason is not about a key, token, identity, project or billing. Azure
  `DeploymentNotFound` counts only where the request path names the deployment (the classic chat,
  embeddings and audio paths); on the classic Responses path and every v1 path the deployment is
  named in the body and the caller picks the endpoint, so it no longer counts there. Now counted: a
  Google 402 (prepaid credit used up), Bedrock `InvalidClientTokenId`, `IncompleteSignature`,
  `OptInRequired`, `MPAgreementBeingCreated` and `FTUFormNotFilled`. A misconfiguration behind a
  code no longer counted (a Bedrock role without access to the model) fails each call with `502
  upstream_unavailable` and does not move traffic to the next deployment. What these answers cost is
  unchanged, except Bedrock `OptInRequired`, now free like the other account errors (M-28). A 401,
  408, 5xx or connection failure counts as before.

### Security

- Container image: OpenSSL (`libssl3t64`, `openssl`, `openssl-provider-legacy`) is upgraded to
  Debian's fix for CVE-2026-107494 and CVE-2026-124709 (denial of service in QUIC), which the pinned
  `python:3.13-slim` digest predates. SpendGate does not use QUIC; the 0.7.0 images carry the old
  version.

## [0.7.0] - 2026-12-03

A security release. Everyone should upgrade, after the steps in the upgrade note below. Known issues
that are not fixed here: #147, #155 and #159.

**Upgrading from 0.6.1:** before you upgrade, list the voices of every ElevenLabs deployment in
`elevenlabs.voices`; on Postgres, grant the gateway's role `UPDATE` on `kill_switches` and `keys`
where it does not own them; run `spendgate check-config` with the new version and fix what it
refuses; move keys on session scopes to the scope above; and raise a key's `tpm` or per-call ceiling
where it is below the new hold of Azure gpt-4o-mini-transcribe or of custom token-billed speech. The
first five bullets below say why: without each step those calls are refused (on Postgres every
call), or `serve` does not start. No database migration is needed. What a rejected call costs
changes: one catalog setting stops loading (`free_statuses`, below), and callers can be charged for
calls that were free.

- **Every ElevenLabs deployment must list its voices.** An ElevenLabs call is now refused (400
  `invalid_request`, `param` `voice`, nothing held or sent) unless its voice is in the new
  `elevenlabs.voices`, with its credit multiplier on your plan: `1` for a voice at the standard rate,
  more for a Voice Library voice with its own rate. Until the list has a voice, every ElevenLabs call is
  refused, and `check-config`, `serve` and library mode warn once per ElevenLabs route. Before you
  upgrade, list the voices your callers use; [ElevenLabs voices](docs/operations.md#elevenlabs-voices)
  says how to find a multiplier. ElevenLabs retires its default voices on 2026-12-31: list the voices
  you replace them with too. The list is read at start, so a change needs a restart. A voice listed
  at `1` is held and charged as before (ADR-0054).
- **Postgres role grants.** Every hold now takes `LOCK TABLE kill_switches IN SHARE MODE` and
  `SELECT ... FOR KEY SHARE` on its key's row (a hold with a session already took `FOR NO KEY UPDATE`
  there). Postgres allows the first only with `UPDATE`, `DELETE` or `TRUNCATE` on `kill_switches`, and
  the second only with `UPDATE` on `keys`. A role without them starts and then refuses every call
  (`ledger_unavailable`). Where the gateway's role does not own the tables, run
  `GRANT UPDATE ON kill_switches, keys TO <role>` before you upgrade (see
  [Upgrades and rollbacks](docs/operations.md#upgrades-and-rollbacks)).
- **Run `spendgate check-config` with the new version.** It now refuses, and `serve` does not start
  on (exit 3), a configuration or catalog with an amount above 2^63 - 1, a custom catalog entry the
  new checks refuse, `free_statuses` with 529 for a provider other than `anthropic`, and OpenAI
  routes whose regions or region-less overrides conflict, and an override that copies an Azure OpenAI
  entry whose Regions grew; library mode with `config=` raises
  `ConfigError` for the same, and for a routed model past its deprecation date. It also runs the
  `bootstrap` checks. Each case has its bullet below.
- **Keys on session scopes** are refused on every call (`forbidden`, `key_on_session`). Find them with
  `spendgate keys list --on-session --include-revoked`, create those keys on the scope above and revoke
  the old ones. Every other key works as before (ADR-0041).
- **Keys with a `tpm` limit or a per-call ceiling** below the new hold of Azure
  gpt-4o-mini-transcribe (2,096 more output tokens) or of custom token-billed speech (held at the
  entry's output limit) are refused every such call: raise them before you upgrade (both are
  described below).
- **Largest amount.** Every amount and sum in the ledger now fits its int64 column, on both backends
  ([ADR-0039](docs/adr/0039-amounts-fit-int64.md)). A configuration, catalog or request with an amount
  above 9223372036.854775807 (2^63 - 1 nano-units) or an integer limit above 2^63 - 1 is refused:
  check with `spendgate check-config`. `migrate --bootstrap` and `serve` refuse such a
  `bootstrap.budgets` cap also where the budget exists from an earlier value: lower it. If a SQLite
  budget answers `ledger_unavailable`, or ever had more than 9.2 billion units in flight, see
  [Largest amounts, full budgets and repairs](docs/operations.md#largest-amounts-full-budgets-and-repairs).
- **Admin keys with `keys:write` but not `budgets:write`** can no longer raise or clear a session budget,
  raise or lift `max_new_sessions_per_hour` or drop `session_required`, and must repeat the stored
  values when they PATCH `session_defaults`. Give such changes to a key that also holds
  `budgets:write` (ADR-0041).
- **Admin API clients** can get 429 `rate_limited` above 8 requests at once on one admin key (retry), 408
  for a body that is slow to arrive, 401 for a write whose key ends while it waits, and 400 for a kill
  switch that names an admin key: use `spendgate admin-keys revoke` on the host (ADR-0040).
- **Custom catalogs** (`catalog.paths`, a `catalog import` or `catalog draft` file) that load on 0.6.1 may
  now stop `check-config` and `serve` (exit 3), naming the entry's problem. Run `spendgate check-config`
  with the new version before switching. The bundled catalog is unaffected, and no bundled hold or
  charge changes (ADR-0042).
  - **Speech billed per token** (`audio_output_per_mtok`) without `limits.max_output_tokens`: add the
    model's documented output limit. Every call is then held, and charged, at that limit (a speech answer
    reports no usage); a key's or the defaults' `max_output_tokens` no longer lowers it. Check that
    budgets and per-call ceilings have room for it.
  - **Speech priced per character and per token at once:** keep the meter the provider bills.
  - **A meter the mode does not hold:** output or audio meters on an embedding, `per_1k_characters`
    outside speech, `audio_input_per_minute` or audio input tokens on speech, `per_image` in any mode.
    Remove it, even at price `"0"`. If the provider does bill by it, spendgate cannot price that model
    safely yet.
  - **An `anthropic/` entry without `cache_write_per_mtok`:** add it, at the 1-hour price. Only its
    presence is checked.
  - **A key with a `tpm` limit or a per-call ceiling on token-billed speech:** at admission the entry's
    output limit counts towards `tpm`, and its price towards the ceiling, whatever the key's
    `max_output_tokens`. A key whose `tpm` is below that limit plus the estimated input, or whose ceiling
    is below the hold, is refused every call (413 `request_too_large`). Where the key or the defaults
    set a lower `max_output_tokens`, 0.6.1 could answer 200: raise the key's `tpm` or ceiling.
  - **Custom token-billed transcription** may be held higher (see Security), so a call can pass a key's
    per-call ceiling and be refused (413; 0.6.1 could answer 200): raise the ceiling. Its TPM
    count at admission changes only for an entry that prices text by a cache meter alone, whose prompt
    now counts. How the count is corrected at settle is unchanged.
  - **Anthropic entries imported earlier:** check their `cache_write_per_mtok` against the 1-hour price, or
    import them again (see Changed).
- **Overrides of Azure OpenAI entries whose Regions grew.** The bundled catalog lists more Regions on
  25 entries (22 id and date pairs) of 18 `azure_openai` ids (see Changed, #146). An override entry
  with the same `id` and `effective_from` as one of them that lists the old `regions`, or one of the
  added Regions, now overlaps it, and `check-config` and `serve` refuse the catalog (exit 3, "lists
  region ... in two entries"). Either give your entry the bundled entry's new `regions` (your price
  then also applies in the added Regions), or date it after the bundled entry and no later than today
  (your price then applies from that date in the Regions you list; the added Regions keep the bundled
  price, so a route with deployments in both is refused).
- **Beside a probe that hangs.** A deployment whose breaker is half-open, and that is the only one its
  alias can use, is sent one more call each `routing.cooldown_seconds` while its probe has not ended,
  where 0.6.1 sent none. If the provider hangs or fails slowly, those calls are charged as any timeout
  is. A second deployment behind the alias avoids it: then only the probe is sent (ADR-0043).
- **A stream whose adapter raises at its end** is recorded as `stream_broken` with `error_code`
  `relay_error` (it was `cancelled`) and its client gets the error event. Change queries and alerts that
  count such calls as `cancelled`. The charge is the same.
- **Responses streams with more than about 64 KiB of `instructions`** are no longer cut: they are charged
  their usage, not the full hold. An event over 1 MiB still ends the stream, charged in full.
- **A provider's 4xx is no longer always free.** From the provider's own host it is charged the input
  part of the hold: what the prompt could cost, without the output ceiling. One bad parameter with 50
  input tokens costs 0.0015 USD on gpt-5.5-pro. Speech and minute-billed transcription have no output
  side, so there it is the hold. It stays free where the provider's documentation says it is not
  billed (Anthropic, Gemini and Vertex AI, Azure's over-long prompts) and where the answer says that
  the gateway's own credential or deployment is wrong.
- **The full hold is charged where we recognise that output may exist.** A 408, 424, 499 or 5xx; an OpenAI
  or Azure error that names no input, or has a code or type we do not know (`decimal_above_max_value`
  and other honest codes among them), or cannot be read; every Bedrock error but the few input messages AWS documents, so most rejected Claude calls on Bedrock; any
  other error that speaks of an output, a filter or a policy, a wrong key or deployment included; a
  message that says a limit was reached, or speaks of a completion, unless it is word for word one that
  ADR-0044 names (a prompt or `max_tokens` too large, a Marketplace subscription, "You have reached your
  quota."), so an account limit worded otherwise or with anything around it; an answer that reports
  usage or says it failed. Without `max_tokens` that hold includes the model's own
  output limit, at most 32.64 USD in the bundled prices (gpt-5-pro): set `max_output_tokens` on keys or
  `defaults.max_output_tokens`.
- **A misconfiguration can be charged to callers**, at the same rates, when the provider reports it with
  a code spendgate does not read (an Azure 404 with code `404`, a Bedrock validation error about the
  model, an ElevenLabs 403). It does not open the circuit breaker. Watch
  `spendgate_requests_total{outcome="client_error"}` after an upgrade or a config change. A client that
  repeats a rejected request spends from a budget it shares with others; there is no
  per-key cap on rejections in this release.
- **Another host behind `base_url`** (LiteLLM, another cloud, an API gateway or a custom domain): every
  rejection from it costs the full hold, a wrong key and a missing model included, and a 529 is charged
  and not failed over. Only a 429 stays free there. On their own hosts, Anthropic, Gemini and Vertex AI
  rejections stay free, except a 408, 424 or 499 and an answer that reports usage.
- **`free_statuses`.** A catalog file that lists 529 for any provider but `anthropic` stops the gateway
  from loading: remove it. `free_statuses: []` now charges a 429 the full hold; before, it made it
  free. A charged 429 tells the client not to retry (`x-should-retry: false`) and cools its
  deployment; a retry library that ignores that header pays again for each try.
- **Postgres with a linguistic collation:** holds and settlements can still deadlock, as up to 0.6.1,
  until every instance is upgraded (M-38).
- **Keys with a `tpm` limit that use audio** may be answered `rate_limited` where they were not: see
  `tpm` under Security before you upgrade (M-34).
- **A streamed answer or a transcription told in another order or shape costs at least its hold**, and what
  the host reported where that is more. This concerns hosts behind `base_url` that only resemble a
  provider: an Anthropic stream whose `message_delta` gives no `stop_reason`, content after the final
  usage, a later final usage that lowers any part of it, or a token-billed transcription without audio tokens (for a
  5-second clip the hold can be about 17 times the bill, at 1,000 s about 5 times). The answers the
  providers' own pages show cost what they did, with one exception not yet checked: with Azure
  OpenAI's Asynchronous Filter, an annotation chunk with choices comes after the one with
  `finish_reason: "stop"`, and Microsoft's page does not show where the usage chunk falls. If it comes
  before the annotation, every such stream is charged at least its hold, until a live Azure answer
  shows otherwise.
- **The hold of an Azure gpt-4o-mini-transcribe call grows** by 2,096 output tokens (at most 0.0139 USD).
  They count against `tpm` and `per_call_ceiling` too: a key with a smaller limit is refused every such call
  until it is raised.
- **An ElevenLabs 401 opens the circuit breaker by its code alone.** A wrong key that ElevenLabs reports
  with another code than `invalid_api_key`, `missing_api_key`, `invalid_authorization_header` or
  `missing_permissions`, and an account out of credit (`quota_exceeded`), fail each call instead of
  moving traffic to the next deployment. Where ElevenLabs' `code` and its legacy `status` disagree, the
  charge and the error now follow `code`, in either direction (ADR-0048 has the table).
- **An ElevenLabs 401 about the caller's text or voice ID format costs the characters sent**, as the same code does on
  any other status. A 401 with any other code, or none, stays free.
- **Requests an adapter would grow or nest past its bounds** are refused before anything is held:
  JSON nested more than 100 levels and Gemini or Bedrock names outside the provider's limits
  (`invalid_request`), and a body that would be sent more than 6 times the client's bytes plus 8 KiB
  (`request_too_large`). See Changed (M-43, ADR-0049).
- **Sessions with `idle_seconds`** no longer restart while one of their calls is in flight or within
  `idle_seconds` after one ended: they continue, so a session that reaches its own budget, `max_steps`
  or `max_seconds` gets `session_limit_reached` where it could start afresh before. If an agent should
  get a new session after a pause, set `idle_seconds` to that pause, not to the length of a call.
  Sessions without `idle_seconds` are unchanged (ADR-0050).
- **OpenAI data residency and FedRAMP hosts are priced as such.** An `openai` deployment whose
  `base_url` is `<region>.api.openai.com` (`eu.api.openai.com`, `gov.api.openai.com`, ...) is now held
  and booked 10% higher for the models OpenAI's uplift covers, and its call rows name the region
  (`openai/gpt-6-luna@2026-11-13~eu`). A `region` on such a deployment that names another region, a
  route that mixes the global host with a regional one, and a host the catalog does not price now stop
  `check-config` and `serve` (exit 3). Split the route, or price the host in a `catalog.paths` file
  (ADR-0051).
- **A region-less OpenAI override no longer goes unnoticed for a deployment with a region.** If a
  `catalog.paths` file (yours, a `catalog draft` stand-in or a `catalog import` from LiteLLM) prices an
  `openai/*` id without `regions`, and that price is at least as new as the bundled regional one, a
  route of that id whose deployment has a region (a data residency or FedRAMP host, or `region:` on any
  other host) now stops `check-config`, `serve` and library mode (exit 3 for the commands): an entry that lists the region always wins,
  so the override would not apply there. Keep the region-less override for the global host and add a
  copy for the region at OpenAI's multiplier for that model there, which the error prints (1.1 where the
  uplift applies, 1 for the models released before 2026-03-05 on a data residency host), for example
  `spendgate catalog draft --config <config> --like openai/<model> --as openai/<model> --regions eu --multiplier 1.1 --out <file>`, then list
  `<file>` in `catalog.paths`. Moving the override itself to `regions` instead drops it from the global
  host, and copying it at 1 books the regional host without the uplift. If your own regional copy is
  older than your region-less price in force (you raised the global price only), start-up warns
  instead, naming both entries and the command.
- **`region` on other OpenAI hosts.** A deployment on `api.openai.com` or any other host keeps the
  global price only while it sets no `region`. With `region: us` (or another of the hosts above) it now
  takes that host's entry, 10% higher for the covered models; with any other `region` it now gets the
  start-up warning that no entry of its id lists that region. Remove a `region` you set only as a note.
  A route that has such a deployment beside one without a `region`, both on `api.openai.com` (0.6.1
  said "configuration ok"), now stops `check-config` and `serve` (exit 3, "deployments resolve to
  different prices") and raises `ConfigError` in library mode with `config=` (0.6.1 made the guard),
  also for a model priced the same on both: give both the same `region`, or split the route.
- **Library mode with `config=`** (`guard(cap=..., config=...)`, and `transport(...)` given a path) now
  loads the file with today's date, as `serve` does. A routed model past its `deprecation_date`, or one
  whose only price entry starts later, now raises `ConfigError` when the guard or transport is made,
  where 0.6.1 made it: for example `google/gemini-2.5-pro`, deprecated on 2026-12-01 ("has no price in
  the catalog: the model is past its deprecation date"). Route a current model, or price it in a
  `catalog.paths` file.
- **`check-config` also runs the checks of the `bootstrap` section** (see Security, T-ADM-20), so a
  configuration it accepted on 0.6.1 can now fail it (exit 3): a bootstrap key with `models: []`, and a
  bootstrap scope whose path does not start with an org (`project:p`) or puts a kind under one that is
  not above it (`org:a/project:p/project:q`). `migrate --bootstrap` refused the key, and `serve` and
  `migrate --bootstrap` the scopes, on 0.6.1 too. `serve` still starts with such a key, since it creates
  no keys.
- **Service tiers.** Chat and Responses requests to OpenAI's own hosts (`api.openai.com` and
  `*.api.openai.com`) now carry `service_tier: "default"`, so a project whose default is Fast runs them
  at Standard through spendgate. Every OpenAI and Azure OpenAI chat and Responses answer is booked at
  the tier it names: an Azure deployment set to priority processing is now booked at its priority
  price when its answer says `priority`. An answer that names no tier is booked at the model's
  dearest tier on OpenAI's own hosts and at the standard price on Azure and other hosts (LiteLLM,
  vLLM): if your Azure deployment or the account behind a compatible server runs a dearer tier by
  default and its answers do not name it, declare that tier with a price override
  ([catalog how-to](docs/catalog-how-to.md#account-defaults-that-change-the-price)). A custom entry
  without `service_tiers` costs its own price when the answer names no tier, and at least its hold
  when it names a tier other than `default`. The catalog field is new, so a catalog file that uses
  it does not load on 0.6.1 (ADR-0053).
- **Scale Tier.** The same `service_tier: "default"` may stop an OpenAI project with Scale Tier from
  drawing on its committed units: OpenAI's earlier API reference said a request uses Scale Tier units
  only when it names `auto` (or no tier), and `default` runs at the pay-as-you-go Standard rate.
  Today's reference no longer says; spendgate has not measured it. Such calls then cost tokens on top
  of the units already paid for, and spendgate books them at the Standard price. There is no setting
  to turn the field off in this release.

### Added

- `check-config`, `serve` and library mode now warn when a bundled catalog entry dated after one of
  your override entries of the same id supersedes it, today or later, naming both price ids. Lookup
  takes the newest `effective_from` in force whichever file it comes from, so from that date until
  your next entry the bundled price applies instead of yours, also when a bundled update changes only
  an entry's date. To keep your price, add an override entry dated on or after the bundled one
  (T-CAT-06).

### Changed

- **Bundled prices (#146, price watch of 2026-12-02):** 68 more Azure Regions on 25 entries (22 id
  and date pairs) of 18 `azure_openai` ids, the `datazone.*` and `regional.*` gpt-4.1, gpt-4.1-mini, gpt-4o-2024-11-20,
  gpt-4o-mini, gpt-5.x, gpt-6 and gpt-6.1 models, as the Azure Retail Prices API lists them. No price changed;
  the other changed entries only have a new `checked_on` date or note.
- Configured amounts that the ledger cannot store exactly are refused where they enter, with the
  error each entry point already has: caps, grants, session budgets, key and session limits,
  exchange rates and catalog prices, in the config, the admin API, the CLI and library mode. A cap
  or a grant is also refused when the cap plus the grants active at any one time would not fit.
  Values stored before stay readable, listable, patchable, rotatable and revocable (M-21, #126).
- The sweeper passes over a hold it cannot charge and goes on with the others; the hold stays held,
  and `sweep_failed` is logged with reason `StuckRows`, after one `sweep_row_failed` line for each of
  the first ten (M-23).
- `spendgate catalog import` skips an Anthropic model whose cache-write price is below twice its input
  price, and says why: it cannot be the 1-hour price, and callers choose the cache lifetime. LiteLLM
  lists only the 5-minute price for some models. A model without one of the two prices is skipped by
  the entry rules. Override files are not compared (ADR-0042, M-27). `scripts/litellm_prices.py` applies
  the importer's rules to its drafts too.
- A stream is one result for the circuit breaker: a success at its head, replaced by a failure
  if the provider cuts or garbles it. It used to be counted as both. A failure of a call sent before the
  breaker last opened is ignored while it is half-open.
- A provider that hangs or fails slowly, and is the only one its alias can use, is given one call each
  cooldown while its breaker is half-open, where one such call used to block every other.
- Refused now with `invalid_request`: JSON nested more than 100 levels, counting the levels of
  the request shape and an empty innermost one (lists nested inside the value: over 96 in a chat
  tool's parameters, 97 in an output format's schema, 97 in Anthropic and Responses tools, 99 in an
  object of Gemini or Bedrock tool arguments or of an Anthropic `tool_use` input; a Gemini or
  Bedrock conversation whose history already holds deeper arguments is refused at every later
  turn); Gemini function names over 128 characters or outside `[A-Za-z0-9_:.-]`; Bedrock tool names
  over 64 characters or outside `[a-zA-Z0-9_-]`, and tool call ids over 64 or outside
  `[a-zA-Z0-9_.:-]`; a Gemini tool message without `tool_call_id`; a Gemini tool description that
  is not text, `temperature` or `top_p` that is not a number, and `stop` that is not text; `NaN`,
  `Infinity` and overflowing numbers (a Gemini tool result holding JSON like that, or deeper, is
  sent as text instead).
- A request the provider's adapter cannot carry is refused before limits, budgets and session steps.
- Upstream JSON is sent as compact UTF-8 instead of ASCII escapes.
- A lone surrogate in text for ElevenLabs is sent as its JSON escape, as on the other providers; it
  failed with a 500.
- `make test` leaves out the rest of the peak-memory table; `make test-memory` runs it.

### Fixed

- A call through an OpenAI data residency host (`us`, `eu`, `au`, `jp`, `in`, `ae`, and the storage-only
  `ca`, `gb`, `kr`, `sg`, each as `<region>.api.openai.com`) or the FedRAMP host (`gov.api.openai.com`)
  was held and booked at the global price. OpenAI charges 10% more there for models released on or after
  2026-03-05, and on FedRAMP for every model, so such a call was booked up to 10% low (200K input and
  100K output tokens of `gpt-6-luna` on `eu.api.openai.com`: 0.070 instead of 0.077 USD) and a budget
  could be passed by that much. The host now sets the deployment's region, the bundled catalog prices
  every OpenAI model on every one of those hosts (with the uplift unless a dated snapshot shows the
  model predates the cut-off; a model without one takes it), and a host no entry prices is refused
  instead of taking the global price (ADR-0051, M-45, T-CAT-07).
- A `base_url` whose host ends in a dot (`https://api.openai.com./v1`, the same host as
  `api.openai.com`) or is written with the ideographic, fullwidth or halfwidth full stop was not
  taken as the provider's own: every rejected call was charged its full hold, a 401 for a wrong key
  too, where the provider's own host charges nothing. On `eu.api.openai.com.` the call was also priced
  as a data residency one, so the two disagreed. The provider's host and its region are now read the
  one way the HTTP client reads them, for OpenAI, Anthropic, Azure, Bedrock, Google and ElevenLabs
  (M-28, M-45).
- The daily price watch could not run on the AWS Price List of 2026-12-01: it added four models the
  Bedrock importer did not know, and it refuses any model it does not know. Daybreak Blue: GPT-6 Sol,
  Daybreak Blue: GPT-6 Luna and Daybreak Red: GPT-6 Cyber are skipped, as the other Daybreak models
  are: their model cards give no maximum output tokens, which a catalog entry needs. Amazon Ergo 1.0 is
  skipped too: the Price List gives it only bedrock-mantle prices, while its model card serves it on
  bedrock-runtime, so the importer cannot price it. None of the four has a bundled price. Maintainer
  scripts only: the proxy fetches no prices at runtime.
- The daily price watch no longer moves `effective_from` when a provider re-dates a price without
  changing it. On 2026-12-01 Azure and AWS re-dated their meters at the same prices; the importers
  copied the new date and moved about 350 bundled entries to that day, so the proposed catalog had
  no price for those ids before it and the tests that price them at an earlier date failed. An
  entry whose price is unchanged now keeps its bundled `effective_from`, and a Region newly listed
  at that price joins the entry under the bundled date; a changed price, a new id and a Region
  priced differently before still take the provider's date (`scripts/price_dates.py`, shared by the
  Azure, Bedrock and Vertex importers). No price changes. Maintainer scripts only: the proxy
  fetches no prices at runtime.
- The SSE line limit is 1 MiB, the event limit, instead of 64 KiB: an event is one line, so a Responses
  stream with more than about 64 KiB of `instructions` was cut and charged its full hold. Such a stream
  is now charged its usage. An unfinished event is kept in less memory, a long line is no longer
  searched again at every chunk, and a Gemini stream no longer keeps whatever the provider puts beside
  its usage counters.
- A stream whose adapter raised at its end was recorded as `cancelled`; it is `stream_broken` with
  `relay_error`, and the client gets the error event. The charge is the same.
- A clock set back while a breaker is open extends the refusal by `max_cooldown_seconds` at most.
- The price tools follow Google's locations page and LiteLLM's file to their own host only, over
  https, and LiteLLM's file is tried again after a passing error. Maintainer scripts only.
- The price workflows look up LiteLLM's latest commit again after a passing error, and print price
  data with workflow commands off, so a line of it is only text.
- The catalog importers treat everything a price source says as data. A Region name or a version of
  the AWS Price List that does not look like one is refused: the first named a file to write, and the
  second could add entries of any provider to the proposed catalog. The Bedrock and Azure blocks, like
  the Vertex one, must read back as the whole entries built. The price watch proposes nothing, and puts
  the catalog file back, when an importer touches another provider's id or leaves a catalog that would
  not load (an infinite price, for example). Maintainer scripts only.
- A stream whose provider sent its response head later than about `lease_seconds` minus
  `heartbeat_seconds` (40 s by default) was cut at once, with no token delivered, and charged its full
  hold, although its hold had been renewed. The lease a stream runs on is now the one the ledger
  wrote, followed through every renewal from the hold on, so a slow head is delivered and settled
  from usage. A stream whose lease was not renewed while it waited is stopped as it opens, before any
  token is relayed (#125, M-05).
- Postgres with a linguistic collation: holds and settlements no longer deadlock over budgets whose
  ids the collation sorts otherwise than the application. No migration. A fleet that mixes releases
  can deadlock as before until every instance is upgraded (M-38).
- The sweep no longer locks every budget that ever had an expired grant, in one transaction; it locks
  those whose excess is not recorded, one at a time (M-37).
- A ledger that stops answering no longer hangs a call that only needs its budget header: it goes
  without it after the hold's deadline (on Postgres up to about 10 s later).
- Failed holds no longer queue work in front of the lease renewal, nor in front of the closes of
  calls that were answered: the kinds take turns, so stuck closes of one kind do not keep the others
  from being tried either. Holds that never committed are retried for one lease instead of ten (M-36).
- A pipeline that closes (a restart, the end of a library process) tries the closes the ledger had
  not taken once more, after its drain. With a ledger that is away or silent a stop takes up to 10 s
  longer, about 20 s on Postgres (30 s more on SQLite, where closing the ledger waits for a try
  still running): see the grace period in
  [Draining on restart](docs/operations.md#draining-on-restart).

### Security

- An OpenAI or Azure OpenAI chat or Responses call that the account ran at a dearer service tier than
  Standard (an OpenAI project or an Azure deployment whose default is Fast or priority processing) was
  booked at the Standard price. It is now booked at the tier the answer names, with the multipliers
  from OpenAI's pricing page and Azure's price list in the bundled catalog (`service_tiers`); an
  answer whose tier cannot be read or priced costs the dearest tier, and one that names none the
  dearest tier on OpenAI's own hosts and the Standard price elsewhere. On OpenAI's own hosts the
  request now asks for the Standard tier. A stream that ends before its usage report (cut, or left by its
  client), or an answer without usable usage, is charged its hold times the tier it already named,
  where it was charged the hold at the Standard price. An Anthropic workspace whose default inference geography is `us`
  bills 1.1 times the standard rate; spendgate does not see that setting, so price it with an override
  ([catalog how-to](docs/catalog-how-to.md#account-defaults-that-change-the-price), ADR-0053, M-46,
  T-PRV-02).
- An ElevenLabs voice with its own rate (a Voice Library voice whose owner set one) costs a multiple
  of the catalog price per character, and any caller could name one by its id, also one the account
  had not added. The call was held and booked at the standard rate, so it could spend past its hold
  and its budget by that multiple: 37 characters on `eleven_flash_v2_5` were booked at 0.00148 USD
  where ElevenLabs billed 0.00315. The `character-cost` header, read as characters, never raised the
  booking: it counts credits. Only the voices in `elevenlabs.voices` are now accepted, each held and
  charged at the input's characters times its listed multiplier; the header can only raise the charge,
  and a warning names a voice whose credits show it dearer than listed (M-47, ADR-0054, T-PRV-03).
- `tpm` counts the audio tokens of an answer, and an answer that reports no tokens (speech, audio
  billed by the minute) keeps its estimate. Before, those tokens were given back to the key, which
  could pass its limit. A key that did is now answered `rate_limited`: with speech billed by tokens,
  its calls a minute fall to about `tpm` divided by the output ceiling, so 1 with a `tpm` of 600 and
  a ceiling of 500, where 4 and more passed. Raise `tpm` if that is too low (M-34, ADR-0047).
- A client that leaves while its failed hold is being given back no longer keeps its concurrency slot
  until a restart. A hold that had committed is released, as nothing was sent, if the ledger takes
  that before the lease ends (M-35).
- Usage above the hold is booked after a ledger outage of any length, unless the process stops; a
  close was given up on after ten leases, and the sweeper had charged only the hold. Where it cannot
  be booked any more (retention, a restored backup), an error line names the request (M-03).
- Period sums (`spent`, `held`, `overrun`, the counters) are bounded to int64. Reported usage that
  does not fit on top of what a period has spent is booked up to the largest amount, the call keeps
  its exact charge and is flagged for review, and the period admits nothing more; a strict budget
  also waits for `ack-overrun`. Before, such usage made the budget unreadable on SQLite, and every
  list of budgets with it; on Postgres it was neither booked nor flagged and the next call was
  admitted. It takes a provider that reports such usage, an exchange rate above 9.2e9, or grants
  that add up to more than 9.2 billion units (M-22).
- Rows damaged that way on SQLite are readable again, and their `held` is added up again from the
  pending holds, at the next close or by a `PATCH` of the budget. Usage reports no longer fail on a sum past int64.
- **A leaked admin key could not be stopped with any shipped command, and a kill switch on it reported
  success.** The admin API and the `keys` commands, `--local` included, answered `not_found` for an
  admin key (`sga-`); a `key` kill switch naming one was accepted and stopped nothing; removing its
  `bootstrap.keys` entry changed nothing. New `spendgate admin-keys list|revoke|rotate|expire --local`
  commands manage admin keys on the gateway's host, by id or prefix. Nothing is written with a key once
  `revoke` has answered, every gateway process refuses its requests within the key cache TTL (5 s), each
  change is audited under `cli`, and a rotated key's secret goes only to a terminal or to a new 0600
  `--secrets-file`. `rotate` leaves the old key no grace period unless `--grace-seconds` asks for one,
  and then revokes it in the transaction that makes the new key. Nothing was added to the admin API: no admin key
  can list, stop, replace or mint another. No migration is needed (ADR-0040, T-ADM-08, T-ADM-09).
- **A kill switch that names an admin key is refused** (`invalid_request`, 400) with the command that
  works, instead of answering 201. **If you ever engaged one, that key still works:** look for `key`
  switches in `spendgate status` and revoke the admin keys they name. Switches on virtual keys are
  unchanged, and a global or scope switch still leaves the admin API that lifts it (T-ADM-10).
- **An admin request opened before its key was revoked could still write after it.** The key was
  checked before the body was read and a body could take any time to arrive, and a write could then
  wait in the ledger's queue for as long as the sender kept it full. The key is now checked again when
  the body has arrived and, under a lock, inside the transaction of every admin write, which is dated
  when it happens; a key revoked or expired by the end of it gets 401 and the write is rolled back. One admin key has at most 8 requests
  running at once per gateway process; **more get 429** `rate_limited` (T-ADM-12).
- **An admin key with `keys:write` alone could escape an org's budgets and scope kill switches.** A key
  could be placed on a session scope and sessions nested below it until the walk up the scope chain
  stopped before the org. Now a call is admitted on its whole chain or not at all (`forbidden`,
  `details.reason` `scope_chain`), no key can be put on a session scope, and **a key
  that already is on one is refused on every call** (`key_on_session`). After upgrading, run
  `spendgate keys list --on-session --include-revoked`: revoke what it lists and create those keys on
  the scope above. A key there that you did not create is a sign of abuse (ADR-0041, M-24, T-ADM-13).
- **`keys:write` alone could undo session limits set with `budgets:write`.** It could clear a session
  budget and `session_required`, raise `max_new_sessions_per_hour` in two calls, and, by racing,
  restore a budget that had just been lowered. A key PATCH is now one transaction judged on the key
  as locked, and without `budgets:write` it may only narrow the budget, the bound and
  `session_required` (the step, time and idle limits stay `keys:write`'s). A PATCH of `session_defaults` by such a
  caller must repeat the stored budget and bound, since the object is replaced as a whole (T-ADM-14).
- **A session that was still working could restart with a fresh session budget.** Idle was counted from
  the session's last hold only, so a session whose call was still in flight, or whose calls each ran
  longer than `idle_seconds`, could be restarted by its next call. A session is now idle only when none
  of its calls started, was in flight or ended for `idle_seconds`; otherwise it continues with its own
  budget, steps and time limit. The shared budgets always applied. No migration is needed (ADR-0050,
  M-44, T-SESS-11).
- **A refused `PATCH /admin/v1/keys/{key_id}` could still have changed the key's expiry** (0.6.0 and
  0.6.1, which write the expiry first). In 0.5.0 and earlier the expiry was written last, so a PATCH
  whose expiry write failed had already changed the rest of the key. Both are now written in one
  transaction: a PATCH that is refused or fails changes nothing (T-ADM-15).
- **An admin request held open could act on an old clock:** clear the expiry of a key that had expired
  meanwhile, and date its audit row back. Every handler now runs once the body has arrived, on a
  fresh key check and clock, and a body that takes longer than `server.body_read_timeout_seconds`
  (default 30), or brings less than 1 KiB in 5 seconds, is refused with 408 (T-ADM-16, T-ADM-17).
- **A key on a session scope stopped retention from ever deleting a closed session.** The purge failed
  on it at every run, also once it was revoked. Such a session is now passed by and the rest are
  deleted (ADR-0041).
- **A kill switch or `disable_scope` on a session stopped nothing.** It was accepted, and the session's next
  call, its open streams and everything else went on. It now refuses the session's calls, across an idle
  restart and retention, and ends its streams, those from before a restart too. **Switches you engaged on sessions start to work when you
  upgrade**; one on a session that was restarted since still does not: lift it and name the running
  session by its path. `disable_scope` now also ends open streams, and takes effect at once whatever time
  it is given (ADR-0045, M-29, T-KIL-01 to T-KIL-05, T-KIL-10).
- **A switch that could stop nothing is refused** by the ledger itself, so to Python callers too: an unknown
  scope or key (`not_found`), a session that an idle restart replaced (`invalid_request`) (M-30, T-KIL-04).
- **On Postgres, a hold that waited for a lock missed a switch that committed meanwhile.** Holds read the
  switches and the scope chain again behind a fence after their last lock, at no extra round trip, and a
  switch answers "engaged" only when no hold can commit without having seen it. If a stuck hold prevents
  that for the lock timeout (2 s), it fails with `ledger_unavailable` and is not engaged. **Check the grants
  of the gateway's database role before you upgrade:** it needs `UPDATE`, `DELETE` or `TRUNCATE` on
  `kill_switches` and `UPDATE` on `keys`, or every call is refused. Holds that spread over many budgets
  are somewhat slower: 13% on 16 budgets in one measurement, within noise on one (M-29, T-KIL-07,
  T-KIL-08).
- **A kill switch, a session's time limit or a lost hold did not end a stream that waited for its
  provider's first byte.** It now ends at a heartbeat, the next one or the one after, with a JSON error. If
  it was sent it is charged its full hold, like a stream stopped after its first byte (M-13), or nothing
  if a 429 had begun to arrive. A call whose request has not left, one queued for a connection or
  connecting included, is not sent and costs nothing, also when its client leaves or its deadline passes
  then; a sent buffered call finishes and makes no further attempt (M-31, T-KIL-09, T-KIL-12, T-KIL-14).
  A stopped call that was a deployment's half-open probe gives its place back through the circuit
  breaker's probe permit (ADR-0043), which this relies on (T-BRK-01).
- **A heartbeat that could not read the kill switches said nothing, and open streams ran on.** The beat now
  fails (logged, and counted in `spendgate_heartbeat_failures_total{step="watch_streams"}`), and a call
  whose last good check is a lease old, after two failed beats or more (3 by default), is ended with the
  new `error_code` `switches_unreadable` (M-32, T-KIL-11).
- The protocol, the operations guide, `docs/admin-openapi.yaml`, ADR-0015 and the threat model said that
  running streams end within one heartbeat, or at the next event; they now say what ends and when.
- **An admin key with `usage:read` alone could hold up every tenant's calls.** On Postgres `GET /status`
  and the budget lists locked each budget they read, in one long transaction; on SQLite every report had
  the one connection the calls wait for; and `/status` read a budget for each session callers had opened.
  Reports now lock nothing, what they read does not grow with the number of sessions, and they have a
  connection of their own (SQLite) or at most half of the pool (Postgres; with `pool_max: 1` they still
  share the one connection, so keep it at 2 or more where the admin API is used). On SQLite a report
  waits for the one before it at most `ledger.pool_timeout_seconds`, then gets `ledger_unavailable`. **`/status` and `spendgate
  status` no longer list the budgets of sessions**, and look at no more than 500 budgets, those awaiting
  review first; `budget_alerts_truncated` says when there were more (ADR-0046, T-ADM-18).
- **A key write (update, rotate, expire, revoke) could deadlock with that key's calls on Postgres** and
  delay every key under the same budgets. It now takes a lock that lets calls through (T-ADM-19).
- **`migrate --bootstrap` could leave live keys, an all-scope admin key among them, whose secrets nobody
  had seen,** on a configuration that `check-config` accepted, when it was interrupted, when the answer to
  a COMMIT was lost, and when two runs raced, both creating the key. Everything the configuration decides
  is checked first, **by `check-config` too (exit 3)**; each secret leaves before the next key is made; a
  key in doubt is looked up and named; a key is created once; a secrets file with anything in it is never
  removed. **An interrupted `migrate` exits 5** (Ctrl-C exited 0, also before anything was created), and
  every run names the keys that existed with the command that gets a usable secret (T-ADM-20). Look at
  `spendgate keys list` and `spendgate admin-keys list --local` for keys you have no secret of, or two of
  one name, and revoke them.
- **Retention never deleted a session that no call had closed.** One that its own limits had ended by the
  retention boundary is now deleted, and, as for a closed one, its id starts a fresh session after that.
  Gateways that ran retention at the same moment failed each other on Postgres; they now share the work
  (T-ADM-21).
- **A key revoked through the admin API could be served by the same process for 5 more seconds**, when a
  lookup of it was under way (T-ADM-23).
- `admin_audit` rows carry the request id, as documented, and budget rows their `model_filter`
  (T-ADM-24). SIGHUP re-reads the budget webhook's signing secret (T-ADM-25). `serve` closes the ledger
  after SIGTERM also outside a container, and exits 0 (T-ADM-26, #160). No path redirects to the request's own
  Host header; `/livez/`, `/readyz/` and `/metrics/` answer directly, on one port and on two (T-ADM-27). A NUL character, a
  number over 64 bits or a malformed cursor in an admin request is `invalid_request` (T-ADM-28).
- ADR-0032, `docs/protocol.md`, `docs/operations.md`, the threat model and `docs/admin-openapi.yaml`
  described admin key commands that did not exist or did not work. They are corrected, and operations
  has a runbook for a leaked admin key.
- **A catalog entry can price only meters the hold counts** (ADR-0042, M-25 to M-27). The problems
  fixed here affect only custom catalogs. With a custom token-billed speech entry, a key's
  `max_output_tokens` (or `defaults.max_output_tokens`) lowered the hold and the charge although nothing sent to the provider
  bounded the audio, so a caller with that key could spend past its budget; such an entry now needs
  `limits.max_output_tokens` and is held at it. Entries with meters the hold did not count, speech
  entries priced both per character and per token, and Anthropic entries without a cache-write price no
  longer load. The hold of a custom transcription entry is raised where a prompt priced only by a cache
  meter, a long-context tier, or an answer that does not split audio from text tokens could be billed
  above it. A generated test compares the hold with a yardstick for every mode, meter, ceiling source
  and adapter, for common words or dense text, three clip lengths and two tier thresholds, under the
  assumptions of the input estimate (M-14).
- A deployment whose circuit breaker had opened could stay refused (`503 upstream_unavailable`) for
  every key until the gateway restarted. After the cooldown one probe call is let through, and a probe
  that ended without an answer (a field the provider's adapter cannot translate, a client that left,
  `server.max_request_seconds`) kept its place. The place is now freed however the probe ends. While
  a probe has not ended, one more call is admitted each `routing.cooldown_seconds` (one that ends
  unsent does not count), for
  an alias with no other deployment to use
  ([ADR-0043](docs/adr/0043-a-half-open-probe-always-ends.md), which also says what it does not bound).
- A stream over an SSE limit, a buffered answer over the 64 MiB cap and a full connection pool are no
  longer failures of the shared deployment: one caller's own text or chosen output size could open the
  breaker for every key. A 5xx, a 401, a connection failure and a cut or malformed stream still are.
- A key whose requests a provider refused after processing them could spend past its budget, because
  every 4xx without usage settled at 0: Microsoft charges a 400 from an Azure OpenAI content filter
  when the service performed processing. Rejected calls now cost what their provider may bill, usage
  reported on an error is charged, and a stream or answer that says it failed, in a shape listed in
  ADR-0044, is charged at least the hold (M-28).
- One key could open the circuit breaker an ElevenLabs deployment shares with every other key, if
  ElevenLabs answers 401 for something a caller chooses (no page says so; the live API was not asked).
  A 401 with a code that is not about our key, an unknown one or none, no longer counts; a wrong,
  missing or unpermitted key does. The `code` of an ElevenLabs error is read before its legacy `status`
  (ADR-0048).
- Usage that was not the last word is no longer booked as if it were: an Anthropic `message_delta` before
  the stop reason or before more content, a Bedrock `metadata` before one that cannot be read, or a later
  final usage that lowers any priced part of an earlier one (OpenAI, Azure OpenAI, Bedrock). The larger of the hold and what was
  reported is charged, so the charge can never fall below a final usage the host reported (M-39).
- A token-billed transcription whose answer does not say which tokens are audio, calls none of them audio or
  leaves some unexplained was booked at the text price, below the bill. Unexplained tokens are now audio,
  and a call without audio tokens costs at least its hold (M-40).
- Cached tokens of an answer with audio were all taken for text, which booked less than the bill under a
  custom catalog with a cached price (M-41).
- Azure gpt-4o-mini-transcribe was held at 2,000 output tokens, the limit OpenAI documents. Microsoft's
  catalog says 4,096, so a long transcript could cost more than its hold (M-19).
- The hold is sized on the body that is sent, for every provider. Gemini and Bedrock bodies are
  re-written from the client's (numbers, tool results, names, schemas) and could be several times
  larger than the text the hold counted; a small request to a Gemini model could also grow without
  bound in memory, and so could deeply nested tool schemas on any text model. Bodies are now rendered
  before the hold, the larger of the two is held, growth is bounded and nothing larger than what was
  measured is sent (M-42, M-43, ADR-0049).
- A request path that holds a line break (CR or LF, sent as `%0D` or `%0A`) is answered as an unknown
  path on every port, before any route sees it: `not_found` under `/admin` and `/v1`, the plain 404
  elsewhere. A path ending in a line feed was served as the same path without it, on the admin API,
  the data plane and the probes, so a proxy rule written for the exact path did not apply to it. Key
  checks, scopes and charges were the same either way (T-ADM-29, ADR-0052).

## [0.6.1] - 2026-12-01

A patch release: it fixes a regression of 0.6.0 for Azure with Entra ID. Who should upgrade: anyone
on 0.6.0 who signs in to Azure OpenAI or Azure Speech with Entra ID, as soon as possible; and anyone
else on 0.6.0 when convenient. Known issues that are not fixed here: #125, #126, #147 and #155.

**Upgrading from 0.6.0:** no migration and no config change is needed. Four things can be noticed:

- With Entra ID, set `AZURE_TOKEN_CREDENTIALS` to the one kind of credential the host uses (see
  Changed): until then `check-config` and `serve` print a warning.
- If you read `X-Spendgate-Cost` as the usage cost, it can now be higher after a sweep, and an error
  reply can carry a cost above zero (see Fixed, #124). Read `usage_cost_nano` in
  `GET /admin/v1/calls/{request_id}` instead (`spendgate usage --basis usage` for totals). What is
  booked has not changed.
- Two database logins that 0.6.0 let through now fail closed (calls: `ledger_unavailable`; at start,
  `serve` does not start): with a token expired by the host's clock and no other in hand, and after a failed connect when the new identity
  client cannot be made, gives no usable token or is for another identity, and the token in hand has
  expired or there is none. Check the host's clock and its identity endpoint (see Fixed, T-IDN-09).
- To change the cloud identity of a running gateway on purpose (another service account, another AWS
  source), restart it: except with Entra ID, the identity first used is kept, as far as it can be
  compared (ADR-0038). A Vertex service account key given as a `file:` reference takes over on
  `SIGHUP`.

### Changed

- **A start-up warning for Entra ID.** When a routed model uses `credential: entra`, or the ledger
  `ledger.backend.auth: {kind: entra}`, and the environment variable `AZURE_TOKEN_CREDENTIALS` does
  not name exactly one kind of credential (`dev` and `prod` are groups), `check-config` and `serve`
  print one warning (library mode logs it for the models). azure-identity does not say which
  identity answered, so a sign-in replaced after a rejection can otherwise move to another one on
  the same host. Set it to the kind the host uses (`ManagedIdentityCredential`,
  `WorkloadIdentityCredential` or `EnvironmentCredential`). Nothing is refused and the exit codes
  are unchanged ([operations](docs/operations.md#rejected-cloud-credentials), ADR-0038).

### Fixed

- **Regression of 0.6.0:** with Azure signed in through Entra ID, one caller's 401 or 403 could make
  other callers' calls fail. 0.6.0 (#140) emptied the token cache on every Azure 401 and 403; a call
  that had just waited for a token then found none and got `500 internal_error`, charged 0.
  Affected: Azure OpenAI and Azure Speech with `auth: bearer_token` and Entra ID (`credential:
  entra`, or a hand-built `Deployment` with no credential). API keys and static bearer tokens are
  not affected. Until you upgrade, use `auth: api_key` on those deployments. A failed call was never
  sent, so a client can retry it, which helps unless rejections keep arriving. On Bedrock the same
  window (older than 0.6.0) did not fail the call, but could put a credential lookup on the event
  loop. An error answer no longer takes a credential away from any call; it has a replacement
  fetched beside it, on a thread of its own, which takes over only if it can do the same job: a
  usable token, and, except for Entra ID, the same identity (ADR-0038, T-IDN-06, T-IDN-07).
- **0.6.0 claimed a recovery that did not happen.** Its notes and documents said that after a 401 or
  403 the next call fetches a new Entra token, and the Bedrock adapter said the same of AWS
  credentials. Neither was so with the real SDKs: azure-identity and botocore returned the rejected
  credential from their own caches until it neared expiry (the test used a fake without one). A 401
  (Bedrock: also a 403) now replaces the credential through a new SDK object, in the background, at
  most once in 30 seconds; Vertex AI, which did nothing on a 401, does the same, and the database
  logins of `ledger.backend.auth` do it when a connect fails. Where the identity endpoint has its
  own cache (Azure managed identity, the Google, EC2 and ECS metadata endpoints, `az`) the gateway
  cannot force a new credential; the documents now say so and what to do
  ([operations](docs/operations.md#rejected-cloud-credentials), ADR-0038, T-IDN-01, T-IDN-08).
- A failed token refresh no longer fails calls while the token in hand has not expired (Azure,
  Vertex AI, database logins), and a provider token is then fetched again after 30 seconds instead
  of on every call. An empty or already expired database token falls back to the one in hand
  (T-IDN-09). Two database logins that 0.6.0 let through now fail closed: an expired token, by the
  host's clock, with none in hand; and, after a failed connect with no unexpired token in hand, one
  whose new identity client cannot be made, gives no usable token or is for another identity (the
  next login works).
  A Vertex AI key that was rotated out is dropped from memory, once its last token has
  expired, at the next token refresh, new key or 401, instead of being kept until a restart.
- A call that was still running when a sweeper charged its hold reported its usage cost in
  `X-Spendgate-Cost` and in a stream's cost comment, while the ledger kept the larger swept hold; a
  call that would have been free reported zero. When the ledger answers the close, the header, the
  comment, library mode's reply, the `call` log line and `spendgate_spend_nano_total` now report the
  charge the ledger kept, `charged` on a `spendgate.internal` line is `true` for a hold swept before
  its release, and `SettledEvent.released` and the settle span's `spendgate.released` are `False` for
  it. When the ledger does not answer, there is still no header and no comment, and the log line and
  the metric still carry what the gateway decided to charge. What is booked has not changed.
  **If you read the header as the usage cost** (to bill usage through, for example), it can now be
  higher after a sweep, and an error reply (a 4xx or 429) can carry a cost above zero: use
  `usage_cost_nano` in `GET /admin/v1/calls/{request_id}` (null when no usage was reported), or
  `spendgate usage --basis usage`; through the admin API both need a key with `usage:read` (#124,
  pen test SG-PT-06, M-04, ADR-0037).
- The daily price watch no longer fails on one passing error of a provider's price list: the AWS,
  Azure and Google importers try a 408, a 429, a 5xx or a dropped connection again, four times at
  most, and the error names the HTTP status. A page that keeps failing still fails the run (#149).
  A page that ends before the length its server announced is no longer taken for a whole one; cut
  short, Google's locations page could have dropped Regions from a proposed Vertex block. Maintainer
  scripts only: the proxy fetches no prices at runtime.
- Documentation that had drifted from the code; no behaviour changes. The admin OpenAPI: `status`,
  `usage` and error fields, `allowed_models` (`null` means every routed model, an empty list is
  refused) and the default of `strict_overrun` (`defaults.strict_overrun`). The wire protocol: the
  reasons of `forbidden` (`no_budget`, `scope_disabled`) and Azure OpenAI speech. Also metric names
  and labels, `usage --by` and `--tag`, the catalog override key, readiness warnings, the telemetry
  sentence of SECURITY.md (an alert webhook or OTLP export you configure does send data) and stale
  versions and counts. Three tests hold commands quoted in the guides, quoted metrics and two
  admin responses to the code.

## [0.6.0] - 2026-11-30

A hardening release with fixes from the penetration test of 0.4.0. Several defaults get stricter.
Known issues from that test that are not fixed here: #124, #125, #126 and #127.

**Added on 2026-12-01: two things these notes left out.**

- **Azure with Entra ID: regression.** On Azure OpenAI and Azure Speech deployments with `auth: bearer_token` and
  Entra ID (`credential: entra`), one caller's 401 or 403 from Azure can make another caller's call fail with
  `500 internal_error`. Such a call is not sent and is charged 0; a retry works unless rejections keep arriving. These notes also say that
  after a 401 or 403 the next call fetches a new token: with the real azure-identity library it gets the same
  token back from that library's own cache. Until a fixed release, use `auth: api_key` on those deployments, or do
  not upgrade to 0.6.0. Going back to 0.5.0 is not a drop-in: it refuses `credential: entra`. API keys and static
  bearer tokens are not affected.
- **Known issue #147:** the provider error codes the circuit breaker reads (ADR-0033, below) were merged without
  being checked against the providers' documentation.

**Upgrading from 0.5.0:** no migration is needed, but seven things can change what a running gateway
does.

- **A model only on its own endpoints.** A chat model sent to `/v1/embeddings` or `/v1/audio/speech`,
  an embedding, speech or transcription model sent to chat or Responses, and the like, are refused
  `invalid_request` (400, `param` `model`) instead of being forwarded (ADR-0033).
- **What opens the circuit breaker.** A provider 403 or 404 counts only when its error code says the
  gateway's key, account or model is wrong. A misconfiguration reported without such a code fails
  each call with `502 upstream_unavailable` instead of opening the breaker (ADR-0033).
- **Vertex Regions must be priced.** A Vertex AI route (`google` with `auth: bearer_token`) whose
  `region` no catalog entry of its model lists now stops `check-config` and `serve` (exit 3) instead
  of starting with a warning. Use a Region the error lists (`global`, `us` or `eu` for Gemini 4
  Carbon, for example) or price yours in a `catalog.paths` file (ADR-0034).
- **Bootstrap without a terminal.** A `spendgate migrate --bootstrap` run without a terminal on
  stderr (a Kubernetes Job, CI, a Compose service) whose config declares a key that does not exist
  yet now exits 2 and creates nothing. Add `--secrets-file PATH` on a volume only the operator reads,
  or create the keys once from a terminal. Runs that create no key are unchanged (ADR-0032).
- **Azure Speech credentials.** An `azure_speech` provider or deployment with `auth: bearer_token`
  and a secret reference as its `credential` now stops `check-config` and `serve` (exit 3), naming
  the field. That credential was never used (Azure Speech always signed in with
  `DefaultAzureCredential`): replace it with `credential: entra` and the gateway behaves as before
  (ADR-0035).
- **Trace context.** With tracing on (`observability.otel.enabled`), a caller's `traceparent` is no
  longer continued: each call starts its own trace, the sampler alone decides whether it is traced,
  and the provider sees the gateway's trace id, not the caller's. To keep the gateway's spans inside
  your callers' traces as before, set `observability.otel.trust_inbound_context: true` (ADR-0036).
- **Expiry of replaced keys.** `PATCH /admin/v1/keys/{key_id}` can no longer clear or extend the
  expiry of a key that was rotated out or has expired (409 `conflict`). Keys revived that way before
  upgrading keep working: find and revoke them (see Fixed).

### Added

- Release images are published for `linux/arm64` as well as `linux/amd64`, so they run on Apple Silicon
  and other arm64 hosts without emulation (#123; reported, with the fix, by @joaolsg).
- A contract test (T-CLK-04) races holds, settles, releases, expiries and late settles from eight
  processes across a UTC day and month boundary, on SQLite and Postgres, with clocks either side
  of midnight. It checks that each charge is booked once, in the period its hold was made in, that
  `held` returns to zero, that the new period's cap stays exact while old holds settle into the old
  one, and that each budget alert is reported once.

### Changed

- **An inbound `traceparent` is ignored unless trusted.** New setting
  `observability.otel.trust_inbound_context` (default `false`). Off, every call starts a new root
  trace: a caller can no longer force its call to be traced (with a parent-based sampler, a sampled
  `traceparent` used to win even at ratio 0) or keep it out of the operator's traces, and its trace
  id no longer reaches the provider, which still gets a `traceparent` naming the gateway's forward
  span. On, the behaviour of ADR-0019 holds ([operations](docs/operations.md#metrics-and-logs),
  ADR-0036, pen test T-083, #142, T-OBS-05).
- **A model is sent only to endpoints of its catalog mode.** A chat model on `/v1/embeddings` or
  `/v1/audio/speech`, an embedding, speech or transcription model on chat or Responses, and the
  like, are refused `invalid_request` (400, `param` `model`) before anything is held or sent. They
  used to be forwarded with an input-only hold, and the provider answered them with a 4xx (or, behind
  an OpenAI-compatible `base_url` that serves both, billed them above the hold). The text modes
  (chat, responses, messages) stay one family: each provider adapter decides which text endpoints
  it carries (ADR-0033, T-DOS-06).
- **What opens a deployment's circuit breaker.** A provider 403 or 404 now counts towards it only
  when the provider's own error code says the gateway's key, account or configured model is wrong
  (for example OpenAI `invalid_api_key` or `model_not_found`, Azure `DeploymentNotFound`, Anthropic
  `authentication_error`, Google `API_KEY_*`, Bedrock `AccessDeniedException`; the ADR lists each
  adapter's codes). Any 401, 5xx, 408 or connection failure still counts, so a bad provider key
  still opens the breaker and moves traffic to the next deployment. A Google bad-key answer, which
  arrives as a 400, now counts too. A misconfiguration reported as a 403 or 404 without such a
  code no longer opens the breaker: each call to it fails at once with `502 upstream_unavailable`,
  charged 0 ([operations](docs/operations.md#provider-failures-and-the-circuit-breaker),
  ADR-0033).

### Fixed

- Azure OpenAI could not use Entra ID from the config file, and Azure Speech ignored its bearer
  `credential` (#141, pen test SG-PT-16). `azure_openai` with `auth: bearer_token` and no
  credential was refused at load, and with one the value was sent as a static token, so `serve`
  never signed in with the host's managed or workload identity. The new `credential: entra`, on an
  `azure_openai` or `azure_speech` provider or deployment with `auth: bearer_token`, signs in with
  `DefaultAzureCredential` (the `azure` extra), as `adc` does for Vertex AI; it is refused for any
  other provider or auth mode. A static bearer token for Azure OpenAI still works as before. An
  Azure Speech bearer credential other than `entra`, which used to be silently ignored, is refused
  at load (see Upgrading above;
  [operations](docs/operations.md#azure-with-entra-id), ADR-0035).
- Azure Entra ID tokens (Azure Speech with `auth: bearer_token`, and the Azure OpenAI Entra path)
  were kept after the provider rejected them, refetched on every call when short-lived, and
  refetched on the event loop when the identity endpoint handed out an already-expired one (#140,
  pen test SG-PT-15). After an Entra revoke or rotation every Azure call failed with `502
  upstream_unavailable` until 5 minutes before the old token's stated expiry (often 24 hours) or a
  restart; a token with under 5 minutes of life cost one identity round trip per call; and with a
  slow identity endpoint, one Azure call stalled every other tenant's calls. Now a provider 401 or
  403 drops the cached token and the next call fetches a new one in a worker thread, as Bedrock
  does with its credentials; building the request never fetches a token (with none ready the call
  fails closed, `500 internal_error`, nothing sent); a token whose expiry is not in the future is
  refused and logged (`error_class: ExpiredTokenError`); and a token is reused until the smaller
  of 5 minutes and half its lifetime before it expires. Money was never at risk: each rejected call
  was charged 0 (T-IDN-01 to T-IDN-05,
  [operations](docs/operations.md#azure-with-entra-id)).
- `PATCH /admin/v1/keys/{key_id}` with `"expires_at": null`, or a later `expires_at`, brought back a
  key that a rotation had replaced or that had already expired, so its old secret spent again and a
  rotation done because a secret leaked could be undone by one call. On such a key the expiry can
  now only move earlier; clearing or extending it is refused with `conflict` (409), and the rest of
  that request body is not applied. Expiry on any other key can still be set, moved or cleared. A
  key revived this way before upgrading keeps working: look for `key.update` audit rows whose
  `expires_at` went from a time to `null` or later, and revoke those keys.
- A stream whose kill-switch and session facts could not be read from the ledger, between the hold
  and the stream start, ran unwatched: a kill switch or the session's `max_seconds` could no longer
  stop it (its cost stayed bounded by the hold). The read is now retried once at once, both tries
  within the hold's 10-second bound; if it still fails the call is refused `ledger_unavailable`
  (503, `Retry-After: 5`) before any provider contact and its hold is released at 0. Each failed
  read is logged as an internal error with `where=pipeline.watch` (pen test H-34, T-BLK-07).
- A Vertex AI deployment in a Region the catalog does not list was held and booked at the Gemini API
  price, about 10% below what Vertex bills (`gemini-4-carbon` in `us-central1`: 4.00 / 20.00 instead
  of 4.40 / 22.00 USD per million tokens). For `google` ids the region-less entries are the Gemini API
  prices, a different product, and lookup fell back to them (ADR-0028, point 3). A route with a Vertex
  deployment is now priced only by entries that list its Regions: start-up refuses an unlisted Region,
  naming the route, the Region and the Regions listed, and a call gets `model_not_priced` while no
  such entry is in force. Other providers and the Gemini API keep the region-less fallback and its
  warning (ADR-0034).

### Security

- `spendgate migrate --bootstrap` no longer prints key secrets into logs. It printed each new
  key's secret to stderr whatever stderr was, so an unattended run put the secrets, admin keys
  included, into log storage. It now prints a secret only when stderr is a terminal. The new
  `--secrets-file PATH` writes the new keys as JSON lines (name, kind, scope, secret) to a new file
  created 0600 with `O_EXCL`, never over an existing file or through a symlink, and prints only
  the names and scopes. Without a terminal or the flag, a run that would create a key exits 2
  before writing any bootstrap row (ADR-0032).
- Bootstrap checks every configured key before it writes any row, so an error in a later key no
  longer leaves earlier keys created with secrets nobody saw.
- One key could cut every other key and org off a shared deployment, for free. Every provider 401,
  403 or 404 counted towards the deployment's circuit breaker, and a caller could cause a 403 on
  purpose: a chat alias sent to `/v1/embeddings` was forwarded, and OpenAI answers it with an
  unbilled 403. Four such calls opened the breaker, and every caller routed to that deployment got
  `503 upstream_unavailable` for `routing.cooldown_seconds`, as often as the attack was repeated.
  An ElevenLabs `voice_not_found` 404, for a voice the caller names, did the same. Both triggers
  are closed by the two changes above (ADR-0033, T-DOS-05). Availability only: no money was at risk.

## [0.5.0] - 2026-11-27

A security release. Upgrade every gateway: four advisories are fixed (below), and budget-warning
webhooks are delivered again.

**Upgrading from 0.4.0:** no migration is needed, but four things can change what a running gateway
does.

- **Every key needs a real budget on its scope chain.** A session's own budget no longer counts as
  one. If a key's only limit was `session_defaults` `budget_nano`, every call on it, with or without
  `X-Spendgate-Session`, is now refused `forbidden` (`no_budget`). Before upgrading, add a budget on
  the key's scope or an ancestor (`spendgate budgets set <scope> --cap ...`); session budgets keep
  narrowing it (ADR-0030).
- **Session budgets need `budgets:write`.** An admin key with `keys:write` but not `budgets:write`
  can no longer create keys with a session budget or a looser new-session bound, nor raise them;
  lowering still needs only `keys:write`. Rotating a killed key now yields a killed key: lift the
  switch first if you meant to hand out a working replacement (ADR-0030).
- **Some audio uploads are refused.** Transcription files are measured by counting their audio
  (ADR-0029). MP4 audio other than AAC, WAV other than PCM, float, A-law or mu-law, WebM/Matroska
  audio other than Opus or Vorbis, and files whose headers disagree with their contents are refused
  `invalid_request` (`param` `file`) instead of measured.
- **Token-billed transcription entries need an output ceiling.** A custom catalog entry with `mode:
  transcription` and an output meter (`output_per_mtok`, `reasoning_per_mtok` or
  `audio_output_per_mtok`) needs `limits.max_output_tokens`, or the catalog does not load. Holds for
  these models grow by that limit at the output price (ADR-0031).

### Security

- Transcription holds could be far below the provider's bill (GHSA-746r-67rq-v763). For FLAC,
  MP4/M4A, Ogg, WAV and WebM uploads the duration was read from fields the file declares about
  itself, which the caller controls, while the provider bills the audio it decodes. A file whose
  header understated its length was held at a small fraction of its cost, so calls could be admitted
  on budgets that could not pay for them; the full charge was booked afterwards as overrun. The
  duration is now counted from the audio itself (packets, frames, sample tables, PCM bytes), a
  declared length can only raise it, and a size check refuses files holding more audio than their
  counted length can carry (ADR-0029, money rule M-16). Affects every release since 0.1.0. Until
  upgraded, do not allow transcription models on keys used by untrusted callers.
- A session budget no longer counts as a budget (GHSA-wwcc-q273-7g4j). Admission admitted a call
  when the only budget on its key's scope chain was the session's own budget, which comes from the
  key's `session_defaults` and could be set with `keys:write` alone. An admin key with only
  `keys:write` could therefore create a scope with no budget and a key whose sessions had a large
  budget, and spend without limit by naming new sessions. A call is now admitted only when a budget
  on a non-session scope of the key's chain applies; otherwise it is refused `forbidden` with
  `details.reason` `no_budget`. Setting or raising `session_defaults.budget_nano`, or raising
  `max_new_sessions_per_hour` or setting it to `null`, now also needs `budgets:write` (M-17,
  ADR-0030).
- Rotating a key no longer lifts its key kill switch (GHSA-wwcc-q273-7g4j). A `key` kill switch now
  applies to the key and to every key that replaces it by rotation, open streams included; lifting it
  lifts it for all of them. A key switch stops a credential, not a scope: a `keys:write` holder can
  still create a new key on the same scope, which a `scope` switch stops (M-18, ADR-0030).
- Token-billed transcription (Azure OpenAI gpt-4o-transcribe, gpt-4o-mini-transcribe,
  gpt-4o-transcribe-diarize) now holds its transcript (GHSA-hcm8-vrj6-w6jx). The hold covered only
  the audio and the prompt, so every call could settle above it by up to the model's output limit.
  The hold now takes the entry's `limits.max_output_tokens` in full, whatever the key sets, because
  no transcription request field bounds the transcript; the bundled entries carry OpenAI's 2,000
  tokens (M-19, ADR-0031).
- `max_new_sessions_per_hour` is enforced under concurrency on PostgreSQL (GHSA-773v-hmv2-87vp).
  Concurrent calls opening new sessions on one key could each pass the hourly count and create more
  sessions than allowed. New-session admission now locks the key row before counting. SQLite was not
  affected (M-20, T-SESS-10).
- `spendgate serve` writes no HTTP access log. uvicorn's access log recorded each request target with
  its query string, where some clients put a key; each call's own JSON line replaces it, and
  uvicorn's start, stop and error lines stay on stderr (T-LOG-05).
- Container image: glibc (`libc6`, `libc-bin`) is upgraded to Debian's fix for CVE-2026-18374,
  CVE-2026-19499, CVE-2026-19542 and CVE-2026-5435, which the pinned `python:3.13-slim` digest
  predates.
- The daily price watch reads the Google Pricing API key from the `price-watch` environment, which only
  `main` may use, instead of a repository secret: a workflow changed on another branch can no longer
  read it, even when started by hand (#109).

### Fixed

- Budget-warning webhooks are delivered again. Since 0.2.0, `spendgate serve` counted every warning
  as `spendgate_alert_webhooks_total{result="dropped"}` and posted none: uvicorn reconfigured logging
  at start, which closed the webhook handler, and the handler took that as its own "stopped" flag.
  The flag has its own name, and `serve` no longer lets uvicorn reconfigure logging. If you alert on
  `dropped`, as `docs/operations.md` recommends, you saw this; the ledger and `spendgate status` were
  always right.

## [0.4.0] - 2026-11-27

**Upgrading from 0.3.1:** no migration is needed, but three things can change what a running gateway does.

- **One route, one price.** A route whose deployments' Regions resolve to different catalog entries no
  longer starts (exit 3, naming the route and the Regions; see Changed). Split such a route into
  separate models. With the bundled catalog this can affect: Vertex AI routes that mix the `global`
  endpoint with regional or multi-region ones; and Bedrock routes that span Regions AWS prices
  differently. The new Azure OpenAI entries use new ids (`azure_openai/global.`, `datazone.` and
  `regional.<model>`), so no existing Azure route is affected.
- **Region-scoped prices need `region`.** A deployment is priced by a Region-scoped entry only when its
  `region` is set (Vertex deployments always have one; set it on Bedrock and Azure deployments). Of
  the Bedrock ids bundled before, only `global.anthropic.claude-sonnet-5-5` became Region-scoped: AWS
  lists no global price for it in ap-northeast-1 and ap-northeast-3, so it is refused there. Every
  other bundled price is unchanged.
- **Vertex is priced as Vertex.** A Vertex deployment is now charged Google's Vertex list price for its
  Region instead of the Gemini API price, and Vertex refuses Gemini 2.5 Pro, 2.5 Flash and 2.5
  Flash-Lite, which Google retired on Vertex on 2026-10-20.

### Added

- Bedrock prices for every text model the Converse adapter can serve, generated by a new maintainer
  importer, `scripts/bedrock_prices.py`, from the AWS Price List bulk API (offers
  `AmazonBedrockFoundationModels` and `AmazonBedrock`, all Regions) and a reviewed table of what the
  price list does not say (`scripts/bedrock_models.yaml`: model ids, inference profiles and their
  source Regions, limits and retirement dates, from AWS's model cards). 84 models and 171 catalog ids:
  Claude 4.x and 5.x, Amazon Nova, Meta Llama 3 and 4, Mistral, DeepSeek, Qwen, OpenAI GPT-5.x and
  GPT-6.x and gpt-oss, Gemma 3, MiniMax, Moonshot Kimi, NVIDIA Nemotron, Writer Palmyra and Z.ai GLM,
  each under every profile AWS offers it in (`us.`, `eu.`, `apac.`, `jp.`, `au.`, `ca.`, `in.`,
  `us-gov.`, `global.`) and in-Region. Where the price depends on the Region the call is made from,
  each price is its own Region-scoped entry (ADR-0028). `--check` exits 1 when the bundled block no
  longer matches the Price List, for the daily price job (#109); `docs/catalog-how-to.md` section 7
  lists the models and how to run it. Models left out (no Converse, no documented output limit,
  bedrock-mantle prices only, retired) are listed with their reason in the table. Before this, every
  Bedrock model but the current Claude ones was refused as `model_not_priced` (#105).
- `scripts/litellm_prices.py diff` compares an id with Region-scoped entries by the Region price that
  agrees with LiteLLM, else the cheapest (so a price of ours below LiteLLM's still fails), and its
  allow-list accepts a LiteLLM long-context rate the provider does not bill (`long_contexts`,
  `not_offered`).
- Prices for every current model the `openai`, `anthropic` and `google` (Gemini API) adapters serve,
  read from each provider's own pricing, model and deprecation pages on 2026-11-26 and cross-checked
  with LiteLLM (no price differs). Anthropic: 16 more Claude models, from Opus and Sonnet 5.5 to
  Haiku 4.5, including the Mythos models for verified organisations. OpenAI: 28 more chat and
  Responses models (GPT-6.2 Astra and Sol down to GPT-4o mini and o3), `text-embedding-3-large`,
  `text-embedding-ada-002`, and `tts-1` and `tts-1-hd`, the first OpenAI speech models with a price.
  Gemini API: 13 more text models, among them Gemini 4 Argon, Neon and Hydrogen and Gemini 3.8 Flash,
  with their announced price changes (Argon doubles on 2026-12-01, 3.8 Flash and 3.6 Flash on
  2027-01-01) as dated entries. Models the providers have scheduled for shutdown carry that date and
  are refused from it (Gemini 2.5 Pro and 2.5 Flash on 2026-12-01, for example). Each catalog comment
  lists the models left out and why, such as `gpt-5.6-sol`, whose promotional price ends on 2026-11-30
  with no later price published. Before this, these models were refused as `model_not_priced` (#108).
- Region-scoped prices: a catalog entry may list the deployment Regions it prices (`regions: [...]`), and
  prices only those. The deployment's `region` picks the entry; every other Region, and a deployment
  without a `region`, takes the region-less entry. Entries of one id and date must not list the same
  Region. The call row's `price_id` gains `~<region>` when a Region-scoped entry priced the call
  (`azure_openai/gpt-x@2026-11-01~swedencentral`); the ledger schema is unchanged. `check-config`,
  `serve` and library mode warn about a deployment Region that no entry of its Region-scoped id
  lists, naming the Regions the catalog does list, so a misspelt Region is visible at start.
  `docs/catalog-how-to.md` section 8 shows how to write one (ADR-0028, #103).
- Vertex AI prices for the 20 Gemini models the `google` adapter serves on Vertex (`auth:
  bearer_token`), in every Region Google sells each one: 34 Region-scoped entries with the same ids as
  the Gemini API (`google/gemini-4-neon` and so on), so a Vertex deployment (which always has a
  `region`) takes the Vertex price and the Gemini API keeps its own. The global endpoint (`global`) and
  the non-global endpoints (`us`, `eu` and the regional ones, 10% dearer for Gemini 3 and later) have
  separate entries. Gemini 3.5 Flash, 3.7 Flash and the Cyber variants of Gemini 4 and 3.8 Flash are
  priced on Vertex only. Prices are Google's list prices from the Cloud Pricing API: where Google gives
  a promotional price as credits back (Gemini 4 Carbon and Argon, 3.8 Flash, 3.6 Flash, Robotics-ER 2),
  the hold and the charge use the list price. Vertex retirement dates from Google's model pages are
  `deprecation_date`s (2.5 models on 2026-10-20, 3.6 and 3.7 Flash on 2027-01-28). The maintainer
  importer `scripts/vertex_prices.py` generates the block from the Pricing API and Google's endpoint
  locations page, refuses any Gemini SKU it cannot classify, and `--check` reports drift for the
  daily price-watch job. `docs/catalog-how-to.md` section 11 shows a Vertex config (#107).
- `spendgate catalog draft --like <catalog id> --as <catalog id> [--multiplier <m>] [--regions <slug,...>]
  [--region <slug>] [--config <file>] --out <file> [--force]` prices a model the catalog lacks like one
  it has, of the same provider: it copies the entry in force today (and any scheduled price after it),
  multiplies every meter by `m` (a decimal of at least 1, default 1; exact, never rounded) and writes an
  override entry marked `verified: false` whose note names the copied entry. `--regions` scopes the
  stand-in to those Regions (`regions:`); `--region` picks which price of a Region-scoped `--like` is
  copied. Like `catalog import`, it never overwrites `--out` without `--force` and loads the result
  before writing. `docs/catalog-how-to.md` section 9 (ADR-0028, #104).
- Azure OpenAI prices for every deployment type and Region Azure sells them in, generated from the
  public Azure Retail Prices API by a new maintainer script, `scripts/azure_prices.py` (#106). 46
  models the `azure_openai` adapter serves (GPT-6.2 down to GPT-4o mini, `gpt-chat-latest`,
  `gpt-oss-120b`, three embedding models, four transcription models and `tts`/`tts-hd`) get 103 new ids,
  one per deployment type: `azure_openai/global.<model>`, `azure_openai/datazone.<model>` and
  `azure_openai/regional.<model>`, in 156 entries over 42 Regions. Where Azure charges different prices
  in different Regions (89 entries, most Data Zone and Regional deployments), each price is scoped to its
  Regions and a Region Azure does not list is refused rather than charged another Region's price.
  Limits come from Microsoft's models page and shutdown dates from its retirement schedule. Batch,
  Priority, Flex, provisioned, fine-tuned, Realtime, image and audio chat meters, the 12-hour cache write
  and retired models are not imported, nor is `gpt-5.6-sol`, left out like `openai/gpt-5.6-sol` while
  OpenAI's price is promotional. The script refuses any Azure OpenAI meter name it cannot
  classify, and `--check` (exit 1 on drift) is ready for the daily price-watch job. The hand-written
  bare ids (`azure_openai/gpt-6-luna` and the others) are unchanged. See "Azure OpenAI: which catalog
  id" in docs/catalog-how-to.md.
- A daily price watch for maintainers (ADR-0028 point 6): `.github/workflows/price-watch.yml` runs the
  Bedrock, Azure OpenAI and Vertex AI importers on fresh provider data every day and, when their
  generated catalog blocks change, opens or updates one pull request (`prices/daily-watch`) listing the
  ids each importer added, changed or removed, with the LiteLLM diff summary. It never merges; an
  importer that refuses its data fails the run and nothing is proposed. The proxy still fetches no
  prices at runtime. `scripts/price_watch.py` and `make price-watch` do the same by hand. See "How
  prices stay current" in docs/catalog-how-to.md.

### Changed

- One route, one price: `check-config` and `serve` refuse (exit 3) a route whose deployments resolve to
  different catalog entries, today or from a later `effective_from`, naming the route and the Regions.
  Until now the hold and the charge silently used one price for every deployment of a route; route
  differently-priced Regions as separate models (ADR-0028, #103).
- Gemini API: Gemini 4 Carbon and Gemini 4 Argon are charged their billed list price ($4 input,
  $0.20 cached, $20 output per MTok) from 2026-11-26, not the $2 / $0.10 / $10 the pricing page shows
  through 2026-11-30. The Gemini API billing SKUs (Cloud Billing service `AEFD-7695-64FA`) list the
  full price and the promotion is paid as credits back, so the lower price would undercharge. The
  2026-12-01 entries already had this price (#107).
- Catalog overrides now merge by `id`, `effective_from` and `regions`: an override with a different set of
  `regions` adds an entry instead of replacing the region-less one, and one whose Regions overlap another
  entry of the same id and date is a load error.
- The `model_not_priced` refusal and the `check-config` error for an unpriced route now say how to
  price the model: an override file in `catalog.paths`, or a stand-in from `spendgate catalog draft`.
  The code, status and the leading `<provider>/<model>: <reason>` of the message are unchanged (#104).

### Fixed

- Azure OpenAI `gpt-4o-transcribe` was refused from 2026-10-15; Microsoft's retirement schedule (last
  updated 2026-11-18) retires it on 2027-02-26, so it is priced until then. The retirement dates
  Microsoft now confirms are set on the bundled Azure entries (gpt-6-astra, gpt-6-luna, gpt-6.1-sol,
  gpt-6.1-terra, gpt-transcribe, gpt-live-transcribe) (#106).

## [0.3.1] - 2026-11-26

**Upgrading from 0.3.0:** no migration and no config change is needed. On Bedrock you can now name the
inference profile you call as the catalog id (`bedrock/eu.anthropic.claude-haiku-5-5`, `bedrock/global.…`)
instead of mapping the bare id with `model:`; `docs/catalog-how-to.md` section 7 lists them.

### Added

- Bedrock prices for every geography AWS offers the current Claude models in: an entry per inference
  profile for Haiku 5.5 (`us.`, `ca.`, `eu.`, `au.`, `jp.`, `global.`), Sonnet 5.5 (`us.`, `ca.`, `eu.`,
  `au.`, `global.`), Opus 5.5 (`us.`, `eu.`, `au.`, `jp.`, `global.` and in-Region in eu-west-2) and
  Fable 5.2 (`us.`), from the AWS Price List read for all 35 Regions. Sonnet 5.5 and Opus 5.5 on Bedrock,
  and any profile outside the US, were refused as `model_not_priced` before. `docs/catalog-how-to.md`
  says which id to use per geography (#100).

- Live smoke test of AWS Bedrock (eu-west-1, Claude Haiku, Sonnet and Opus 5.5 through `eu.` inference
  profiles), recorded in `docs/reviews/live-smoke-v0.2.md`: plain, streamed and tool calls all pass and
  the Haiku charges match the catalog to the nano-unit. The Bedrock contract tests now also run on
  answers recorded from the live API, including the raw event-stream bytes (#9).

### Fixed

- Bedrock: a provider 401, 403 or 404 (`AccessDeniedException`, `UnrecognizedClientException`,
  `ResourceNotFoundException`: the gateway's own AWS credentials, model access or model id) is
  `upstream_unavailable` (502, provider named), as protocol.md 4.2 rule 1 says and every other
  adapter does. It was a 500 `internal_error` ("The provider rejected the gateway."), which reads as
  a gateway bug and which SDKs retry. The charge (0, nothing processed) is unchanged.

## [0.3.0] - 2026-11-25

**Upgrading from 0.2.x:** no migration and no config change is needed. Pull the 0.3.0 images: the
0.2.0 images carry a vulnerable `libzstd1` (see Security). A `server.key_pepper` shorter than 16
bytes, which 0.2.0 already refused with a traceback, is now reported by `check-config` too.

### Added

- `docs/reviews/live-smoke-v0.2.md`: a live smoke test of OpenAI chat, Responses and embeddings,
  Anthropic, and Google (Gemini API and Vertex AI) through the gateway, every charge matching the
  catalog to the nano-unit. The contract tests of those adapters now also run on answers recorded
  from the live APIs, ids and signatures replaced with fakes (#9). AWS Bedrock is still to run.
- `deploy/compose/compose.admin.yaml`: an optional overlay that puts the admin API on an internal
  `admin` network which only a new `operator` service joins, so an operator container or a
  `/metrics` scraper can reach the admin port while the apps on `apps` cannot, by name or by
  address. Set `server.admin.listen: spendgate-admin:8081` with it; the default (loopback inside
  the guard's container) is unchanged. A perimeter test checks both sides
  ([ADR-0027](docs/adr/0027-admin-network.md), #11).
- ElevenLabs speech accepts `language_code` (ISO 639-1, two lowercase letters such as `pt`) on
  `POST /v1/audio/speech` and forwards it, so non-English read-aloud is spoken in the right
  language (#10). It takes effect only on models that support it, such as the v2.5 Turbo and
  Flash models; ElevenLabs ignores it on others, including `eleven_multilingual_v2`. An invalid
  value is `invalid_request` with `param: language_code`; OpenAI and Azure OpenAI speech still
  refuse the field ([ADR-0026](docs/adr/0026-elevenlabs-language-code.md)).

### Fixed

- Google: a provider 401, 402, 403 or 404 is `upstream_unavailable` (502, our key, billing or model
  config), as protocol.md 4.2 rule 1 says. A Gemini API account out of prepaid credit (402
  `RESOURCE_EXHAUSTED`) was reported to the client as `invalid_request` (400). The charge (0, nothing
  processed) is unchanged.
- A `server.key_pepper` shorter than 16 bytes is a configuration error naming the setting
  ("server.key_pepper: must be at least 16 bytes", exit code 3) for `check-config`, `serve`,
  `migrate` and every `--local` command. `check-config` used to report "configuration ok" and the
  others ended in a `ValueError` traceback (exit 1); nothing started either way. The pepper's
  value is never shown, and the key store still refuses a short pepper on its own.

### Security

- Every test id the threat model cites now has a test (review finding SR-10): new tests for
  attribution headers (T-ATTR-01..03), the overrun metric (T-CAT-04), a clock jumping back and
  forward across midnight (T-CLK-01), holds of a crashed instance (T-HOLD-02), a flood of holds
  from one key (T-HOLD-03), key material, prompts and answers kept out of the ledger and error
  bodies (T-LOG-02, T-LOG-03), metric labels (T-OBS-02) and provider redirects (T-SSRF-02), plus
  Docker tests for the admin port (T-ADM-03) and the container's user, read-only root and
  capabilities (T-CTR-01, T-CTR-02). `tests/unit/test_threat_model.py` also fails when the
  threat model names a test file that does not exist.
- A flood of distinct well-formed fake keys still costs one ledger read each, with no per-peer
  throttle; this is now recorded as accepted risk R-06 (threat TH-20, finding SR-11), and a test
  (T-AUTH-06) pins that such a key costs that read and nothing else. The owner-versus-sweeper
  race test (CR-10) is recorded as closed: the two ordered tests force each order.
- Container image: `libzstd1` is upgraded to Debian's fix for CVE-2026-124851 (zstd information
  disclosure), which the pinned `python:3.13-slim` digest predates. The 0.2.0 images carry the
  vulnerable package; the 0.3.0 images ship the fix.

## [0.2.0] - 2026-11-25

**Upgrading from 0.1.x:**

- **Postgres: run `spendgate migrate` before starting 0.2.0** (or start it with `serve --migrate`,
  or set `ledger.auto_migrate: true`). `serve` no longer migrates a Postgres ledger at start and
  refuses with exit code 5 while the schema is behind
  ([ADR-0018](docs/adr/0018-migration-policy.md)). SQLite still migrates at start.
- Bounded defaults for agents ([ADR-0013](docs/adr/0013-safer-agent-defaults.md)): a key without
  its own `concurrency` admits 16 calls at once (`defaults.limits.concurrency`, also in library
  mode), and session defaults allow 60 new sessions per hour unless they set
  `max_new_sessions_per_hour`. An explicit `null` keeps either unlimited.
- New `calls.error_code` rows hold stable codes such as `read_timeout` instead of exception class
  names ([ADR-0022](docs/adr/0022-stable-error-codes.md)); queries matching the old names should
  also match the new ones.

### Added

- `docs/releasing.md`: how a release and a security release ship (tagging, the environment
  approvals, the advisory's private fork and its bypass merge), and how to merge a stack of pull
  requests.
- `spendgate catalog import --from-litellm <commit-sha> --out extra.yaml [--providers ...]`
  drafts a catalog override file from LiteLLM's `model_prices_and_context_window.json` at one
  pinned commit (https to raw.githubusercontent.com only, no redirects), or from a local copy
  with `--from-file`. Every entry is `verified: false`; models the installed bundled catalog
  carries are left out when the file is drafted. Entries with a non-finite or non-numeric
  value, a zero price, a long-context multiplier below 1, or no whole output ceiling are skipped
  one by one with a reason. An existing file is kept unless `--force`, which replaces it
  atomically. Nothing is fetched at serve time (ADR-0014). The mapping now lives in
  `spendgate.core.litellm` and `scripts/litellm_prices.py` uses it.
- `spendgate check-config` warns when a `verified: false` catalog entry supersedes a verified
  entry of the same id, for example a drafted entry for a model a later release bundles. Re-run
  the import or delete such entries after upgrading.
- `serve --migrate` and the config key `ledger.auto_migrate`, and expand/contract migrations: a
  migration marked `-- compatible_with_previous: true` is recorded as such
  (`schema_migrations.compatible`), and code starts on a schema exactly one such step ahead, so
  the previous release can run after an upgrade's migration. Postgres commits each migration on
  its own. A lint test checks new migrations (a Postgres `CHECK` needs `NOT VALID` and a later
  `VALIDATE`; a compatible migration may not be destructive or add a constraint). Upgrade and rollback runbook in
  [operations](docs/operations.md#upgrades-and-rollbacks); see
  [ADR-0018](docs/adr/0018-migration-policy.md).
- Cloud identity (#33). `credential: adc` for Vertex AI (`google` with `auth: bearer_token`)
  uses Google application default credentials (workload identity, the metadata server) instead
  of a service-account key. `ledger.backend.auth: {kind: rds_iam | entra | cloudsql_iam}` logs
  every new Postgres connection in with a short-lived RDS IAM, Entra ID or Cloud SQL IAM token
  instead of a password; the DSN then names the user and carries no password. Each kind uses the
  extra of its cloud (`bedrock`, `azure`, `google`): no new dependency or extra. See
  [cloud identity](docs/operations.md#cloud-identity) and
  [ADR-0017](docs/adr/0017-cloud-identity.md).
- `SIGHUP` re-reads `file:` secrets in a running `serve`, in a thread of its own (signals during a
  reload coalesce, and shutdown does not wait for a read stuck on a mount): provider credentials
  take effect for the next call, and a new database password for the next pooled connection (a DSN
  that changes anything but its password is refused and the old one kept). One `secrets_reloaded`
  log event names the config paths read and changed, never a value. See [rotating
  secrets](docs/operations.md#rotating-secrets).
- `ledger.pool_min`, `ledger.pool_max` and `ledger.pool_timeout_seconds` size the Postgres pool
  (defaults 1, 10 and 10 s, as before).
- `server.keep_alive_seconds` (default 75) and `server.graceful_shutdown_seconds` (default 30),
  passed to uvicorn on the data and admin listeners. Keep-alive was uvicorn's 5 s, below common
  load balancer idle timeouts. The drain after `SIGTERM` now ends at the deadline: calls still
  running are stopped and settled as cancelled (the full hold once sent, unless usage was seen)
  instead of waiting for the orchestrator's kill and the sweeper; their clients get uvicorn's
  plain 500 or a cut stream. A separate admin listener drains in parallel under the same deadline
  ([ADR-0015](docs/adr/0015-readiness-and-shutdown.md)).
- `deploy/compose/compose.yaml` sets `stop_grace_period: 50s` on the `spendgate` service, so
  Docker's 10 s default no longer kills the process in the middle of the 30 s drain.
- The operations guide states what a ledger outage or failover looks like per backend (calls are
  refused with `ledger_unavailable` until the ledger is back, no restart needed) and sizes the
  drain with the new settings.
- Key option `session_required` (`bootstrap.keys[].session_required` in the config,
  `session_required` on `POST` and `PATCH /admin/v1/keys`, shown on every key): a call on such a
  key without `X-Spendgate-Session` is refused with `invalid_request`
  (`param: X-Spendgate-Session`) before the rate limits are counted and before any hold, so an
  agent cannot leave its session limits behind by dropping the header. It needs
  `session_defaults` ([ADR-0013](docs/adr/0013-safer-agent-defaults.md)).
- `spendgate.local.guard(concurrency=...)`: the most calls each client admits at once (16 by
  default, `None` for no bound). With `config=`, the file's `defaults.limits.concurrency` sets it.
- `spendgate migrate --bootstrap` warns when a configured key already exists with other
  `session_required` or `session_defaults` than the config. Bootstrap stays create-only; change
  an existing key with `PATCH /admin/v1/keys/{key_id}`. After upgrading it warns for each existing
  key whose config has `session_defaults` without `max_new_sessions_per_hour`, since the config
  now means 60 there: PATCH the key to adopt the bound, or set `max_new_sessions_per_hour: null`
  in the config to keep it unbounded and silence the warning.
- Optional budget-warning webhook (`alerts.webhook`): `spendgate serve` posts each
  `soft_threshold`, `cap_breached` and `blocked` warning as JSON to one HTTPS endpoint (the log
  line's allowlisted fields plus `event_id` and `ts`), signed with HMAC-SHA256 in
  `X-Spendgate-Signature`. The URL and signing secret are secret references; the URL must be
  `https` (`http` only for localhost) and redirects are not followed. Warnings are queued off the
  request path in a bounded queue and posted by a background task with bounded retries and
  backoff, so a slow or failing receiver never delays or fails a call; deliveries, failures and
  drops are counted in `spendgate_alert_webhooks_total{result}`. See
  [operations](docs/operations.md#budget-warning-webhook) and
  [ADR-0016](docs/adr/0016-alert-webhook.md).
- Ledger health metrics at `/metrics`: `spendgate_ledger_latency_ms{op}` (hold, settle, release,
  lease renewal), `spendgate_ledger_errors_total{op}` (a hold past its deadline counts),
  `spendgate_ledger_unavailable_total`, the Postgres pool (`spendgate_ledger_pool_wait_ms`,
  `spendgate_ledger_pool_size`, `_in_use`, `_max`), `spendgate_sweeper_expired_total` (holds
  charged in full), `spendgate_unsettled_closes`, `spendgate_heartbeat_failures_total{step}` and
  `spendgate_gateway_overhead_ms` (time outside the upstream call). Labels are fixed sets in the
  code. Example Prometheus alert rules are in [operations](docs/operations.md#metrics-and-logs).
  See [ADR-0019](docs/adr/0019-otel-extra.md).
- Optional OpenTelemetry tracing: the `otel` extra and `observability.otel: {enabled,
  service_name}` (off by default). One span per hold, forward and settle, exported over OTLP/HTTP
  as the standard `OTEL_EXPORTER_OTLP_*` variables say; the request's `traceparent` is their
  parent and is passed on to the provider with the forward span. Span attributes are an allowlist
  (request id, catalog model, deployment label, endpoint, outcome, counts, `error.type`); no
  prompt, key, user, tag or session value, and no exception message. Enabled without the extra,
  `serve` warns at start and serves untraced. The base install keeps five runtime dependencies.

### Changed

- Safer defaults for agents ([ADR-0013](docs/adr/0013-safer-agent-defaults.md)):
  `defaults.limits.concurrency` is 16 when the config leaves it out (it was unlimited), also in
  library mode, where each `guard()` client now admits 16 calls at once unless `concurrency=`
  says otherwise (`concurrency=None` for no bound), and
  `session_defaults.max_new_sessions_per_hour` is 60 when a key's session defaults leave it out,
  in the config and the admin API (it was unlimited). An explicit `null` keeps either unlimited,
  and a key in an admin API response shows `max_new_sessions_per_hour: null` when unbounded, so
  sending back what a GET returned keeps it.
  Keys already stored keep the session limits they were created with. The example config has
  an agent key with `session_required` and these limits, and `how-money-is-protected.md` states
  the overrun bound at a cap crossing that the concurrency limit gives.
- `serve` no longer migrates a Postgres ledger at start: on a schema that is behind it refuses
  with exit code 5 and says to run `spendgate migrate` (or start with `serve --migrate`, or set
  `ledger.auto_migrate: true`). SQLite still migrates at start by default. The `--local` admin
  commands follow the same setting, and a ledger error at start is printed as one `error:` line
  instead of a traceback. The Compose and local guides run `migrate` before `up`.
- The `postgres` extra requires `psycopg-pool>=3.3.0` (already installed through
  `psycopg[pool]`): it reads the DSN and the login password per connection.
- Postgres ledger: a call makes 5 round trips to the database instead of about 46 (60 for a
  stream), so a hot budget row stays locked for less time. Statements that do not depend on each
  other go out together (psycopg pipeline mode), `BEGIN` and `COMMIT` ride on the first and last
  of them, `X-Spendgate-Budget-Remaining` comes back with the hold or the settlement instead of
  two or four `FOR UPDATE` reads per call, budget reports read without row locks, lease renewal
  is one statement for all holds, and pooled connections are no longer pinged before each
  transaction (a connection found dead before its `COMMIT` was sent is replaced and the
  transaction re-run). Money rules and the header's meaning are unchanged. See
  [operations](docs/operations.md#postgres-connections) and
  [the load review](docs/reviews/load-v0.1.md).
- `calls.error_code` holds stable, documented codes
  ([ADR-0022](docs/adr/0022-stable-error-codes.md)). Transport and stream failures
  are stored as `connect_error`, `read_timeout`, `write_error`, `remote_protocol_error`,
  `response_too_large`, `stream_malformed`, `stream_limit_exceeded` and so on instead of the
  exception class name (`ConnectError`, `ReadTimeout`, `StreamLimitExceeded`), which could change
  with an HTTP client upgrade. Stop reasons and gateway faults are `StopReason` and
  `AttemptError` enums in `core.failures`, so mypy rejects an unknown one. Every value is listed
  in [data-model](docs/data-model.md#callserror_code-values); existing rows keep their values,
  listed there as legacy. Charges are unchanged.
- Roadmap: adds per-instance budget slices, library mode on Python 3.12, per-end-user budgets
  keyed on `X-Spendgate-User`, weekly and rolling budget windows, a generic OpenAI-compatible
  provider, a read-only usage page and a public hold and settle API, each with why. Soft-threshold webhook alerts and OpenTelemetry tracing move to Done.
- Internal structure, no change in behaviour, config, error codes, headers, endpoints, logs or
  metrics: the ledger port is split into `MoneyLedger` (the eight calls the pipeline and the
  sweeper make) and `AdminLedger` (admin writes, keys and reads on top of it);
  `gateway.compose.build_gateway` is the one composition root, used by `serve` and by the
  integration test harness; OpenAI and Azure OpenAI share one wire module (`openai_wire`);
  `transport()` and `transport2()` share their runtime builder and stream wrappers; SQLite and
  Postgres decide pending migrations with one pure `pending_migrations`; the data app's POST
  routes come from `ENDPOINTS`.
- The size report (`scripts/lightweight_report.py`, `make size`) counts lines on the
  ruff-formatted text, formatted in memory, so packing arguments onto fewer lines no longer meets
  a size limit, and the module (400 lines) and function (50 lines) limits now fail it, as
  ADR-0007 states, instead of warning. `# fmt: skip` is allowed only on a table (a multi-line
  assignment of a list, tuple, set or dict display, or `frozenset` of one, holding only
  constants and names) at module or class level that shares no line with another statement; any
  other, and any `# fmt: off` region, fails the report. The 133 directives outside tables are
  gone. To keep every module within 400 formatted lines and every function within 50, code moved
  with no change in behaviour: the failover loop's results and refusals to
  `pipeline.forward_results`, the building of a `Pipeline`'s parts to `pipeline.assembly`, the
  settings types to `config.settings`, and two steps of `ledger.settle_flow` into helpers of
  their own.

### Fixed

- A Gemini answer whose parts carry no billed output (thought parts, empty texts, thought
  signatures) and no `candidatesTokenCount` is charged its real usage instead of the full hold.
  Gemini bills thoughts in `thoughtsTokenCount`, which such an answer must then carry when it
  shows thinking; any other part, including one of a kind the adapter does not know, still
  needs the candidates count, and content after the finish still makes the usage untrusted.
  Never an under-charge (M-13) (#67).
- `/readyz` no longer answers 503 while a global kill switch is engaged. The switch is shared, so
  every replica turned unready at once and load balancers dropped them all. Calls are still
  refused with `kill_switch` (503); the admin readiness detail lists the switch as a warning
  instead of a reason, and a failed read of it as the warning `kill_switch_probe_failed`
  (ADR-0015).
- The `http://`-only-for-localhost rule for a provider `base_url` reads the host the way the HTTP
  client does: a `?` or `#` ends the host part, so text after one is never taken for it, and a
  URL with whitespace or a non-printable character is refused.
- On Postgres, holds and releases on one session no longer deadlock. A release locked the budgets
  before the session row it refunds a step to, against the documented lock order (session row,
  then budgets) that holds follow, so concurrent calls on a session hit 40P01 retries, each
  costing Postgres's `deadlock_timeout`, until some ran out of retries and answered 503. Release
  now locks the session row first, in the same batch, with no extra round trip (#66).
- Provider throttling no longer turns into an outage (issue #36). A 429 without `Retry-After`
  cooled its deployment for the full `routing.cooldown_seconds` and then let one probe through,
  so in the load test's clean scenario (3% injected 429s) a fifth to a third of all calls were
  refused with `503 upstream_unavailable`; now none are. A busy 429 cools for its `Retry-After` as given
  (capped by `max_cooldown_seconds`; an HTTP-date or a `retry-after-ms` is now read too) or,
  without one, for a random 250 to 500 ms that doubles for each 429 in a row (up to
  `cooldown_seconds`) until a call sent after the throttle succeeds, and the deployment is open
  to every caller once that ends. A quota 429 or an unreadable
  `Retry-After` cools for `cooldown_seconds`. A call that finds every deployment cooling on a
  first busy 429 waits up to 1 s (plus its own jitter, inside its one hold, and only with a full
  1 s left before its deadline) for the soonest to come back; an escalated cooldown or a breaker
  opened on failures is never waited for. A busy cooldown keeps the breaker's failure window. A result
  that arrives while its deployment cools no longer turns an `upstream_throttled` refusal into
  `upstream_unavailable`, nor closes a failure-opened breaker without its probe.
  See [ADR-0021](docs/adr/0021-short-throttle-cooldown.md).
- A `file:` secret that is not UTF-8 text is a configuration error naming the file ("secret file …
  is not UTF-8 text", exit code 3 for `check-config`, `serve` and `migrate`) instead of a
  traceback, and a hot reload keeps the old value. The decode error, which quotes the file's
  bytes, is never shown or chained (#64).

## [0.1.3] - 2026-11-24

### Added

- Weekly fuzz workflow (`.github/workflows/fuzz.yml`): every `tests/fuzz` target in long mode
  for 60 seconds with a new seed each run, one JSON report per target uploaded.
- Budget warnings: one WARNING log line on the `spendgate.budget` logger when a budget crosses its
  soft threshold (`soft_threshold`), when an overrun takes it above its cap (`cap_breached`) and
  when that breach blocks a `strict_overrun` budget until `ack-overrun` (`blocked`). They come
  from what `hold` and `settle` return: `soft_threshold` once per budget period, `cap_breached`
  once per crossing of the cap, `blocked` once per review flag. Budget facts only (`budget_id`,
  `scope_path`, `scope_kind`, `period`, `period_start`, `spent`, `cap`, `currency`); a session
  budget is named by its key's scope, never by the session or key id. Before,
  the soft threshold was only stored and a breach was only a metric. See
  [operations](docs/operations.md#metrics-and-logs).

### Changed

- `make test` now enforces the coverage floors CONTRIBUTING.md documents: >= 90% over
  `src/spendgate`, then `core/` >= 95%, `ledger/` >= 90% and `pipeline/` >= 90% each
  (`make coverage-gates`). Before, only the 90% aggregate was checked.
- `make test-postgres` (CI's integration job) measures coverage and holds the Postgres ledger
  backend (`ledger/postgres*.py`) to >= 90% on the Postgres run; it now refuses to start without
  `SPENDGATE_TEST_POSTGRES_URL`.
- Tests from the v0.1 review rounds (`test_review_fixes.py`, `test_verification_fixes.py`,
  `tests/load/test_known_defects.py`) now live in files named for the behaviour they cover
  (intake memory, intake stalls, close retry, charge after send, request deadlines, unread
  streams, bad input). Every test kept its name, and its review id is in its docstring.
- `Gate.buffered_bytes` and `Pipeline.instance`, `owned()` and `unsettled()` are read-only
  probes, and `Pipeline.drain()` waits for background settlements (`aclose` uses it), so tests
  no longer read private attributes. The stalled-upload tests wait on an event set by the fake
  body instead of sleeping 10 ms, and the settlement tests await `drain()` instead of polling.
- `BudgetExhausted.hold` in the Python SDK: the refused call's worst-case hold from
  `details.hold`, parsed like `remaining`.
- The admin API refuses to create a budget whose `model_filter` matches no routed catalog id
  (`invalid_request`, `param: model_filter`): such a budget would never apply. The filter is a
  case-sensitive glob over the catalog id (such as `openai/gpt-6-*`), never the alias; the
  configuration reference, the OpenAPI document and the operations guide now say so
  ([ADR-0011](docs/adr/0011-model-filter-validation-and-late-settle-reservation.md)).
- `spendgate check-config` and `spendgate serve` warn about each `bootstrap.budgets` entry whose
  `model_filter` matches no routed catalog id. A warning, not an error: the configuration still
  loads (ADR-0011).

### Fixed

- The load crash scenario could fail when the killed gateway owned no pending hold. It now waits
  until the victim holds pending reservations of its own, checks that each of them was swept,
  and runs the `serve` command as shipped.
- Runaway-loop tests T-SESS-02 and T-SESS-03 in `tests/integration/test_sessions.py`: 40
  parallel loops on one key stop at the budget cap on SQLite and Postgres (nothing over the cap,
  nothing left held, every refusal `budget_exhausted`), and a kill switch engaged mid-loop refuses
  the next call and stops an open stream at the next heartbeat. The threat model's C-18 row now
  points at the files that carry each T-SESS id.
- An unexpected exception that a catch-all turned into `500 internal_error` (or into a refusal
  before the hold) left no log record. It now writes one `spendgate.internal` JSON log event with
  the exception class, the frames as `module:function:line`, the catch-all's tag and the request
  id, never the message. `charged: true` shows a call that was charged although the client got
  the error. Library mode logs the same facts on the `spendgate.local` logger. Logging only:
  responses and charges are unchanged. An independent fix was also proposed in #42; thank you.
  responses and charges are unchanged.
- A `budget_exhausted` or `budget_period_exhausted` refusal from a budget that still has room no
  longer says the budget is exhausted. The message now says the call's worst-case hold exceeds
  the remaining budget and suggests setting or lowering `max_tokens` (or `max_output_tokens`) or
  raising the cap; without `max_tokens` the hold uses the catalog's output ceiling, so a 5 USD cap
  could refuse a flagship call with 4.99 USD left. The code and status are unchanged, and
  `details.hold` now carries the hold in the same format as `details.remaining`. A budget with
  nothing left keeps the old message.
- `spendgate_requests_total` on refused calls no longer takes its `model` label from the request
  body. It is the routed model's catalog id, as on settled calls, or `unknown` when the request
  names no routed model, so clients cannot create a new series per model string they send.
- A settle that arrives after the sweeper expired its hold now also updates the reservation's
  `charged_nano` (as the ledger's `get_reservation` reads it) to the hold plus the late overrun,
  in the same transaction. Before, the reservation kept showing only the swept hold
  while the budget and the call row already carried the overrun. Reporting only: the money
  booked to the budgets was already correct (ADR-0011).
- `spendgate --version` prints the installed version.
- Admin commands without `--local` or `--url` now find the admin API from `--config`
  (`server.admin.listen`, else `server.listen`) instead of assuming `127.0.0.1:8081`, which the
  README config does not use. `SPENDGATE_URL` and `--url` still take precedence. An address from
  the config is used only when it is on loopback; for any other host pass `--url`.
- `spendgate status --local` and the admin API report the installed version, not `0.0.0`.
- `spendgate keys list` (and `keys create`) show the key's scope path, such as `org:demo`, not
  the scope's id. `--json` output is unchanged.
- `serve`, `migrate` and `check-config` no longer accept or list `--url`, `--local` and `--json`,
  which never applied to them.
- `check-config` and start-up print each configuration problem once: deployments sharing a
  provider credential no longer repeat it, and an unpriced routed model is no longer reported
  again as a warning.
- The hint after `kill on` repeats the `--local`, `--config` and `--url` flags the command was
  given (without any user name or password in the URL), so `kill off` reaches the same ledger or
  API.
- PyPI project links (homepage, documentation, changelog, issues) and classifiers; CI and PyPI
  badges on the README.
- The release workflow creates the GitHub Release for the tag, with the tag's CHANGELOG section
  as its notes.
  as its notes (marked as a pre-release for `aN`, `bN` and `rcN` versions). An empty section stops
  the release before anything is published.
- README links are absolute, so they work on the PyPI project page.
- Docs: the local guide documents the signed GHCR images (`:<version>` and `:<version>-full`),
  how to verify them with cosign, and using them with Compose instead of building.
- Docs: the LiteLLM comparison covers end-user and team budgets, budget windows, soft-budget
  alerts, admin UI and SSO, guardrails and caching, budgets without a database server and supply
  chain, with links to LiteLLM's documentation, and a section on running spendgate in front of
  LiteLLM.
- Docs: the README quickstart config sets an output ceiling (`defaults.max_output_tokens`) and a
  separate admin listener (`server.admin`), and every `create()` sample passes `max_tokens`. The
  README states the catalog size, links how to add models, and says the image needs no Python
  3.13 on the host.
- Docs: the local guide installs from PyPI (or `uvx`) instead of saying the package is not
  published; stale paths and wording fixed in the catalog schema page, the design summary (name
  check done), decision D4 (`ledger.currency` is required) and the example config header (which
  secrets must exist before `check-config`).
- An import-linter contract, "only the gateway imports Starlette", so no package but
  `spendgate.gateway` can import Starlette directly.
- Import-linter contracts "only the gateway imports Starlette" and "only cli.serve imports
  uvicorn": allow-lists over the whole package, so a new module is covered at once.
- Operations guidance for draining on restart (a `preStop` wait, a grace period sized to
  `server.max_request_seconds`, and the lease and sweep window after a kill) and for a verified
  TLS Postgres connection (`sslmode=verify-full`).
- Library mode: why an autonomous agent with shell access can undo it, and to use the proxy with
  the perimeter instead.
- The docs now match the code: the request path authenticates before it reads the body (SR-01),
  steps 3 to 6 run in `pipeline/steps.py` on `core` rules, the modules that import Starlette are
  listed, and the architecture status and ADR list are current for v0.1.1.
- Session limits are documented as applying to calls that send `X-Spendgate-Session`, with the
  parent budgets as the backstop (README, design summary, threat model TH-09). Overruns are
  described as recorded, exposed as metrics and shown in status. The README states the current
  product size.
- Credential refreshes (Entra ID for Azure OpenAI, the Vertex AI service-account token, the AWS
  credential chain for Bedrock) no longer run on the event loop: a slow identity provider stalled
  every request the gateway was serving. Adapters now refresh in a worker thread from a new async
  `Provider.prepare` step, one refresh per credential however many calls are waiting. A failed
  refresh is still an internal error and nothing is sent.
- Credential refreshes (Entra ID for Azure OpenAI and Azure Speech, the Vertex AI
  service-account token, the AWS credential chain for Bedrock) no longer run on the event loop: a
  slow identity provider stalled every request the gateway was serving. Adapters now refresh in a
  worker thread from a new async `Provider.prepare` step, one refresh per credential however many
  calls are waiting or give up. A failed refresh is still an internal error and nothing is sent.
  Azure Speech now caches its Entra token until shortly before it expires, and Bedrock drops its
  credentials snapshot after a 401 or 403.
- A call no longer waits indefinitely on the ledger. The hold transaction is bounded at 10 s and
  then refused with `ledger_unavailable` (503) without contacting the provider; a hold that
  commits after that is released at 0. Postgres connections get `lock_timeout` 2 s,
  `statement_timeout` 5 s (60 s for usage reports, call and audit lists and retention batches),
  `idle_in_transaction_session_timeout` 10 s, TCP keepalives and `tcp_user_timeout` 30 s, unless
  the DSN or the server already sets them; a lock or statement timeout is not retried. Lease
  renewal skips a hold whose row another transaction has locked instead of waiting for it. See
  [Postgres connections](docs/operations.md#postgres-connections) and
  [ADR-0012](docs/adr/0012-bounded-ledger-waits.md).
- The pipeline verifies a request's key once. It verified it a second time after reading the
  body, with a later clock reading. After the body is read it now only re-checks, through the key
  cache, that the same key is still unrevoked and unexpired; a key revoked or expired during the
  upload is refused with `unauthorized` before anything is held.
- Cached scope chains expire after 30 seconds, so a scope moved to a new parent reaches the budget
  headers and settled events after that time, and streams opened after it, without a restart. A
  stream already open keeps its chain until it ends.
- The heartbeat is supervised in the gateway and in library mode: a step that raises (lease
  renewal, the stream watch, the library-mode sweep) is logged as plain text on the
  `spendgate.pipeline` logger and retried at the next beat. In the gateway one error ended the
  heartbeat for good; library mode swallowed errors without a trace and skipped the stream watch
  when renewal failed.

## [0.1.2] - 2026-11-24

### Changed

- CI and the commit-msg hook also reject a commit whose author or committer is a coding
  assistant's own git identity (`scripts/check-commit-identity.sh`), next to the existing check on
  commit messages and pull request text.

### Security

- A stream that is cut, cancelled by the client or stopped by the gateway (kill switch, lease,
  deadline) is settled only from its final, end-of-stream usage, else at the full hold (M-13).
  A Gemini stream was settled at the last running total from a mid-stream chunk, which is partial;
  its usage now counts only when sent with (or after) the finish reason. The OpenAI and Azure
  OpenAI stream readers likewise take usage only from the usage-only chat chunk or a terminal
  Responses event, not from running totals on content chunks, and drop it again if more answer
  follows it. An OpenAI-compatible upstream must therefore send the usage-only chunk (the gateway
  forces `stream_options.include_usage` upstream); a stream without it is charged the full hold.
  A Gemini finish reason counts only if it is a known terminal one (not
  `FINISH_REASON_UNSPECIFIED`), and content after the finish makes its usage untrusted again.
- Provider usage that lacks a required counter is now unreadable, so the call is charged the full
  hold. OpenAI and Azure OpenAI chat completions without `completion_tokens`, Responses and
  token-billed transcriptions without `output_tokens`, embeddings without `prompt_tokens`, and
  Gemini answers without `promptTokenCount` (or without `candidatesTokenCount` when a candidate
  carried content) were read as 0 for the missing counter and could settle at or near 0.
  Optional counters (cached, reasoning, audio) must be non-negative ints when present, and a
  speech request whose input is not text has no usage. A streamed Gemini answer is judged against
  all content seen, not only the chunk that carried the totals.
- OpenAI and Azure OpenAI usage is read in the shape of the request's endpoint only: a
  transcription `duration` usage on a chat, Responses or embeddings answer is unreadable. A
  streamed usage object that does not parse makes the stream's usage unreadable instead of
  leaving an earlier one in place. A Gemini `totalTokenCount` larger than the sum of its parts
  is unreadable, as are streamed Gemini totals that drop below earlier ones (the client then gets
  no usage chunk either).
  A null optional counter is unreadable unless it can only lower the cost: a null cache-read
  count is read as 0.
- Inline media must be a base64 png, jpeg, webp or gif image. A data URL of another type (video,
  audio, PDF) in an `image_url` or `input_image` part, or an Anthropic `image` block whose
  `source.media_type` is not one of those four, is now refused `invalid_request` before routing.
  Such media was held as one image while the provider (Gemini in particular) billed the whole
  file. `fail_open.allow_remote_media` admits only `http(s)` URLs in image positions and never
  other inline media. On Bedrock, `data:image/jpg` is no longer accepted (use `image/jpeg`); Gemini
  accepts png, jpeg and webp only; the base64 payload must be on one line everywhere; Responses
  `instructions` must be a string.
- Each image part is now held at the catalog entry's new optional `limits.max_image_tokens`, or
  61,000 input tokens when unset: the largest per-image cost a provider documents plus 25
  percent. The flat 1,536 tokens held before was below what current models bill for one large
  image (up to 36,000 on `gpt-6-astra`). Bundled entries set cited values: 45,000 for
  `gpt-6-astra`, 6,000 for Claude (Anthropic and Bedrock), 1,400 for Gemini; the other OpenAI
  and Azure OpenAI entries keep the default. Image holds are therefore much larger than before:
  the same worst case counts against a key's `tpm` limit, and 4 images (5 on `gpt-6-astra`) push a
  request over the 272,000-token long-context threshold on OpenAI and Azure OpenAI, since the tier
  is taken at 80% of it, which prices the hold at the long-context rates.
- An object labelled as an image or audio part is held as one only where the request accepts
  content parts (a message's `content`, a Responses `function_call_output.output`, an Anthropic
  `tool_result.content`). Elsewhere, for example in tool input or tool call arguments, it is now
  counted as text.
- The input-token estimate used for holds now covers text that tokenizers split finely. Words that
  mix letters and digits or change case (identifiers, hex, UUIDs, base64), and words with two or
  more capitals or no vowel, are counted piece by piece; digits and accented letters at one token
  per UTF-8 byte; other words at one token per two letters; CJK at five tokens per two characters.
  A space is free only before an ASCII letter, a Latin word, ASCII punctuation or a CJK run, not
  before a number, a control character, a lone rare character or the end of the text. Only runs of
  one kind of whitespace (spaces, tabs, `\n` or `\r\n` lines with indentation) are discounted;
  `\r`, `\x0b`, `\x0c`, control characters and mixed whitespace cost one token per character.
  Before, such text could be counted at a third of its real size. Natural and random text is now
  at or above the o200k and cl100k counts after the 25% margin; text chosen to tokenize badly can
  still reach about 1.6x the margined estimate (never more than one token per UTF-8 byte), and the
  excess is booked as overrun and blocks the budget under the default `strict_overrun`. Input
  estimates grow by about 30% for English prose (38% with capitalised passages), 21-25% for
  Python, 34-53% for JSON, 42% for Portuguese, 51% for Spanish and 71-73% for French and German
  (money rule M-14).
- The hold now takes a model's long-context tier once the input estimate, which already carries
  the 25% margin, reaches 80% of the threshold (`input_tokens x 1.25 >= threshold`), or once a
  byte bound does (new `Estimate.input_tokens_bound`): the UTF-8 bytes of the input text, which no
  byte-level tokenizer exceeds, plus the overheads and the catalog image ceiling per image, which
  are assumptions about hidden prompts and image billing. Before, a call estimated just under the
  threshold but billed above it was held at the short-tier price. For English prose the byte bound
  fires first, from about 20% of the threshold in real tokens (about 20k of 100k, 55k of 272k);
  Markdown with tables and code from about 26%.
- Anthropic `tool_use.input` is counted as JSON text, image-shaped objects in it included (its
  punctuation and nulls too; the byte bound takes the indented, ASCII-escaped rendering).
  Before, `{"rows": [null, ...]}` was nearly free. Numbers, booleans and nulls elsewhere in
  messages are counted as the text they serialise to, not as one token or none.
- Opaque inputs the validators accept (`thinking.signature`, `redacted_thinking.data`, Responses
  `reasoning.encrypted_content`) are counted at their bytes, without the margin.
- A JSON-schema or JSON-mode output format (`response_format`, `text.format`,
  `output_config.format`) adds 600 tokens for its hidden prompt.
- Requests with `tools` add 600 tokens plus 32 per definition to the input estimate, for the
  hidden prompt that providers wrap around tool definitions.
- Every adapter now forwards exactly one output ceiling, the one the hold was sized with. A chat
  request that named both `max_tokens` and `max_completion_tokens` was held at the smaller value
  while OpenAI and Azure OpenAI received both fields and honour `max_completion_tokens`, so the
  reply could run past the hold. The client's ceiling fields are now dropped and the held ceiling
  is sent alone (`max_completion_tokens` for chat, `max_output_tokens` for Responses, `max_tokens`
  for Messages, `maxTokens` and `maxOutputTokens` on Bedrock and Gemini); it is still added when
  the request names none. New money rule M-15. OpenAI and Azure OpenAI upstreams, including
  OpenAI-compatible servers behind `base_url`, must honour `max_completion_tokens`; on Azure the
  v1 API is recommended.

## [0.1.1] - 2026-11-20

### Fixed

- `X-Spendgate-Budget-Remaining`, `X-Spendgate-Budget-Scope` and the
  `spendgate_budget_remaining_nano` gauge now consider only the budgets the call's hold took. A
  budget whose `model_filter` does not match the call's model was reported as the call's tightest
  budget. Reporting only: holds, refusals and charges were already correct.

## [0.1.0] - 2026-11-20

### Added

- OpenAI- and Anthropic-compatible proxy (`spendgate serve`) for chat completions, Responses,
  embeddings, audio transcription and speech, with SSE streaming.
- Provider adapters: OpenAI, Azure OpenAI, Anthropic, AWS Bedrock (Converse), Google (Gemini API
  and Vertex AI), Azure Speech, ElevenLabs.
- Hard budgets per organisation, project, service, user and agent session: the worst-case cost is
  held before forwarding and settled exactly once; overruns are recorded and block by default.
- Fail closed: unpriced models, missing exchange rates or output ceilings, an unreachable ledger
  and kill switches refuse before any provider call.
- Provider throttling: free failover between deployments of the same model within one hold.
- Ledgers on SQLite and Postgres with a shared contract suite; virtual keys with rotation and
  revocation; usage queries and retention; a background sweeper for abandoned holds.
- Price catalog as data (`catalog/prices.yaml`) with a JSON Schema.
- Admin API (`/admin/v1`) and `spendgate` CLI; config bootstrap.
- SDK helpers for the OpenAI and Anthropic SDKs, and an in-process library mode
  (`spendgate.local.guard`).
- Prometheus metrics, JSON logs and health endpoints.
- Release image (`core` and `full`) and a Docker Compose reference setup with a network perimeter.
- Documentation, including how money is protected, a configuration reference and a tested local
  guide.

### Security

- Fixes from the v0.1 code, security and verification reviews and from fuzzing
  (`docs/reviews/`); behaviour changes are recorded in ADR-0009.
