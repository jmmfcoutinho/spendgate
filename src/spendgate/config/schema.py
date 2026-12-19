"""The typed shape of spendgate.yaml. Every model forbids unknown keys so a typo fails to load.

Money is a quoted string ("50 USD") parsed to `Money`, never a float. Durations keep the unit in
the key name (`*_seconds`), as the docs do; `Settings` exposes milliseconds. Defaults exist only
where the docs give one.
"""

import re
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from spendgate.config.secrets import check_credential_ref, check_ref
from spendgate.core.hosts import ANTHROPIC, AZURE_OPENAI, OPENAI, at_host
from spendgate.core.money import INT64_MAX, AmountTooLarge, Money, MoneyError, parse_limit
from spendgate.core.upstream_facts import LITELLM, LITELLM_PROVIDERS, MAX_RELAYED, relay_name_issue

# Must match providers.anthropic: older SDKs send 2023-06-01; 2026-10-21 is the current version.
ANTHROPIC_VERSIONS = ("2023-06-01", "2026-10-21")
DEFAULT_MAX_BODY_BYTES = 26_214_400  # 25 MiB: protocol.md "25 MB" body and 25 MB transcription file
# 1 MiB (4 MiB before 0.8.0): a JSON body takes up to about 50 times its size before it is sent,
# and the gate charges it 56 times (ADR-0055).
DEFAULT_MAX_JSON_BODY_BYTES = 1_048_576
# Azure Database for PostgreSQL: the token audience Microsoft documents for Entra sign-in.
ENTRA_DB_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"
_SCOPE = r"(org|project|service|user):[A-Za-z0-9._-]+"
_SCOPE_PATH = rf"^{_SCOPE}(/{_SCOPE})*$"
# A route key: segments of letters, digits and `._:-`, joined by `/`, so a name such as
# `anthropic/claude-sonnet-5-5` that a LiteLLM app sends can be routed as it is (ADR-0057).
_NAME_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._:-]*"
_ROUTE_NAME = rf"^{_NAME_SEGMENT}(/{_NAME_SEGMENT})*$"


def _money(value: object) -> Money:
    # No echo of the input; a float is rejected because 0.1 is not 0.1.
    if not isinstance(value, str):
        raise ValueError("must be a quoted amount such as '50 USD'")
    try:
        return parse_limit(value)
    except AmountTooLarge as exc:
        raise ValueError(str(exc)) from None
    except MoneyError:
        raise ValueError("must be a quoted amount such as '50 USD'") from None


def _decimal_text(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(\.[0-9]+)?", value):
        raise ValueError("must be a quoted decimal string such as '0.92'")
    return value


# A voice's credit multiplier (ADR-0054): at least 1, at most `MAX_VOICE_MULTIPLIER`, exact.
MAX_VOICE_MULTIPLIER = 100
_MULTIPLIER = re.compile(r"[0-9]{1,3}(\.[0-9]{1,4})?")
NO_VOICES = (
    "elevenlabs.voices lists no voice, so every call to this route is refused (invalid_request, "
    "param voice): list the voice ids its callers use, each with its credit multiplier "
    "(1 for a voice at the standard rate)"
)


def _voice_multiplier(value: object) -> Decimal:
    # An integer or a quoted decimal: a float is rejected because 1.1 is not 1.1.
    text = str(value) if isinstance(value, int) and not isinstance(value, bool) else value
    if not isinstance(text, str) or not _MULTIPLIER.fullmatch(text):
        raise ValueError("must be an integer or a quoted decimal such as '2.25'")
    multiplier = Decimal(text)
    if not 1 <= multiplier <= MAX_VOICE_MULTIPLIER:
        raise ValueError(f"must be at least 1 and at most {MAX_VOICE_MULTIPLIER}")
    return multiplier


# Betas whose feature Anthropic bills in a way the catalog cannot price (ADR-0062): listing one in
# `anthropic.allowed_betas` fails the load, whatever its date. Every other beta is the operator's
# call; the adapter still refuses in the body what a listed beta would let through unpriced.
PRICED_BETAS = {
    "context-1m-": "a 1M-token context is billed at long-context rates the catalog does not price",
    "fast-mode-": "fast mode is billed at premium rates the catalog does not price",
    "compact-": "server-side compaction runs extra model calls the catalog cannot price",
    "code-execution-": "code execution containers are billed separately",
    "skills-": "skills run in code execution containers, billed separately",
    "mcp-client-": "MCP connector tools are billed per use",
}


def _beta(value: str) -> str:
    for prefix, why in PRICED_BETAS.items():
        if value.startswith(prefix):
            raise ValueError(f"{value} changes what a call costs and cannot be allowed: {why}")
    return value


Amount = Annotated[Money, BeforeValidator(_money)]
AnthropicBeta = Annotated[str, Field(strict=True, min_length=1), AfterValidator(_beta)]
VoiceId = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9]{10,40}$")]
VoiceMultiplier = Annotated[Decimal, BeforeValidator(_voice_multiplier)]
SecretRef = Annotated[str, AfterValidator(check_ref)]
CredentialRef = Annotated[str, AfterValidator(check_credential_ref)]  # a SecretRef or `adc`
PosInt = Annotated[int, Field(strict=True, gt=0, le=INT64_MAX)]
Currency = Annotated[str, Field(strict=True, pattern=r"^[A-Z]{3}$")]  # ISO 4217 code
ScopePath = Annotated[str, Field(strict=True, pattern=_SCOPE_PATH)]
Listen = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9.\-:\[\]]+:[0-9]{1,5}$")]


class _Strict(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", strict=True, arbitrary_types_allowed=True
    )


class AdminServer(_Strict):
    listen: Listen


class Server(_Strict):
    listen: Listen
    admin: AdminServer | None = None
    max_body_bytes: PosInt = DEFAULT_MAX_BODY_BYTES
    max_json_body_bytes: PosInt = DEFAULT_MAX_JSON_BODY_BYTES
    body_read_timeout_seconds: PosInt = 30  # whole-body deadline: a stalled upload frees its slot
    max_request_seconds: PosInt = 900  # one call or stream, end to end (SR-13)
    max_concurrent_requests: PosInt = 128  # not in the docs; the pipeline needs a bound (5.1)
    # Above common load balancer idle timeouts (60 s), so the balancer closes an idle connection
    # first and never reuses one this side already dropped (ADR-0015).
    keep_alive_seconds: PosInt = 75
    # Drain deadline on SIGTERM; must end before the orchestrator's kill (ADR-0015).
    graceful_shutdown_seconds: PosInt = 30
    key_pepper: SecretRef  # HMAC key for stored key secrets (threat model C-01)


class SqliteLedger(_Strict):
    kind: Literal["sqlite"]
    path: Annotated[str, Field(strict=True, min_length=1)]


class RdsIamAuth(_Strict):
    kind: Literal["rds_iam"]
    region: Annotated[str, Field(strict=True, pattern=r"^[a-z0-9-]+$")] | None = None


class EntraAuth(_Strict):
    kind: Literal["entra"]
    scope: Annotated[str, Field(strict=True, min_length=1)] = ENTRA_DB_SCOPE


class CloudSqlIamAuth(_Strict):
    kind: Literal["cloudsql_iam"]


DbAuth = Annotated[RdsIamAuth | EntraAuth | CloudSqlIamAuth, Field(discriminator="kind")]


class PostgresLedger(_Strict):
    kind: Literal["postgres"]
    dsn: SecretRef  # a DSN carries the password, so it is referenced like a secret
    auth: DbAuth | None = None  # a short-lived token as the password of every new connection


class Ledger(_Strict):
    backend: Annotated[SqliteLedger | PostgresLedger, Field(discriminator="kind")]
    currency: Currency
    lease_seconds: PosInt = 60
    heartbeat_seconds: PosInt | None = None  # default lease/3 (ledger-state-machine.md)
    sweep_seconds: PosInt = 30  # how often the server charges and releases expired holds
    retention_days: PosInt = 90
    auto_migrate: bool | None = None  # None: SQLite yes, Postgres no (ADR-0018)
    pool_min: Annotated[int, Field(strict=True, ge=0)] = 1  # Postgres only
    pool_max: PosInt = 10
    pool_timeout_seconds: PosInt = 10  # longest wait for a pooled connection

    @property
    def migrates_on_start(self) -> bool:
        """Whether `serve` (and `--local`) may apply pending migrations without `--migrate`.

        SQLite is one file on one host, so nothing older can be running on it while this
        process starts. Postgres is shared: a schema change there is an operator's step.
        """
        if self.auto_migrate is not None:
            return self.auto_migrate
        return self.backend.kind == "sqlite"

    @model_validator(mode="after")
    def _heartbeat_inside_lease(self) -> Self:
        if self.heartbeat_seconds is not None and self.heartbeat_seconds >= self.lease_seconds:
            raise ValueError("heartbeat_seconds must be shorter than lease_seconds")
        return self

    @model_validator(mode="after")
    def _pool_order(self) -> Self:
        if self.pool_min > self.pool_max:
            raise ValueError("pool_min must not exceed pool_max")
        return self


class Fx(_Strict):
    rates: dict[
        Currency, Annotated[str, AfterValidator(_decimal_text)]
    ]  # 1 unit of key = rate ledger units
    as_of: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
    source: Annotated[str, Field(min_length=1)]


class CatalogPaths(_Strict):
    paths: list[Annotated[str, Field(strict=True, min_length=1)]] = Field(default_factory=list)


ProviderSlug = Literal[
    "openai", "azure_openai", "anthropic", "bedrock", "google", "azure_speech", "elevenlabs"
]
AuthName = Literal["api_key", "bearer_token", "sigv4"]
UpstreamName = Literal["direct", "litellm"]  # what answers a deployment's URL (ADR-0063)


def _relay_names(names: list[str]) -> list[str]:
    """`relay_upstream_headers`: at most 16 distinct names, none that may carry a secret."""
    if len(names) > MAX_RELAYED or len(set(names)) != len(names):
        raise ValueError(f"at most {MAX_RELAYED} header names, each once")
    for name in names:
        if (issue := relay_name_issue(name)) is not None:
            raise ValueError(f"{name!r} {issue}")
    return names


RelayNames = Annotated[list[str], AfterValidator(_relay_names)]


# `upstream: litellm` books a LiteLLM response-cache hit at zero (M-52): a provider's own API bills
# every answer, so its answers are never read as a LiteLLM proxy's.
_FIRST_PARTY = (*OPENAI, *AZURE_OPENAI, *ANTHROPIC)
_LITELLM_FIRST_PARTY = (
    "upstream: litellm is for a LiteLLM proxy you run, not a provider's own API "
    "(api.openai.com, Azure OpenAI or api.anthropic.com): use upstream: direct"
)


def _litellm_only(provider: str, upstream: str | None, counts: bool | None) -> None:
    if upstream == LITELLM and provider not in LITELLM_PROVIDERS:
        raise ValueError(
            f"upstream: litellm is for the openai and anthropic providers, not {provider}"
        )
    if counts is not None and provider != "anthropic":
        raise ValueError(f"forward_count_tokens is for the anthropic provider, not {provider}")


class Provider(_Strict):
    """Per-provider connection defaults that a deployment may override."""

    base_url: Annotated[str, Field(strict=True, min_length=1)] | None = None
    auth: AuthName = "api_key"
    credential: CredentialRef | None = None  # none for sigv4 (the standard AWS chain)
    region: str | None = None
    api_version: str | None = None
    upstream: UpstreamName = "direct"
    relay_upstream_headers: RelayNames = Field(default_factory=list)
    # true: count_tokens may also reach a server other than api.anthropic.com (M-53, ADR-0062).
    forward_count_tokens: bool | None = None  # None: false


class DeploymentSpec(_Strict):
    provider: ProviderSlug
    model: Annotated[str, Field(strict=True, min_length=1)] | None = None  # default: catalog model
    base_url: Annotated[str, Field(strict=True, min_length=1)] | None = None
    auth: AuthName | None = None
    credential: CredentialRef | None = None
    region: str | None = None
    api_version: str | None = None
    upstream: UpstreamName | None = None  # default: the provider's
    relay_upstream_headers: RelayNames | None = None  # default: the provider's
    forward_count_tokens: bool | None = None  # default: the provider's

    @model_validator(mode="after")
    def _upstream_provider(self) -> Self:
        _litellm_only(self.provider, self.upstream, self.forward_count_tokens)
        return self

    def upstream_issues(self, provider: Provider, base_url: str, at: str) -> list[tuple[str, str]]:
        """`upstream: litellm`, its own or its provider's, on a provider's own API host."""
        if (self.upstream or provider.upstream) != LITELLM or not at_host(base_url, *_FIRST_PARTY):
            return []
        where = f"{at}.upstream" if self.upstream else f"providers.{self.provider}.upstream"
        return [(where, _LITELLM_FIRST_PARTY)]

    def counts_of(self, provider: Provider) -> bool:
        """Whether count_tokens may reach this deployment whatever its host: its own or else its
        provider's `forward_count_tokens`."""
        own = self.forward_count_tokens
        return bool(provider.forward_count_tokens if own is None else own)

    def upstream_of(self, provider: Provider) -> tuple[str, tuple[str, ...]]:
        """The upstream and the relayed header names, each its own or else its provider's."""
        names = self.relay_upstream_headers
        relayed = provider.relay_upstream_headers if names is None else names
        return self.upstream or provider.upstream, tuple(relayed)


ImageChoice = Annotated[str, Field(strict=True, min_length=1, max_length=16)]


class ImageDefaults(_Strict):
    """What an image request that leaves `size` or `quality` to the model (unset or `auto`) is sent
    with and held at, in place of the largest size and dearest quality (ADR-0065). Load checks
    each against the route's entry."""

    size: ImageChoice | None = None
    quality: ImageChoice | None = None

    @model_validator(mode="after")
    def _some(self) -> Self:
        if self.size is None and self.quality is None:
            raise ValueError("give size, quality or both")
        return self


class ModelRoute(_Strict):
    """An alias: one catalog id served by ordered deployments (fallback only within the id)."""

    catalog_id: Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9_]*/.+$")]
    deployments: Annotated[list[DeploymentSpec], Field(min_length=1)]
    image_defaults: ImageDefaults | None = None  # image models only


# Calls in flight per key when neither the key nor `defaults.limits` says otherwise: it bounds
# the overrun at a cap crossing (how-money-is-protected.md) and matches the Compose reference.
DEFAULT_CONCURRENCY = 16
# New sessions per key and hour once a key has `session_defaults`, so minting ids cannot dodge
# the session limits at an unbounded rate (TH-09). `null` is the explicit opt-out.
DEFAULT_NEW_SESSIONS_PER_HOUR = 60


class Limits(_Strict):
    rpm: PosInt | None = None
    tpm: PosInt | None = None
    concurrency: PosInt | None = None


class DefaultLimits(Limits):
    """`defaults.limits`: like a key's limits, but concurrency is bounded unless set to null."""

    concurrency: PosInt | None = DEFAULT_CONCURRENCY


class Defaults(_Strict):
    limits: DefaultLimits = Field(default_factory=DefaultLimits)
    max_output_tokens: PosInt | None = None
    max_embedding_items: PosInt = 256
    strict_overrun: bool = True


class FailOpen(_Strict):
    """Explicit, named opt-outs. Each enabled one is logged as a warning at start."""

    allow_remote_media: bool = False  # SSRF: provider-side fetch of URLs in bodies


class Routing(_Strict):
    max_attempts: PosInt = 2
    cooldown_seconds: PosInt = 5  # LiteLLM defaults, as `core.health.HealthConfig`
    failure_threshold_pct: Annotated[int, Field(strict=True, ge=1, le=100)] = 50
    min_requests: PosInt = 5
    window_seconds: PosInt = 60
    max_cooldown_seconds: PosInt = 300
    connect_timeout_seconds: PosInt = 10

    @model_validator(mode="after")
    def _cooldown_order(self) -> Self:
        if self.cooldown_seconds > self.max_cooldown_seconds:
            raise ValueError("cooldown_seconds must not exceed max_cooldown_seconds")
        return self


class Otel(_Strict):
    """OpenTelemetry tracing (the `otel` extra). The exporter reads the standard OTEL_* vars."""

    enabled: bool = False
    service_name: Annotated[str, Field(strict=True, min_length=1, max_length=128)] = "spendgate"
    # Off: a caller's traceparent could force or suppress sampling and name the trace (ADR-0036).
    trust_inbound_context: bool = False


class Observability(_Strict):
    otel: Otel = Field(default_factory=Otel)


class Anthropic(_Strict):
    allowed_versions: list[str] = Field(default_factory=lambda: list(ANTHROPIC_VERSIONS))
    allowed_betas: list[AnthropicBeta] = Field(default_factory=list)


class ElevenLabs(_Strict):
    # The voices callers may name, each with what it costs per character against the standard
    # rate. Empty: every ElevenLabs call is refused (ADR-0054).
    voices: dict[VoiceId, VoiceMultiplier] = Field(default_factory=dict)


class BootstrapBudget(_Strict):
    id: Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]
    scope: ScopePath
    period: Literal["none", "day", "month"]
    cap: Amount
    soft_pct: Annotated[int, Field(strict=True, ge=1, le=99)] = 80
    model_filter: str | None = None
    strict_overrun: bool | None = None  # None = defaults.strict_overrun


class SessionDefaultsSpec(_Strict):
    budget: Amount | None = None
    max_steps: PosInt | None = None
    max_seconds: PosInt | None = None
    idle_seconds: PosInt | None = None
    max_new_sessions_per_hour: PosInt | None = DEFAULT_NEW_SESSIONS_PER_HOUR


class BootstrapKey(_Strict):
    name: Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]
    scope: ScopePath | None = None  # data keys
    admin_scopes: list[Literal["usage:read", "keys:write", "budgets:write"]] | None = None
    models: list[str] | None = None  # allow list: aliases or catalog ids; None = every routed model
    limits: Limits = Field(default_factory=Limits)
    max_output_tokens: PosInt | None = None
    session_defaults: SessionDefaultsSpec | None = None
    session_required: bool = False  # every call must send X-Spendgate-Session

    @model_validator(mode="after")
    def _data_xor_admin(self) -> Self:
        if (self.scope is None) == (self.admin_scopes is None):
            raise ValueError("give exactly one of scope (data key) or admin_scopes (admin key)")
        if self.session_required and self.session_defaults is None:
            raise ValueError("session_required needs session_defaults")
        return self


class Bootstrap(_Strict):
    """Create-only and idempotent: existing rows are never changed by a restart."""

    scopes: list[ScopePath] = Field(default_factory=list)
    budgets: list[BootstrapBudget] = Field(default_factory=list)
    keys: list[BootstrapKey] = Field(default_factory=list)


class AlertWebhook(_Strict):
    """Budget warnings posted to one operator endpoint, signed, off the request path."""

    url: SecretRef  # a webhook URL often carries a token, so it is referenced like a secret
    signing_secret: SecretRef  # HMAC-SHA256 key for the signature header
    timeout_seconds: PosInt = 5  # one delivery attempt, end to end
    max_attempts: Annotated[int, Field(strict=True, ge=1, le=10)] = 5
    queue_size: Annotated[int, Field(strict=True, ge=1, le=100_000)] = 1000


class Alerts(_Strict):
    webhook: AlertWebhook | None = None


class Config(_Strict):
    server: Server
    ledger: Ledger
    fx: Fx | None = None
    catalog: CatalogPaths = Field(default_factory=CatalogPaths)
    providers: dict[ProviderSlug, Provider] = Field(default_factory=dict)
    models: dict[Annotated[str, Field(strict=True, pattern=_ROUTE_NAME)], ModelRoute]
    defaults: Defaults = Field(default_factory=Defaults)
    fail_open: FailOpen = Field(default_factory=FailOpen)
    bootstrap: Bootstrap = Field(default_factory=Bootstrap)
    anthropic: Anthropic = Field(default_factory=Anthropic)
    elevenlabs: ElevenLabs = Field(default_factory=ElevenLabs)
    routing: Routing = Field(default_factory=Routing)
    alerts: Alerts = Field(default_factory=Alerts)
    observability: Observability = Field(default_factory=Observability)

    @model_validator(mode="after")
    def _upstream_providers(self) -> Self:
        for slug, provider in self.providers.items():
            _litellm_only(slug, provider.upstream, provider.forward_count_tokens)
        return self
