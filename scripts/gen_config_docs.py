"""Generate `docs/configuration.md` from the Pydantic models in `spendgate.config.schema`.

    uv run python scripts/gen_config_docs.py            # rewrite docs/configuration.md
    uv run python scripts/gen_config_docs.py --check    # exit 1 if the committed file is stale

Keys, types and defaults come from the models. Descriptions are kept here, keyed by
`Model.field`, because the models carry comments rather than descriptions. A key without a
description fails the run, so a new setting cannot ship undocumented, and a test compares the
committed file with this output, so the reference cannot drift from the code.
"""

import sys
import types
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from annotated_types import Ge, Gt, Le
from pydantic import BaseModel
from pydantic.fields import FieldInfo

from spendgate.config import schema
from spendgate.config.secrets import check_credential_ref, check_ref
from spendgate.core.money import Money

OUTPUT = Path(__file__).resolve().parent.parent / "docs" / "configuration.md"

D: dict[str, str] = {
    # Config
    "Config.server": "The proxy's listeners and the key pepper.",
    "Config.ledger": "Where money state lives, its currency, and hold timing.",
    "Config.fx": (
        "Exchange rates into the ledger currency. Required when any catalog entry is in another "
        "currency than `ledger.currency`; startup fails without it."
    ),
    "Config.catalog": "Price catalog overrides on top of the bundled catalog.",
    "Config.providers": (
        "Connection defaults per provider slug, used by every deployment of that provider "
        "unless the deployment overrides them."
    ),
    "Config.models": (
        "Routable model names. Each alias maps to one catalog id and an ordered list of "
        "deployments; failover happens only between deployments of that id. A name is segments "
        "of letters, digits and `._:-`, each starting with a letter or digit, joined by `/`, so "
        "a LiteLLM name such as "
        "`anthropic/claude-sonnet-5-5` routes as it is sent "
        "([LiteLLM names](litellm-comparison.md#model-names-as-a-litellm-app-sends-them)). "
        "A request names an alias or a catalog id, looked up in that order; an alias that is "
        "another route's catalog id is refused at start (ADR-0057). A key's `allowed_models` "
        "matches an alias or its catalog id, so `anthropic/*` also admits an alias named so."
    ),
    "Config.defaults": "Policy defaults for keys and budgets that do not set their own.",
    "Config.fail_open": (
        "Explicit, named opt-outs from fail-closed behaviour. Every enabled one is logged as "
        "a warning at start."
    ),
    "Config.bootstrap": (
        "Scopes, budgets and keys created at start. Create-only and idempotent: an existing "
        "row is never changed by a restart. `serve` creates scopes and budgets only; keys are "
        "created by `spendgate migrate --bootstrap`, which prints each new secret once to a "
        "terminal or writes it to `--secrets-file` (ADR-0032)."
    ),
    "Config.anthropic": "Request header allowlists for the Anthropic endpoint.",
    "Config.elevenlabs": (
        "The ElevenLabs voices callers may use and what each costs (ADR-0054). Every "
        "ElevenLabs deployment shares the list."
    ),
    "Config.routing": "Failover and cooldown behaviour across deployments of one model.",
    "Config.alerts": (
        "Where budget warnings are sent besides the log. Unset: the `spendgate.budget` log "
        "lines only."
    ),
    "Config.observability": "Optional tracing. Prometheus metrics need no setting.",
    # Server
    "Server.listen": "Data-plane address, `host:port`.",
    "Server.admin": (
        "Optional separate listener for `/admin/v1` and `/metrics`. Without it they share the "
        "data port, and `/metrics` then needs an admin key."
    ),
    "Server.max_body_bytes": (
        "Largest accepted audio upload (`/v1/audio/transcriptions`, multipart) in bytes "
        "(default 25 MiB). Larger requests are refused with `request_too_large` before the body "
        "is read in full."
    ),
    "Server.max_json_body_bytes": (
        "Largest accepted JSON request body in bytes (default 1 MiB; 4 MiB before 0.8.0, "
        "ADR-0055). A JSON body takes up to about 50 times its size in memory and up to about "
        "half a second of the event loop per MiB before it is sent, so it has a smaller cap than "
        "an upload. Larger requests are refused with `request_too_large` before the body is read. "
        "Above about 6.8 MiB the gate's memory, and the container, grow with it "
        "([operations](operations.md#request-size-and-memory))."
    ),
    "Server.body_read_timeout_seconds": (
        "Longest a client may take to send its whole request body (default 30). A slower or "
        "stalled upload is refused with HTTP 408 and frees its place at once."
    ),
    "Server.max_request_seconds": (
        "Longest one call or stream may run, end to end (default 900). At the limit the gateway "
        "stops it and settles it as `timeout` (buffered) or `stream_broken` (stream): the actual "
        "usage if seen, else the full hold."
    ),
    "Server.max_concurrent_requests": (
        "Most requests being admitted at once; beyond it the proxy refuses fast. It covers "
        "intake only: a running stream is limited by the key's concurrency."
    ),
    "Server.keep_alive_seconds": (
        "How long an idle client connection stays open (default 75). Keep it above the load "
        "balancer's idle timeout (60 s on many), or the balancer may send a request on a "
        "connection the proxy is closing and answer it with a 502."
    ),
    "Server.graceful_shutdown_seconds": (
        "Drain deadline after `SIGTERM` (default 30): calls still running then are stopped and "
        "settled as cancelled (the full hold once sent, unless usage was seen). Keep it below the "
        "orchestrator's grace period minus any `preStop` wait; set it above `max_request_seconds` "
        "to let every call finish. See the operations guide, Draining on restart."
    ),
    "Server.key_pepper": (
        "Secret used to hash stored key secrets: at least 16 bytes (`openssl rand -hex 32`), or "
        "the configuration is refused. Keep it: changing it invalidates every key."
    ),
    "AdminServer.listen": (
        "Admin address, `host:port`. Keep it on loopback or an internal network. The host is bound "
        "as given: an address, or a name resolved once at start (in Compose, a network alias such "
        "as `spendgate-admin`, so it listens on that one network). `0.0.0.0` binds every "
        "interface, including the one apps reach."
    ),
    # Ledger
    "Ledger.backend": "`sqlite` (one host) or `postgres` (shared use); see the two tables below.",
    "Ledger.currency": "ISO 4217 code of every budget and every recorded cost.",
    "Ledger.lease_seconds": (
        "How long a hold lives without a heartbeat. A hold whose owner died is charged in full "
        "by the sweeper after this time."
    ),
    "Ledger.heartbeat_seconds": (
        "How often a running call renews its hold. Default is `lease_seconds / 3`; it must be "
        "shorter than `lease_seconds`."
    ),
    "Ledger.sweep_seconds": "How often the server charges and releases expired holds.",
    "Ledger.retention_days": (
        "Calls older than this many whole UTC days are deleted once a day. Usage reports cover "
        "only this window."
    ),
    "Ledger.auto_migrate": (
        "Whether `serve` applies pending migrations at start. Unset means `true` for SQLite "
        "(one file on one host) and `false` for Postgres. When false, `serve` refuses a schema "
        "that is behind and says to run `spendgate migrate` (or `serve --migrate`): see "
        "[upgrades](operations.md#upgrades-and-rollbacks)."
    ),
    "Ledger.pool_min": (
        "Postgres only: connections each instance keeps open (default 1). Not used by SQLite."
    ),
    "Ledger.pool_max": (
        "Postgres only: most connections each instance opens (default 10). Size the server's "
        "`max_connections` for this times the number of instances, plus migrations and admin."
    ),
    "Ledger.pool_timeout_seconds": (
        "How long a call waits for a free pooled connection (Postgres), and an admin report for "
        "its turn (both), before it is refused with `ledger_unavailable` (default 10)."
    ),
    "SqliteLedger.kind": "Always `sqlite`.",
    "SqliteLedger.path": (
        "Database file. A relative path is relative to the config file. The file must be mode "
        "0600 and is created that way."
    ),
    "PostgresLedger.kind": "Always `postgres`. Needs the `postgres` extra.",
    "PostgresLedger.dsn": (
        "Secret reference to the connection URL, password included. Use `sslmode=verify-full` "
        "when the server is on another host. Each connection gets lock, statement and "
        "idle-in-transaction timeouts plus TCP keepalives and a TCP user timeout unless the "
        "URL or the server sets them: "
        "see [Postgres connections](operations.md#postgres-connections). A `file:` DSN is "
        "read again on `SIGHUP`; only its password may change there."
    ),
    "PostgresLedger.auth": (
        "Sign in with a short-lived token from the host's cloud identity instead of a password; "
        "the DSN then names the user and carries no password. See "
        "[cloud identity](operations.md#cloud-identity-for-the-database)."
    ),
    "RdsIamAuth.kind": (
        "`rds_iam`: an Amazon RDS or Aurora IAM auth token, signed with the standard AWS "
        "credential chain. Needs the `bedrock` extra (botocore)."
    ),
    "RdsIamAuth.region": "AWS region of the database. Default: the AWS chain's region.",
    "EntraAuth.kind": (
        "`entra`: a Microsoft Entra ID token from `DefaultAzureCredential` (managed or "
        "workload identity, environment) for Azure Database for PostgreSQL. Needs the `azure` "
        "extra."
    ),
    "EntraAuth.scope": "Token audience. The default is the one Azure documents for PostgreSQL.",
    "CloudSqlIamAuth.kind": (
        "`cloudsql_iam`: a Google access token from application default credentials, for "
        "Cloud SQL IAM database sign-in. Needs the `google` extra."
    ),
    # Fx
    "Fx.rates": (
        "Map from currency code to rate: 1 unit of that currency equals this many ledger units, "
        'as a quoted decimal such as `"0.92"`, at most `9223372036.854775807`.'
    ),
    "Fx.as_of": "Date of the rate, `YYYY-MM-DD`. Recorded with every call.",
    "Fx.source": "Where the rate came from, for the audit trail.",
    # CatalogPaths
    "CatalogPaths.paths": (
        "Override files in the catalog format, applied in order after the bundled catalog. "
        "An entry replaces the bundled one with the same id, `effective_from` and `regions`."
    ),
    # Provider / DeploymentSpec
    "Provider.base_url": (
        "Provider API root. `https` only, or `http` for loopback. May be `env:NAME`, read at "
        "start. For `openai` and `azure_openai` the upstream must honour "
        "`max_completion_tokens`: the proxy sends the held output ceiling in that field only, "
        "so an OpenAI-compatible server (vLLM, LiteLLM, ...) that ignores it does not enforce "
        "the ceiling (protocol.md 2.1)."
    ),
    "Provider.auth": (
        "How the proxy authenticates to the provider. For `anthropic`: `api_key` sends the "
        "credential in `x-api-key`, `bearer_token` as `Authorization: Bearer` (an "
        "Anthropic-compatible proxy such as LiteLLM), never both; `bearer_token` is refused on "
        "`api.anthropic.com`, where spendgate sends an API key in `x-api-key` (from memory: "
        "Anthropic's API also takes OAuth access tokens as Bearer, which spendgate does not "
        "store), and `sigv4` is refused (ADR-0062)."
    ),
    "Provider.credential": (
        "Secret reference for the key or token. Not used with `sigv4`, which reads the standard "
        "AWS credential chain. For Vertex AI (`google` with `bearer_token`) it is the "
        "service-account JSON, or `adc` for application default credentials (workload "
        "identity, the metadata server). For `azure_openai` and `azure_speech` with "
        "`bearer_token`, `entra` signs in with the host's Microsoft Entra ID identity "
        "(`DefaultAzureCredential`); Azure OpenAI also takes a static token as a secret "
        "reference, Azure Speech takes `entra` only. A `file:` credential is read again on "
        "`SIGHUP`."
    ),
    "Provider.region": (
        "Provider region, where the adapter needs one (Bedrock, Azure, Vertex AI). Also selects a "
        "catalog entry scoped to this Region (`regions`), if there is one. A Vertex AI deployment "
        "(`google` with `bearer_token`) must use a Region an entry of its id lists: it never "
        "takes the region-less (Gemini API) price, and is refused at start otherwise. An "
        "`openai` deployment on `<label>.api.openai.com` (a data residency or FedRAMP host) has "
        "the region `<label>`: another value is an error, and it is priced only by an entry "
        "that lists that region, never at the global price (ADR-0051)."
    ),
    "Provider.upstream": (
        "What answers `base_url`: `direct` (the provider, or any server whose headers are not "
        "read) or `litellm`: a LiteLLM proxy you run, whose cache hits you are not billed for (a "
        "hosted LiteLLM-based gateway may bill cache hits, and spendgate would book them at zero). "
        "`openai` and `anthropic` only, and refused on `api.openai.com`, an Azure OpenAI host or "
        "`api.anthropic.com`. On `litellm` a 2xx "
        "with LiteLLM's `x-litellm-cache-key` and an `x-litellm-response-cost` of exactly zero is "
        "a response-cache hit, settled at zero (M-52); LiteLLM's model id and stated cost are "
        "recorded per call, never charged (ADR-0063)."
    ),
    "Provider.relay_upstream_headers": (
        "Upstream response headers copied onto the client's answer (a stream's from its head), "
        "e.g. `[x-litellm-model-id, x-litellm-response-cost]`. Each name at most once, from "
        "LiteLLM's: `x-litellm-model-id`, `x-litellm-model-name`, `x-litellm-model-group`, "
        "`x-litellm-response-cost`, `x-litellm-cache-key`, `x-litellm-call-id`, "
        "`x-litellm-version`, `x-litellm-response-duration-ms`, `x-litellm-attempted-retries`, "
        "`x-litellm-attempted-fallbacks`; any other name (such as `x-litellm-model-api-base`, a "
        "backend URL) fails the load. A value is copied only when it is 1 to 200 printable ASCII "
        "characters and contains none of `@`, `://`, `key=`, `token=`, `secret` or `password` "
        "(any case); spendgate's own headers win (ADR-0063)."
    ),
    "Provider.forward_count_tokens": (
        "`anthropic` only (any other provider fails the load). `/v1/messages/count_tokens` is "
        "relayed unbilled (M-53), and Anthropic documents token counting as free on its own API "
        "only, so a count is forwarded to `api.anthropic.com` and to a deployment with "
        "`forward_count_tokens: true`; any other route refuses it with `invalid_request` before "
        "contact (the `claude` CLI then estimates the count locally). Set `true` only for a "
        "server you know does not bill counts (ADR-0062). Unset: `false`."
    ),
    "Provider.api_version": (
        "Azure OpenAI query version; leave unset for the v1 path (recommended). A classic version "
        "must accept `max_completion_tokens`, the only output ceiling field the proxy sends; the "
        "minimum version is not verified here, so prefer the v1 API."
    ),
    "DeploymentSpec.provider": "Provider slug. It must match the provider part of `catalog_id`.",
    "DeploymentSpec.model": (
        "The provider's own model or deployment name. Default: the model part of `catalog_id`."
    ),
    "DeploymentSpec.base_url": (
        "Overrides `providers.<slug>.base_url` for this deployment. May be `env:NAME`."
    ),
    "DeploymentSpec.auth": "Overrides `providers.<slug>.auth` for this deployment.",
    "DeploymentSpec.credential": "Overrides `providers.<slug>.credential` for this deployment.",
    "DeploymentSpec.region": (
        "Overrides `providers.<slug>.region` for this deployment, including for pricing."
    ),
    "DeploymentSpec.api_version": "Overrides `providers.<slug>.api_version` for this deployment.",
    "DeploymentSpec.upstream": "Overrides `providers.<slug>.upstream` for this deployment.",
    "DeploymentSpec.relay_upstream_headers": (
        "Overrides `providers.<slug>.relay_upstream_headers` for this deployment "
        "(`[]` relays none)."
    ),
    "DeploymentSpec.forward_count_tokens": (
        "Overrides `providers.<slug>.forward_count_tokens` for this deployment (`anthropic` only)."
    ),
    # ModelRoute
    "ModelRoute.catalog_id": (
        "Catalog id, `provider/model`. One price entry prices every deployment; no entry in "
        "force means `model_not_priced`. Deployments whose Regions resolve to different entries "
        "are refused at start: route them as separate models. A route with a Vertex AI deployment "
        "or on an OpenAI data residency or FedRAMP host is priced only by entries that list its "
        "Regions."
    ),
    "ModelRoute.deployments": (
        "Candidates in preference order. A throttled or unreachable one is skipped for the "
        "next, at no cost."
    ),
    "ModelRoute.image_defaults": (
        "Image models only. What an image request that leaves `size` or `quality` to the model "
        "(unset or `auto`) is sent with and held at. Unset means such a request is held at the "
        "largest size and the dearest quality the entry prices (about 0.89 USD a picture on GPT "
        "Image 2.6). A value the client names is kept (ADR-0065). Gemini image models take a "
        "size only (ADR-0066)."
    ),
    # ImageDefaults
    "ImageDefaults.size": (
        "Size sent for a size left to the model. GPT Image: `WIDTHxHEIGHT`, edges multiples of "
        "16 and at most 3840, 655,360 to 8,294,400 pixels, a ratio of at most 3:1. Gemini: "
        "`512`, `1K`, `2K` or `4K`, one the entry prices. Checked at start."
    ),
    "ImageDefaults.quality": (
        "Quality sent for a quality left to the model: one the route's catalog entry prices "
        "(`low`, `medium`, `high`, and on GPT Image 2.6 and 2.5 `xhigh` and `max`); none on "
        "Gemini image models. Checked at start."
    ),
    # Limits
    "Limits.rpm": "Requests per minute. Unset means the `defaults.limits.rpm` value applies.",
    "Limits.tpm": (
        "Estimated tokens per minute. Unset means the `defaults.limits.tpm` value applies. The "
        "estimate is the worst case: each image counts at the model's image ceiling, up to 61,000 "
        "tokens on a model without a documented one. Once the call is answered, every token it "
        "reports, text and audio, replaces the estimate; an answer that reports none keeps it."
    ),
    "Limits.concurrency": (
        "Calls in flight at once. Unset means the `defaults.limits.concurrency` value applies."
    ),
    # DefaultLimits
    "DefaultLimits.rpm": "Requests per minute for keys with none of their own. Unset: no limit.",
    "DefaultLimits.tpm": (
        "Estimated tokens per minute for keys with none of their own. Unset: no limit. The "
        "estimate is the worst case, as for a key's own `tpm`."
    ),
    "DefaultLimits.concurrency": (
        "Calls in flight at once, per key, for keys with none of their own. It also bounds the "
        "overrun at a cap crossing (see how-money-is-protected.md). `null` removes the bound."
    ),
    # Defaults
    "Defaults.limits": "Applied to a key for each limit the key does not set itself.",
    "Defaults.max_output_tokens": (
        "Output ceiling for keys with none of their own. If a request, the key and this all "
        "leave it open, the catalog entry's `limits.max_output_tokens` applies. Like a key's, it "
        "has no effect on transcription and speech, which no ceiling can bound upstream (M-19, "
        "M-26)."
    ),
    "Defaults.max_embedding_items": "Most inputs accepted in one embeddings request.",
    "Defaults.strict_overrun": (
        "When a settlement exceeds the hold and breaches the cap, block the budget until an "
        "operator runs `budgets ack-overrun`. A budget can override this."
    ),
    # FailOpen
    "FailOpen.allow_remote_media": (
        "Accept `http(s)` URLs in image positions of request bodies. The provider fetches them "
        "itself and treats them as images; spendgate does not fetch or check what they serve, "
        "and the fetch is a server-side request forgery risk. Off by default: only inline "
        "`data:` URLs are accepted. Inline media must be a png, jpeg, webp or gif image either "
        "way: other types are not priced and are refused."
    ),
    # Routing
    "Routing.max_attempts": "Most deployments tried for one request.",
    "Routing.cooldown_seconds": (
        "How long a deployment is skipped after its circuit breaker opens, or after the "
        "provider answers 429 for a quota or billing reason or with an unreadable `Retry-After`. "
        "A busy 429 cools it for its `Retry-After` as given (seconds or an HTTP-date), or "
        "without one for a random 250 to 500 ms, doubled for each 429 in a row up to this value; "
        "a call that finds every deployment cooling waits up to 1 s for one to come back. A "
        "connect failure alone does not cool a deployment. Must not exceed "
        "`max_cooldown_seconds`."
    ),
    "Routing.failure_threshold_pct": (
        "Failure percentage in the window that puts a deployment into cooldown."
    ),
    "Routing.min_requests": "Requests in the window before the failure percentage counts.",
    "Routing.window_seconds": "Length of the failure window.",
    "Routing.max_cooldown_seconds": "Upper bound on any cooldown.",
    "Routing.connect_timeout_seconds": (
        "How long to wait for the TCP/TLS connection to the provider (DNS included) before the "
        "attempt counts as unreachable. Read and total timeouts are not affected."
    ),
    # Observability
    "Observability.otel": "OpenTelemetry tracing of the hold, forward and settle steps.",
    "Otel.enabled": (
        "Export one span per hold, forward and settle over OTLP/HTTP, and send the provider a "
        "`traceparent` naming the forward span. Needs the `otel` extra (`spendgate[otel]`); "
        "without it `serve` warns at start and traces nothing. The exporter reads the standard "
        "`OTEL_EXPORTER_OTLP_*` variables."
    ),
    "Otel.service_name": "The `service.name` resource attribute of every span.",
    "Otel.trust_inbound_context": (
        "Continue a caller's `traceparent`: its span becomes the parent of the gateway's spans "
        "and its trace id reaches the provider. With a parent-based sampler (the OpenTelemetry "
        "default) the caller's sampled flag then decides whether the call is traced. `false`: "
        "every call starts its own trace and the sampler alone decides. Set `true` only when "
        "the callers are your own traced services (ADR-0036)."
    ),
    # Anthropic
    "Anthropic.allowed_versions": "`anthropic-version` header values the proxy accepts.",
    "Anthropic.allowed_betas": (
        "`anthropic-beta` header values the proxy accepts; a request with any other is refused, "
        "naming it. Empty: none. A beta whose feature Anthropic bills in a way the catalog cannot "
        "price (`context-1m-*`, `fast-mode-*`, `compact-*`, `code-execution-*`, `skills-*`, "
        "`mcp-client-*`) fails the load. The list the `claude` CLI and the Agent SDK send is in "
        "[the recipe](litellm-comparison.md#the-claude-cli-through-a-litellm-proxy) (ADR-0062)."
    ),
    # ElevenLabs
    "ElevenLabs.voices": (
        "Voice id to credit multiplier: what the voice costs per character on your plan against "
        "the standard rate (`1` for a voice at the standard rate; how to find it: "
        "operations.md, ElevenLabs voices). The hold and the charge are the "
        "characters times the catalog price times the multiplier; a voice that is not listed is "
        "refused (`invalid_request`, param `voice`) before anything is held. Empty: every "
        "ElevenLabs call is refused, and `check-config`, `serve` and library mode warn at start. "
        "With several ElevenLabs accounts, list the highest multiplier any of them pays. Read at "
        "start: a change needs a restart."
    ),
    # Bootstrap
    "Bootstrap.scopes": "Scope paths to create, for example `org:acme/project:app`.",
    "Bootstrap.budgets": "Budgets to create. Each scope on the path must exist or be listed.",
    "Bootstrap.keys": "Keys to create: data keys for apps, admin keys for operators.",
    "BootstrapBudget.id": "Stable name; stored as `bootstrap-<id>`. Never recreated once seen.",
    "BootstrapBudget.scope": "Scope path the budget applies to. It must be in `bootstrap.scopes`.",
    "BootstrapBudget.period": "`none` is a lifetime cap; `day` and `month` reset at UTC.",
    "BootstrapBudget.cap": 'Quoted amount in the ledger currency, such as `"50 EUR"`.',
    "BootstrapBudget.soft_pct": "Percentage of the cap that raises a warning, never a refusal.",
    "BootstrapBudget.model_filter": (
        "Apply the budget only to calls whose catalog id (`provider/model`, not the alias) "
        "matches this case-sensitive glob, such as `openai/gpt-6-*`. `check-config` and `serve` "
        "warn when it matches no routed catalog id."
    ),
    "BootstrapBudget.strict_overrun": "Overrides `defaults.strict_overrun` for this budget.",
    "BootstrapKey.name": "Label of the key. A name already in use is left alone.",
    "BootstrapKey.scope": "Scope path of a data key. Give this or `admin_scopes`, not both.",
    "BootstrapKey.admin_scopes": "Makes an admin key with these permissions. Give this or `scope`.",
    "BootstrapKey.models": ("Allow list of aliases or catalog ids. Unset: every routed model."),
    "BootstrapKey.limits": "Rate and concurrency limits of this key.",
    "BootstrapKey.max_output_tokens": "Output ceiling of this key (chat, responses and messages).",
    "BootstrapKey.session_defaults": (
        "Limits for sessions on this key. A request that names a session needs them."
    ),
    "BootstrapKey.session_required": (
        "Refuse every call on this key that does not send `X-Spendgate-Session` "
        "(`invalid_request`), so an agent cannot leave its session limits behind. Needs "
        "`session_defaults`. Like every key setting it applies when the key is created; use "
        "`PATCH /admin/v1/keys/{key_id}` for existing keys (`migrate --bootstrap` warns when "
        "an existing key differs)."
    ),
    "SessionDefaultsSpec.budget": (
        "Cap of one session, inside the shared budgets. It only narrows them: a key whose scope "
        "chain has no other budget is refused (`no_budget`) even when its sessions have a budget "
        "([ADR-0030](adr/0030-session-budgets-only-narrow.md))."
    ),
    "SessionDefaultsSpec.max_steps": "Most requests in one session.",
    "SessionDefaultsSpec.max_seconds": "Wall-clock limit from the first call of a session.",
    "SessionDefaultsSpec.idle_seconds": (
        "A session idle this long is closed and the same id starts a fresh one. Idle means no "
        "call of the session started, was in flight or ended in that time, so set it to a pause, "
        "not to the length of a call ([ADR-0050](adr/0050-a-working-session-is-not-idle.md))."
    ),
    "SessionDefaultsSpec.max_new_sessions_per_hour": (
        "Most new sessions this key may start in an hour, idle restarts included, so minting "
        "session ids cannot dodge the limits. `null` removes the bound."
    ),
    # Alerts
    "Alerts.webhook": (
        "Post each budget warning (`soft_threshold`, `cap_breached`, `blocked`) to one HTTPS "
        "endpoint, signed. Used by `spendgate serve` only; library mode logs them. See "
        "[budget warnings](operations.md#budget-warning-webhook)."
    ),
    "AlertWebhook.url": (
        "Secret reference to the receiver URL (it often carries a token). `https` only, or "
        "`http` for loopback; redirects are not followed."
    ),
    "AlertWebhook.signing_secret": (
        "Secret reference to the HMAC-SHA256 key (UTF-8 text; its UTF-8 bytes are the key). Each "
        "post carries `X-Spendgate-Signature: sha256=<hex>` over the exact body bytes."
    ),
    "AlertWebhook.timeout_seconds": "Longest one delivery attempt may take, end to end.",
    "AlertWebhook.max_attempts": (
        "Tries per warning. A network error, a timeout, a 429 or a 5xx is retried after 1, 2, "
        "4, ... seconds (at most 30); any other answer outside 2xx is final."
    ),
    "AlertWebhook.queue_size": (
        "Warnings waiting to be posted. When full, a new warning is dropped and counted in "
        '`spendgate_alert_webhooks_total{result="dropped"}`; calls are never delayed.'
    ),
}

# Type text for the validated aliases, recognised by their constraints.
_PATTERNS = {
    "^[A-Z]{3}$": "currency code",
    r"^[A-Za-z0-9.\-:\[\]]+:[0-9]{1,5}$": "`host:port`",
    "^[a-z][a-z0-9_]*/.+$": "catalog id `provider/model`",
    "^[A-Za-z0-9][A-Za-z0-9._-]*$": "name",
    "^[A-Za-z0-9][A-Za-z0-9._:-]*(/[A-Za-z0-9][A-Za-z0-9._:-]*)*$": "route name",
    r"^\d{4}-\d{2}-\d{2}$": "date `YYYY-MM-DD`",
    "^[a-z0-9-]+$": "region name",
    "^[A-Za-z0-9]{10,40}$": "ElevenLabs voice id",
}


def _constraints(meta: list[Any]) -> tuple[str | None, str | None]:
    """Pattern text and a numeric bound, from a field's metadata."""
    pattern = bound = None
    low = high = None
    for item in meta:
        if (raw := getattr(item, "pattern", None)) is not None:
            pattern = _PATTERNS.get(raw, "scope path" if raw.startswith("^(org|project") else raw)
        elif isinstance(item, Gt) and item.gt == 0:
            bound = "positive integer"
        elif isinstance(item, Ge):
            low = item.ge
        elif isinstance(item, Le):
            high = item.le
    if low is not None and high is not None:
        bound = f"integer {low} to {high}"
    return pattern, bound


def render_type(field: FieldInfo, links: Callable[[str], str]) -> str:
    return _render(field.annotation, list(field.metadata), links)


# AfterValidator function -> how a string it checks is described.
_VALIDATED_STR: dict[object, str] = {
    check_ref: "secret reference (`env:NAME` or `file:/path`)",
    check_credential_ref: "secret reference (`env:NAME` or `file:/path`), `adc` or `entra`",
    schema._decimal_text: "quoted decimal",
    schema._voice_multiplier: (
        f"integer or quoted decimal, 1 to {schema.MAX_VOICE_MULTIPLIER}, at most 4 decimals"
    ),
}


def _render_str(meta: list[Any]) -> str:
    for m in meta:
        if (text := _VALIDATED_STR.get(getattr(m, "func", None))) is not None:
            return text
    pattern, _ = _constraints(meta)
    return pattern or "string"


def _render(tp: Any, meta: list[Any], links: Callable[[str], str]) -> str:  # noqa: ANN401, PLR0911
    origin = get_origin(tp)
    if origin is Annotated:
        inner, *extra = get_args(tp)
        meta = [
            *meta,
            *(e for e in extra if not isinstance(e, FieldInfo)),
            *(m for e in extra if isinstance(e, FieldInfo) for m in e.metadata),
        ]
        return _render(inner, meta, links)
    if origin in (Union, types.UnionType):
        parts = [a for a in get_args(tp) if a is not type(None)]
        text = " or ".join(_render(a, meta, links) for a in parts)
        return text + (" (optional)" if len(parts) < len(get_args(tp)) else "")
    if origin is Literal:
        return " or ".join(f"`{a}`" for a in get_args(tp))
    if origin is list:
        return f"list of {_render(get_args(tp)[0], [], links)}"
    if origin is dict:
        key, value = get_args(tp)
        return f"map of {_render(key, [], links)} to {_render(value, [], links)}"
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        return links(tp.__name__)
    if tp is Money:
        return 'money string such as `"50 USD"`'
    if tp is bool:
        return "boolean"
    if tp is str or tp is Decimal:
        return _render_str(meta)
    if tp is int:
        _, bound = _constraints(meta)
        return bound or "integer"
    return str(tp)


def render_default(field: FieldInfo) -> str:
    if field.is_required():
        return "required"
    value = field.get_default(call_default_factory=True)
    text = f"`{value}`"
    match value:
        case BaseModel():
            text = "all unset" if not value.model_dump(exclude_none=True) else "see below"
        case None:
            text = "unset"
        case bool():
            text = f"`{str(value).lower()}`"
        case dict():
            text = "`{}`"
        case list():
            text = "`[" + ", ".join(f'"{v}"' for v in value) + "]`"
        case str():
            text = f'`"{value}"`'
    return text


def _model_types(tp: Any) -> list[type[BaseModel]]:  # noqa: ANN401
    found: list[type[BaseModel]] = []
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        return [tp]
    for arg in get_args(tp):
        found.extend(_model_types(arg))
    return found


def _collect() -> list[tuple[type[BaseModel], list[str]]]:
    """Every model reachable from Config, in first-seen order, with where it is used."""
    order: list[type[BaseModel]] = []
    paths: dict[type[BaseModel], list[str]] = {}
    queue: list[tuple[type[BaseModel], str]] = [(schema.Config, "")]
    while queue:
        model, path = queue.pop(0)
        if model not in paths:
            order.append(model)
            paths[model] = []
        if path and path not in paths[model]:
            paths[model].append(path)
        for name, field in model.model_fields.items():
            suffix = _suffix(field.annotation)
            for child in _model_types(field.annotation):
                queue.append((child, f"{path}.{name}".lstrip(".") + suffix))
    return [(m, paths[m]) for m in order]


def _suffix(tp: Any) -> str:  # noqa: ANN401
    inner = [tp]
    if get_origin(tp) in (Union, types.UnionType):
        inner = [a for a in get_args(tp) if a is not type(None)]
    if inner and get_origin(inner[0]) is list:
        return "[]"
    if inner and get_origin(inner[0]) is dict:
        return ".<name>"
    return ""


def generate() -> str:
    models = _collect()
    names = {m.__name__ for m, _ in models}

    def link(name: str) -> str:
        return f"[{name}](#{name.lower()})" if name in names else name

    lines = [
        "# Configuration reference",
        "",
        "<!-- Generated by scripts/gen_config_docs.py from spendgate.config.schema. "
        "Do not edit by hand. -->",
        "",
        "Every key of `spendgate.yaml`. Unknown keys are refused, so a typo fails at start. "
        'Money is a quoted string such as `"50 EUR"`, never a number. Secrets are never '
        "written here: use `env:NAME` or `file:/absolute/path`. Check a file without starting "
        "anything: `spendgate check-config --config spendgate.yaml`. A complete example is "
        "[`examples/config.yaml`](../examples/config.yaml).",
        "",
        "Durations carry their unit in the key name (`*_seconds`). The top-level sections are "
        "in the [Config](#config) table; each linked type has its own table below.",
        "",
    ]
    missing: list[str] = []
    for model, where in models:
        lines += [f"## {model.__name__}", ""]
        if where:
            lines += ["Used at " + ", ".join(f"`{w}`" for w in where) + ".", ""]
        lines += ["| Key | Type | Default | Description |", "|---|---|---|---|"]
        for name, field in model.model_fields.items():
            text = D.get(f"{model.__name__}.{name}")
            if text is None:
                missing.append(f"{model.__name__}.{name}")
                continue
            lines.append(
                f"| `{name}` | {render_type(field, link)} | {render_default(field)} | {text} |"
            )
        lines.append("")
    if missing:
        raise SystemExit(
            "undocumented config keys, add them to D in gen_config_docs.py: " + ", ".join(missing)
        )
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str]) -> int:
    text = generate()
    if "--check" in argv:
        if OUTPUT.read_text() != text:
            print(f"{OUTPUT} is stale: run scripts/gen_config_docs.py", file=sys.stderr)
            return 1
        return 0
    OUTPUT.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
