# spendgate architecture

Status: current (first written 2026-11-13). Decisions: [decisions.md](./decisions.md). ADRs: [section 6](#6-decisions).

## 1. Components

```mermaid
flowchart LR
  subgraph callers
    A1[App using OpenAI/Anthropic SDK]
    A2[App using spendgate.client]
    A3[Python code in-process]
    OP[Operator]
  end
  A1 -->|HTTP| GW
  A2 -->|HTTP| GW
  OP -->|spendgate CLI| CLI
  CLI -->|admin API| GW
  CLI -->|ledger functions| LED
  A3 --> LOC
  GW[spendgate.gateway: Starlette app, admin, /livez /readyz /metrics] --> PIPE
  LOC[spendgate.local: guard, LocalPrincipal, sync and async transports] --> PIPE
  PIPE[spendgate.pipeline: steps, routing, streaming relay, key verification]
  PIPE --> CORE[spendgate.core: money, catalog, cost, estimate, policy, limits, health (cooldown + circuit breaker), outcomes]
  PIPE --> LED[(spendgate.ledger: SQLite or Postgres, one shared sql.py)]
  PIPE --> PROV[spendgate.providers: one adapter each]
  PROV -->|HTTPS| UP[Provider APIs]
  CFG[spendgate.config: reads YAML + sha256] --> PIPE
  CFG -->|dicts, sha| CORE
```

## 2. Package map

Every component above is exactly one package. Rows show the one-line job and the allowed internal imports.

| Package | Responsibility | May import |
|---|---|---|
| `spendgate.core` | Pure rules: money, catalog (`catalog.parse(dicts, sha)`), cost, estimate, modes (which endpoint kinds an entry's `mode` serves), audio, media (which inline media is priceable), policy, limits, `DeploymentHealth` (one tracker merging cooldown and circuit breaker), outcomes (including `not_processed`), errors, `litellm` (LiteLLM's price file mapped to draft catalog entries, for `spendgate catalog import` only) and `standin` (an entry's meters times a multiplier of at least 1, for `spendgate catalog draft`). No I/O, never reads files. | nothing internal |
| `spendgate.ledger` | Two ports: `port.MoneyLedger` (hold, settle, release, renew, sweep, totals, scope, kill switches: all the pipeline may call) and `admin_port.AdminLedger`, which extends it with the admin writes, keys and reads. SQLite and Postgres adapters over one shared `sql.py` implement both; keys, usage queries, SQL migrations (one pure `pending_migrations` decides what runs for both backends). | `core` |
| `spendgate.providers` | Provider port plus one adapter per provider; slug = module name: `openai`, `azure_openai`, `anthropic`, `bedrock`, `google`, `azure_speech`, `elevenlabs`. `openai` and `azure_openai` share the OpenAI wire half (`openai_wire`) and differ only in URL and auth. | `core` |
| `spendgate.config` | Reads `spendgate.yaml` and catalog YAML files, computes their sha256, produces typed settings and the dicts for `core.catalog.parse`. | `core` |
| `spendgate.client` | SDK helpers and proxy-mode client: headers, error mapping. | `core` |
| `spendgate.pipeline` | The 10 steps, routing (ordered deployments plus `DeploymentHealth`), streaming relay, key verification. No HTTP framework. Also the composition helper `pipeline/adapters.py` (`build_providers`): the one module that imports the concrete provider adapters, because it builds them from `Settings` and `providers` and `config` may not meet. It is the only place that does, and the gateway and library mode both call it. `pipeline/assembly.py` builds the parts a `Pipeline` owns from its keyword arguments (`Pipeline.__init__` declares them and their defaults), so `pipeline.py` holds only the steps. | `core`, `ledger.port`, `providers.port`, `config`; `providers.*` from `adapters.py` only, `ledger.ids` from `assembly.py` only (request and instance ids), `ledger.key_types` for types |
| `spendgate.gateway` | Starlette app, admin API, observability, the optional budget-warning webhook (`alert_webhook.py`, a handler on the `spendgate.budget` logger with its own background poster). Wires ledger, providers and config in one composition root, `gateway/compose.py` (`build_gateway`: data app, admin app, `Maintenance`), which `serve` and the integration test harness both call. `gateway/otel.py` is the only module that imports OpenTelemetry (the optional `otel` extra), behind the pipeline's `Tracer` port. | `pipeline` and below |
| `spendgate.local` | In-process library mode: `spendgate.local.guard(cap="5 USD", catalog=None)` builds the same pipeline with a `LocalPrincipal`; the ledger currency follows the cap's currency (bundled catalog is USD; another currency needs `fx=` and otherwise fails with a clear message); sync transport runs its own loop thread (safe in notebooks) plus an async transport; the `httpx` and `httpx2` pairs share the runtime builder (`local/factory.py`) and the stream halves (`local/bridge.py`). Never imports `gateway`. | `pipeline` and below |
| `spendgate.cli` | Command line: serve, keys, admin keys (on the host only), budgets, usage, kill switch, migrate. Thin layer over the same ledger functions as the admin API. Also `catalog import` (`cli/catalog.py`), the only code that downloads anything, by operator action and never while serving ([ADR-0014](adr/0014-catalog-import-command.md)), and `catalog draft`, which writes a stand-in price for a model the catalog lacks, optionally for some Regions only ([ADR-0028](adr/0028-price-coverage-and-regional-prices.md)). | everything |

Notes:
- `catalog/prices.yaml` and `catalog/schema.json` are data, not a package. `config` reads them; `core.catalog.parse` validates and resolves.
- Only `spendgate.gateway` imports Starlette. `cli.serve` imports uvicorn to run the gateway apps, and nothing else imports uvicorn. `pipeline` stays framework free so `local` can reuse it. Three import-linter contracts check this ("pipeline has no HTTP framework", "only the gateway imports Starlette", "only cli.serve imports uvicorn"). A fourth, "only the catalog command uses the LiteLLM mapper", keeps `core.litellm` and `cli.catalog` out of reach of everything that serves calls.
- No package is named `utils` or `common`. Shared code goes to `core` if pure, or to its owner package.
- Sibling adapters never import each other: `ledger.sqlite` vs `ledger.postgres`, and each provider module vs the others.
- Limits (RPM, TPM, concurrency) are per process; budgets are exact in the ledger. A shared limiter store is on the [roadmap](../ROADMAP.md).

## 3. Request path

Pipeline order (fixed, one function per step in `spendgate.pipeline`):

1. Authenticate from the headers (`Authorization: Bearer sg-<prefix>-<secret>`), before any body byte is read, so a caller without a valid key never holds a gate place or memory (SR-01).
2. Body size and concurrency: the declared `Content-Length`, the key's in-flight uploads, then the size and concurrency gate; only then is the body read under its cap and parsed (`pipeline/intake.py`).
3. Endpoint allowlist validation (protocol section 2).
4. Route: candidate deployments of the same catalog id, skipping cooled ones (`model_not_priced` if unpriced; `invalid_request` if the entry's `mode` does not serve the endpoint, ADR-0033).
5. Render: the adapter builds the upstream body, without model name, URL or credentials, and steps 5 to 7 are sized on it (M-42, [ADR-0049](adr/0049-hold-covers-what-is-sent.md)). Price, plan budgets, worst case = max over candidates, output ceiling (protocol 2.1).
6. Admit limits (RPM, TPM, concurrency); refund on any later refusal.
7. Hold: one admission transaction that checks kill switches, session limits and budgets (ledger-state-machine.md). Ledger down, or slower than the hold deadline ([operations.md](operations.md#postgres-connections)), means `ledger_unavailable`. Kill-switch checks outside the transaction are only a cache.
8. Adapter `prepare()` (credential refresh in a worker thread, off the event loop), `translate()` and forward; only when `not_processed(attempt)` holds (never sent, or a `free_statuses` answer), next candidate within the same reservation (no second hold), at cost 0. A 5xx or timeout after send is returned without failover. The deployment's circuit breaker counts only what fails for every caller: a connect failure, a 5xx, 408 or 401, or a code the adapter marks `deployment_fault` (ADR-0033).
9. Settle once on the reservation (after send, a cancel or failure is the full hold unless usage was seen, for a stream its final usage, M-13), or `release` if every attempt was `not_processed`.
10. Record (`calls` row per attempt) and emit headers, logs and metrics.

Both entry points, the gateway and library mode, call `Pipeline.serve`, which runs steps 1 and 2 and then steps 3 to 10 on the parsed request. Library mode sends a placeholder key that its local key store accepts.

Refused requests write no `calls` row (logs and metrics only). Steps 3 to 6 are functions in `pipeline/steps.py` (`prepare`, `admit_limits`) that call the pure rules in `core` (catalog, estimate, cost, policy, limits); they contact neither a provider nor the ledger. Steps 7 and 9 use the money port (`ledger.port.MoneyLedger`). Step 8 uses the provider port.

## 4. Dependency rules

1. `core` imports nothing from `spendgate`, and no I/O library (no httpx, Starlette, sqlite3, psycopg, yaml).
2. `ledger`, `providers`, `config`, `client` import `core` only, and never each other (`pipeline` imports their ports).
3. Siblings inside `ledger` and inside `providers` do not import each other (only `port`).
4. `pipeline` is the single wiring layer below the entry points; it imports no Starlette/uvicorn.
5. `gateway` and `local` are siblings and never import each other. `cli` sits on top and nothing imports it.

### import-linter configuration

```toml
[tool.importlinter]
root_package = "spendgate"
include_external_packages = true

[[tool.importlinter.contracts]]
name = "core imports nothing internal and no I/O libraries"
type = "forbidden"
source_modules = ["spendgate.core"]
forbidden_modules = [
  "spendgate.ledger", "spendgate.providers", "spendgate.pipeline", "spendgate.gateway",
  "spendgate.client", "spendgate.local", "spendgate.config", "spendgate.cli",
  "httpx", "starlette", "uvicorn", "yaml", "psycopg", "sqlite3",
]

[[tool.importlinter.contracts]]
name = "leaf packages are independent of each other"
type = "independence"
modules = [
  "spendgate.ledger", "spendgate.providers", "spendgate.config", "spendgate.client",
]

[[tool.importlinter.contracts]]
name = "ledger backends are independent"
type = "independence"
modules = ["spendgate.ledger.sqlite", "spendgate.ledger.postgres"]

[[tool.importlinter.contracts]]
name = "provider adapters are independent"
type = "independence"
modules = [
  "spendgate.providers.openai", "spendgate.providers.azure_openai",
  "spendgate.providers.anthropic", "spendgate.providers.bedrock",
  "spendgate.providers.google", "spendgate.providers.azure_speech",
  "spendgate.providers.elevenlabs",
]

[[tool.importlinter.contracts]]
name = "layers: cli > gateway | local > pipeline > leaf packages > core"
type = "layers"
layers = [
  "spendgate.cli",
  "spendgate.gateway | spendgate.local",
  "spendgate.pipeline",
  "spendgate.ledger | spendgate.providers | spendgate.config | spendgate.client",
  "spendgate.core",
]

[[tool.importlinter.contracts]]
name = "pipeline has no HTTP framework"
type = "forbidden"
source_modules = ["spendgate.pipeline"]
forbidden_modules = ["starlette", "uvicorn"]

[[tool.importlinter.contracts]]
name = "only the gateway imports Starlette"
type = "forbidden"
source_modules = ["spendgate"]
forbidden_modules = ["starlette"]
ignore_imports = ["spendgate.gateway.** -> starlette"]
allow_indirect_imports = true

[[tool.importlinter.contracts]]
name = "only the catalog command uses the LiteLLM mapper"
type = "forbidden"
source_modules = [
  "spendgate.gateway", "spendgate.local", "spendgate.pipeline", "spendgate.ledger",
  "spendgate.providers", "spendgate.config", "spendgate.client", "spendgate.cli.serve",
]
forbidden_modules = ["spendgate.core.litellm", "spendgate.cli.catalog"]

[[tool.importlinter.contracts]]
name = "only cli.serve imports uvicorn"
type = "forbidden"
source_modules = ["spendgate"]
forbidden_modules = ["uvicorn"]
ignore_imports = ["spendgate.cli.serve -> uvicorn"]
allow_indirect_imports = true

[[tool.importlinter.contracts]]
name = "only gateway.otel imports OpenTelemetry"
type = "forbidden"
source_modules = ["spendgate"]
forbidden_modules = ["opentelemetry"]
ignore_imports = ["spendgate.gateway.otel -> opentelemetry"]
allow_indirect_imports = true
```

Notes: `include_external_packages` is needed for the external bans. The Starlette and uvicorn contracts are allow-lists: the whole package is the source, so a new package is covered at once, and only the `ignore_imports` entries are exempt. They check direct imports only, because `cli` imports `gateway` to serve it; the `layers` contract already keeps every other package away from `gateway`. The `|` layer is independent (siblings), so `local` cannot import `gateway` and vice versa; the `layers` contract also stops lower layers importing upward. The `independence` contract on `spendgate.providers.*` must list real modules, so add each file when it lands. Provider SDKs (boto3, google-auth) may be imported only inside their own adapter, as optional extras. One exception: `ledger.postgres_auth` imports botocore, azure-identity and google-auth (lazily, from the `bedrock`, `azure` and `google` extras) to get database login tokens for `ledger.backend.auth` ([ADR-0017](adr/0017-cloud-identity.md)).

## 5. Dependencies (base install: at most 6, 5 used)

Starlette, uvicorn, httpx, Pydantic, PyYAML. One slot stays free. Postgres (`psycopg`), boto3, Google auth and OpenTelemetry (`otel`) are extras. SQLite is in the standard library.

## 6. Decisions

Every ADR in [adr/](adr/), by number. 0020, 0023 and 0024 were not used.

- [ADR-0001](adr/0001-ports-and-adapters.md): ports and adapters.
- [ADR-0002](adr/0002-starlette-over-fastapi.md): Starlette over FastAPI.
- [ADR-0003](adr/0003-fail-closed.md): fail closed.
- [ADR-0004](adr/0004-integer-money.md): integer money.
- [ADR-0005](adr/0005-sqlite-and-postgres-no-redis.md): SQLite and Postgres, no Redis in v0.1.
- [ADR-0006](adr/0006-raise-product-size-limit.md): raise the product size limit (superseded by ADR-0007).
- [ADR-0007](adr/0007-drop-the-total-size-limit.md): drop the total product-size limit.
- [ADR-0008](adr/0008-scope-display-name.md): scope display name (migration 0003).
- [ADR-0009](adr/0009-review-hardening.md): behaviour changes from the v0.1 code and security reviews.
- [ADR-0010](adr/0010-calls-http-status.md): `calls.http_status` is the provider's status, range-checked (migration 0004).
- [ADR-0011](adr/0011-model-filter-validation-and-late-settle-reservation.md): refuse a `model_filter` that matches no route; a late settle updates the reservation.
- [ADR-0012](adr/0012-bounded-ledger-waits.md): bounded ledger waits (Postgres session limits, hold deadline).
- [ADR-0013](adr/0013-safer-agent-defaults.md): safer defaults for agents: `session_required`, a new-session bound and a concurrency limit.
- [ADR-0014](adr/0014-catalog-import-command.md): `spendgate catalog import` drafts an override file from LiteLLM's price file.
- [ADR-0015](adr/0015-readiness-and-shutdown.md): a kill switch leaves readiness alone; keep-alive and drain deadline settings.
- [ADR-0016](adr/0016-alert-webhook.md): budget warnings posted to a signed webhook.
- [ADR-0017](adr/0017-cloud-identity.md): cloud identity, secret reload on SIGHUP, ledger pool settings.
- [ADR-0018](adr/0018-migration-policy.md): migrations are a separate step (`serve` migrates Postgres only when asked); code accepts one compatible step ahead.
- [ADR-0019](adr/0019-otel-extra.md): ledger health metrics and the optional OpenTelemetry extra (`otel`).
- [ADR-0021](adr/0021-short-throttle-cooldown.md): short jittered throttle cooldown and a bounded wait for a cooling deployment.
- [ADR-0022](adr/0022-stable-error-codes.md): `calls.error_code` holds stable, documented codes.
- [ADR-0025](adr/0025-hold-and-usage-hardening.md): holds cover what the provider can bill, and usage is trusted only when complete.
- [ADR-0026](adr/0026-elevenlabs-language-code.md): ElevenLabs speech accepts a validated ISO 639-1 `language_code`.
- [ADR-0027](adr/0027-admin-network.md): the admin API on its own Compose network, which only the operator service joins.
- [ADR-0028](adr/0028-price-coverage-and-regional-prices.md): price coverage, Region-scoped catalog entries (`regions`), one price per route, and how the catalog stays current.
- [ADR-0029](adr/0029-audio-duration-is-counted.md): audio duration is counted from the packets a decoder decodes, never read from the container header; a size floor backs the count.
- [ADR-0030](adr/0030-session-budgets-only-narrow.md): a session's own budget only narrows the shared ones, `keys:write` alone cannot hand out spend room, and a key kill switch survives rotation.
- [ADR-0031](adr/0031-transcription-output-ceiling.md): a token-billed transcription holds the model's output limit.
- [ADR-0032](adr/0032-bootstrap-secrets-file.md): `migrate --bootstrap` prints key secrets only to a terminal; unattended runs write them to a new 0600 `--secrets-file` or refuse before creating a key.
- [ADR-0033](adr/0033-caller-caused-errors-do-not-open-the-breaker.md): a model is sent only to endpoints of its catalog mode, and a provider 403 or 404 opens the shared circuit breaker only when its code says our key or deployment is wrong.
- [ADR-0034](adr/0034-vertex-unlisted-region.md): a Vertex AI deployment is never priced by a region-less entry; a Region no entry lists is refused.
- [ADR-0035](adr/0035-azure-entra-from-config.md): `credential: entra` signs the Azure adapters in with the host's Entra identity.
- [ADR-0036](adr/0036-otel-inbound-trace-context.md): a caller's `traceparent` is continued only when `observability.otel.trust_inbound_context` is on (off by default).
- [ADR-0037](adr/0037-cost-after-a-sweep.md): the cost of a call whose hold was swept is the charge the ledger kept; no cost-basis header.
- [ADR-0038](adr/0038-rejected-credentials-are-replaced.md): a cloud credential the provider rejects is replaced in the background by a new SDK object, never dropped; amends ADR-0017 and ADR-0035.
- [ADR-0039](adr/0039-amounts-fit-int64.md): every stored amount and sum fits int64: refused where it is entered, and a period that a charge fills past it admits nothing more.
- [ADR-0040](adr/0040-admin-key-lifecycle.md): admin keys are listed, revoked, rotated and expired on the host (`spendgate admin-keys list --local` and `revoke`, `rotate`, `expire`), never through the API; a kill switch that names one is refused.
- [ADR-0041](adr/0041-the-whole-scope-chain.md): a call is admitted on its whole scope chain or not at all, no key is on a session scope, and a key PATCH is one transaction judged on the key as locked.
- [ADR-0042](adr/0042-hold-covers-every-meter.md): a catalog entry prices only the meters its hold counts; token-billed speech is held at the entry's output limit.
- [ADR-0043](adr/0043-a-half-open-probe-always-ends.md): a half-open probe gives its place back however it ends, and an attempt tells the breaker only what it knows about the provider; a stream is one result.
- [ADR-0044](adr/0044-rejected-calls-cost-what-they-may-be-billed.md): a rejected call costs what its provider may bill for it: the input part of the hold, the whole hold where output may exist, nothing where the provider documents that it is not billed.
- [ADR-0045](adr/0045-an-accepted-stop-is-applied.md): a kill switch or a disabled scope that is accepted binds every new call and the calls in flight, or it is refused; a beat that cannot read the switches fails.
- [ADR-0046](adr/0046-what-the-host-and-the-reports-leave-behind.md): reports leave the calls their connection, bootstrap and `admin-keys` say what they have left, retention deletes sessions that are over, and records say what happened.
- [ADR-0047](adr/0047-closes-and-limits-in-an-outage.md): closes, renewals and limits when the ledger is slow or away
- [ADR-0048](adr/0048-provider-answers-read-on-the-safe-side.md): a stream's usage is final only when nothing after it says otherwise, transcription tokens need their audio share, and an ElevenLabs 401 counts towards the breaker by its code.
- [ADR-0049](adr/0049-hold-covers-what-is-sent.md): the hold is sized on the body the adapter sends, with growth, copied names and JSON depth bounded; amends ADR-0025.
- [ADR-0050](adr/0050-a-working-session-is-not-idle.md): a session is idle only when none of its calls is in flight or ended within `idle_seconds`, so a working session never restarts with a fresh session budget.
- [ADR-0051](adr/0051-openai-data-residency-hosts.md): an `openai` deployment on `<region>.api.openai.com` takes that region and is priced only by an entry that lists it; the bundled entries carry OpenAI's 10% data residency and FedRAMP uplift.
- [ADR-0052](adr/0052-a-line-break-in-a-path-reaches-no-route.md): a request path holding CR or LF is answered as an unknown path before routing, on every app, so a route's `$` never serves it as the path without the line break.
- [ADR-0053](adr/0053-a-call-is-booked-at-the-tier-it-ran-at.md): an OpenAI or Azure OpenAI answer is booked at the service tier it names (catalog `service_tiers`), an unknown tier at the dearest, an answer naming none by one rule (`core.cost.unnamed_tier`: the dearest on OpenAI's own hosts, the standard tier elsewhere, the entry's price for an entry without tiers); OpenAI's own hosts are asked for the standard tier.
- [ADR-0054](adr/0054-elevenlabs-voices-and-their-rates.md): ElevenLabs accepts only the voices `elevenlabs.voices` lists, each held and charged at its credit multiplier; with no list every ElevenLabs call is refused.
- [ADR-0055](adr/0055-json-body-cap-and-gate-charge.md): the gate charges each JSON byte 56 times, at least the peak memory measured on the shapes ADR-0049 names; JSON request bodies are capped at 1 MiB by default (4 MiB before 0.8.0; `server.max_json_body_bytes` raises it); amends ADR-0049 and ADR-0009.
- [ADR-0056](adr/0056-key-rotation-in-place.md): a virtual key rotates in place (same id, new secret); the old secret stops at once unless a grace is given, rotating again is always allowed and a rotation without grace ends every retired secret; amends ADR-0030 (admin keys and keys rotated before 0.8.0 unchanged).
- [ADR-0057](adr/0057-route-keys-with-slashes.md): a route key may contain `/`, so a LiteLLM name such as `anthropic/claude-sonnet-5-5` routes as it is sent; a route key that is another route's catalog id is refused at start.
- [ADR-0058](adr/0058-thinking-on-chat-completions.md): `thinking` (`type`, `budget_tokens`, `display`) is accepted on chat completions to an OpenAI-compatible server and forwarded as sent, its budget below the held ceiling (M-48); refused on OpenAI's own hosts and Azure OpenAI.
- [ADR-0059](adr/0059-a-model-switch-stops-every-name-of-the-model.md): a model kill switch matches the call's catalog id or any route key to it, in the hold and at each beat, so a switch named as a client names the model stops it (M-49); amends ADR-0057 point 4.
- [ADR-0060](adr/0060-cache-writes-wherever-they-are-reported.md): cache writes are read from every field an OpenAI-shaped answer (a LiteLLM proxy's included) may carry them in, the largest count booked at the entry's write price; behind an OpenAI-compatible server (an `openai` deployment off OpenAI's own hosts), reported writes on an entry without a write price cost at least the hold, and such a route is warned about at start; behind such a server, usage with less input than its parts costs at least the hold too (M-50).
- [ADR-0061](adr/0061-message-history-and-prompt-caching-on-chat.md): chat completions accept LiteLLM's history fields on assistant messages and Gemini's thought signatures, held at no less than their bytes (M-42); `cache_control` only where the route's entry prices cache writes (M-51); `thinking.display` `updates`, image URL strings and `format`, `top_k`, the two identifiers and `output_config.effort`; `reasoning_effort` must be a documented value; amends ADR-0058.
- [ADR-0062](adr/0062-claude-code-through-the-messages-endpoint.md): Anthropic's coding agent and the Agent SDK through `/v1/messages`: `auth: bearer_token` for an `anthropic` deployment behind an Anthropic-compatible proxy, the query string dropped, `/v1/messages/count_tokens` relayed and never billed, only to `api.anthropic.com` or a deployment with `forward_count_tokens: true` (M-53), mid-conversation system messages, context edits that clear input, and betas that change the price refused at load.
- [ADR-0063](adr/0063-litellm-response-cache-hits-and-upstream-headers.md): `upstream: litellm` on an `openai` or `anthropic` deployment, never on a provider's own API host; a 2xx with LiteLLM's cache key and a stated cost of exactly zero is a response-cache hit, settled at zero (M-52); LiteLLM's model id and stated cost are recorded per call (migration 0006), never charged; `relay_upstream_headers` copies headers named from a fixed list of LiteLLM's to clients, dropping a value that may hold a URL or a credential; `/usage` counts `cache_hits`.
- [ADR-0064](adr/0064-cache-write-prices-per-ttl.md): optional `cache_write_5m_per_mtok` and `cache_write_1h_per_mtok` price cache writes by the lifetime the answer reports, `cache_write_per_mtok` (at least each) the rest; a `ttl: 1h` mark is also accepted where the entry has the 1-hour price; holds unchanged; the ledger records each lifetime's writes per call (migration 0007) and GET /usage sums them (M-54).
- [ADR-0065](adr/0065-image-generation-mode.md): catalog mode `image` with `image_input_per_mtok`, `image_output_per_mtok` and `limits.image_output` (the patches and multipliers of OpenAI's GPT Image token calculator); `/v1/images/generations` and `/v1/images/edits` on `openai` only, held at `n` pictures by the calculator at the requested or the dearest size and quality, input pictures at `max_image_tokens`, charged from usage with image tokens in `tokens_in`/`tokens_out` (no migration); streaming and partial pictures refused (M-55). Gemini image models: ADR-0066.
- [ADR-0066](adr/0066-gemini-image-models.md): Gemini image models (`gemini-3.1-flash-lite-image`, `gemini-3.1-flash-image`, `gemini-nano-banana-2.1`) on the same two endpoints, Gemini API only, translated to `generateContent` with picture output; `limits.image_output.sizes` (tokens per picture by size) and `extra_tokens`, sent as `maxOutputTokens`, which Google enforces, thoughts included; one picture per call, `aspect_ratio` passed on; charged from `usageMetadata`, output not called TEXT at the picture price (M-56). Vertex AI and Nano Banana 3 not served.
