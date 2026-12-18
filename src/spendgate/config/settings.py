"""What loading spendgate.yaml produces: typed, validated settings with secrets resolved.

`config.load` builds these; everything else only reads them. Secret values stay in `Secret`
holders, hidden from reprs and messages.
"""

import shlex
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from spendgate.config.azure import broad_chain
from spendgate.config.schema import Config
from spendgate.config.secrets import AZURE_ENTRA, Secret
from spendgate.core.catalog import Catalog, ModelNotPriced, PriceEntry
from spendgate.core.health import HealthConfig
from spendgate.core.hosts import url_host
from spendgate.core.money import FxSnapshot
from spendgate.core.policy import model_filter_matches
from spendgate.core.price_regions import shadowing

_MS = 1000


@dataclass(frozen=True, slots=True)
class ResolvedDeployment:
    """A routable target with its credential resolved (hidden from reprs)."""

    provider: str
    base_url: str
    model: str
    auth: str
    region: str | None
    api_version: str | None
    credential: Secret | None
    ambient: bool = False  # `credential: adc`: the host's own cloud identity, no stored secret
    upstream: str = "direct"  # `litellm`: a LiteLLM proxy's headers are read (ADR-0063)
    relay_headers: tuple[str, ...] = ()
    forward_count_tokens: bool = False  # count_tokens may reach a host other than Anthropic's


def is_vertex(provider: str, auth: str) -> bool:
    """A Google Vertex AI deployment: the `google` adapter with bearer-token auth."""
    return provider == "google" and auth == "bearer_token"


_OPENAI_HOST = ".api.openai.com"


def residency_region(provider: str, base_url: str) -> str | None:
    """The region of an OpenAI data residency or FedRAMP host (`eu.api.openai.com` -> `eu`).

    OpenAI bills those hosts at their own rates (ADR-0051), so the label is the deployment's
    region whatever it is: one the catalog does not list leaves the route unpriced. The host is
    read as the HTTP client that sends the call reads it (`url_host`), and as `billing.at_host`
    reads it, so a host with the regional price is OpenAI's own on a rejected call too.
    """
    if provider != "openai":
        return None
    host = url_host(base_url)
    label = host.removesuffix(_OPENAI_HOST)
    return label if label != host and label else None


def openai_own_host(base_url: str) -> bool:
    """`api.openai.com` or one of its subdomains, read as `billing.openai_host` reads it."""
    host = url_host(base_url)
    return host == _OPENAI_HOST[1:] or host.endswith(_OPENAI_HOST)


@dataclass(frozen=True, slots=True)
class Route:
    alias: str
    catalog_id: str
    deployments: tuple[ResolvedDeployment, ...]
    # Priced only by entries that list each deployment's Region, never by a region-less one: a
    # route with a Vertex AI deployment, whose region-less entries are Gemini API prices
    # (ADR-0034), or one on an OpenAI data residency or FedRAMP host (ADR-0051).
    listed_only: bool = False
    # (field, value) sent and held for an image `size` or `quality` left to the model (ADR-0065).
    image_defaults: tuple[tuple[str, str], ...] = ()

    def with_image_defaults[V](self, body: Mapping[str, V | str]) -> dict[str, V | str]:
        """A copy of `body` with the route's `image_defaults` in place of each `size` or `quality`
        it leaves to the model (unset or `auto`): what is sent, and so held (ADR-0065). Other
        routes have none: load refuses `image_defaults` on a model that is not of mode image."""
        chosen = {f: v for f, v in self.image_defaults if body.get(f) in (None, "auto")}
        return {**body, **chosen}

    def price(self, catalog: Catalog, now: int) -> PriceEntry:
        """The one entry that prices every deployment at `now` (ADR-0028 point 4), or raises
        `ModelNotPriced`."""
        provider, _, model = self.catalog_id.partition("/")
        regions = [d.region for d in self.deployments]
        return catalog.lookup_route(provider, model, regions, now, listed_only=self.listed_only)


@dataclass(frozen=True, slots=True)
class WebhookTarget:
    """`alerts.webhook` with its URL and signing secret resolved (both hidden from reprs)."""

    url: Secret  # a webhook URL often carries a token: it is never logged
    signing_secret: Secret
    timeout_seconds: int
    max_attempts: int
    queue_size: int


@dataclass(frozen=True, slots=True)
class Settings:
    """Everything the gateway needs, validated. Secrets are `Secret` holders."""

    source: Path
    config: Config
    catalog: Catalog
    catalog_documents: tuple[Mapping[str, object], ...]
    catalog_sha256: str  # combined hash of every catalog file, recorded on calls (T-CAT-05)
    fx: tuple[FxSnapshot, ...]
    key_pepper: Secret
    ledger_dsn: Secret | None  # postgres only
    ledger_path: Path | None  # sqlite only, resolved against the config file's directory
    routes: Mapping[str, Route]
    alert_webhook: WebhookTarget | None = None  # `spendgate serve` posts budget warnings here
    override_warnings: tuple[str, ...] = ()  # own regional prices older than own global ones

    @property
    def ledger_currency(self) -> str:
        return self.config.ledger.currency

    @property
    def lease_ms(self) -> int:
        return self.config.ledger.lease_seconds * _MS

    @property
    def sweep_ms(self) -> int:
        return self.config.ledger.sweep_seconds * _MS

    @property
    def heartbeat_ms(self) -> int:
        beat = self.config.ledger.heartbeat_seconds
        return beat * _MS if beat is not None else self.lease_ms // 3

    @property
    def health(self) -> HealthConfig:
        r = self.config.routing
        return HealthConfig(
            cooldown_ms=r.cooldown_seconds * _MS,
            failure_threshold_pct=r.failure_threshold_pct,
            min_requests=r.min_requests,
            window_ms=r.window_seconds * _MS,
            max_cooldown_ms=r.max_cooldown_seconds * _MS,
        )

    def fail_open_summary(self) -> list[str]:
        """Lines the gateway logs (as warnings) at start: every enabled opt-out, or none."""
        lines = []
        if self.config.fail_open.allow_remote_media:
            lines.append(
                "fail_open.allow_remote_media is ON: URLs in request bodies are accepted and "
                "fetched by the provider (SSRF exposure)"
            )
        return lines or ["fail_open: no opt-outs enabled"]

    def unverified_summary(self) -> str | None:
        """One warning line naming the catalog entries with `verified: false`, or None."""
        return unverified_summary(self.catalog)

    def superseded_summary(self) -> str | None:
        """One warning line when an unverified entry supersedes a verified one, or None."""
        ids = self.catalog.unverified_over_verified()
        if not ids:
            return None
        more = f" and {len(ids) - _IDS_SHOWN} more" if len(ids) > _IDS_SHOWN else ""
        verb = "entry supersedes" if len(ids) == 1 else "entries supersede"
        return (
            f"{len(ids)} unverified catalog {verb} a verified price of the same id: "
            f"{', '.join(ids[:_IDS_SHOWN])}{more}"
        )

    def outdated_overrides_summary(self, now_ms: int | None) -> str | None:
        """One warning line when a later-dated bundled entry supersedes an override, or None."""
        return outdated_summary(self.catalog, now_ms)

    def shadowed_overrides_summary(self, now_ms: int | None) -> str | None:
        """One warning line when a bundled Region-scoped entry prices a Region a routed deployment
        uses instead of a region-less override, or None.

        A Vertex AI deployment is left out: a region-less `google` entry is the Gemini API's price
        and never prices it (ADR-0034), so no regional copy of one belongs there.
        """
        routed: dict[str, set[str]] = {}
        for route in self.routes.values():
            regions = routed.setdefault(route.catalog_id, set())
            regions.update(
                d.region
                for d in route.deployments
                if d.region is not None and not is_vertex(d.provider, d.auth)
            )
        return shadowed_summary(self.catalog, now_ms, routed, str(self.source))

    def unlisted_regions(self) -> list[str]:
        """A warning per routed deployment Region that no entry of its Region-scoped id lists.

        Not an error: such a Region is priced by the region-less entry, which may be right. But
        a Region spelled differently from the catalog (`swedencental`) would get that price too,
        so it is named at start with the Regions the catalog does list. A Vertex AI route
        never falls back (ADR-0034): load refuses its unlisted Regions instead.
        """
        lines: dict[str, None] = {}
        for alias, route in self.routes.items():
            provider, _, model = route.catalog_id.partition("/")
            listed = self.catalog.listed_regions(provider, model)
            if not listed or route.listed_only:
                continue
            shown = ", ".join(listed[:_REGIONS_SHOWN])
            more = (
                f" and {len(listed) - _REGIONS_SHOWN} more" if len(listed) > _REGIONS_SHOWN else ""
            )
            for region in (d.region for d in route.deployments):
                if region is not None and region not in listed:
                    line = (
                        f"models.{alias} region {region!r} is listed by no entry of "
                        f"{route.catalog_id}, so it takes the region-less price (Regions listed "
                        f"for that id: {shown}{more})"
                    )
                    lines[line] = None
        return list(lines)

    def entra_summary(self, env: Mapping[str, str], *, ledger: bool = True) -> str | None:
        """One warning line when Entra ID is used and azure-identity's chain is not narrowed to
        one kind of credential in `env` (the process environment), or None. `ledger` is False in
        library mode, which never signs in to the configured database."""
        aliases = [
            f"models.{alias}"
            for alias, route in self.routes.items()
            if any(d.ambient and d.provider in AZURE_ENTRA for d in route.deployments)
        ]
        users = aliases[:_IDS_SHOWN]
        if len(aliases) > _IDS_SHOWN:
            users.append(f"{len(aliases) - _IDS_SHOWN} more")
        backend = self.config.ledger.backend
        auth = backend.auth if ledger and backend.kind == "postgres" else None
        if auth is not None and auth.kind == "entra":
            users.append("ledger.backend.auth")
        return broad_chain(users, env)

    def unmatched_filters(self) -> list[str]:
        """A warning per bootstrap budget whose `model_filter` matches no routed catalog id.

        Not an error: the routes may grow into the filter later. Until then the budget takes
        part in no hold; the usual cause is a filter written against an alias.
        """
        routed = sorted({r.catalog_id for r in self.routes.values()})
        shown = ", ".join(routed[:_IDS_SHOWN])
        return [
            f"bootstrap.budgets.{i}.model_filter {b.model_filter!r} matches no routed catalog "
            f"id, so the budget never applies (filters match catalog ids such as {shown}, "
            "not aliases)"
            for i, b in enumerate(self.config.bootstrap.budgets)
            if b.model_filter is not None
            and not any(model_filter_matches(b.model_filter, m) for m in routed)
        ]


def unpriced_write_routes(
    routes: Mapping[str, Route], catalog: Catalog, now_ms: int | None
) -> list[str]:
    """A warning per chat or Responses `openai` route to a server other than OpenAI's own whose
    price has no `cache_write_per_mtok` (M-50, ADR-0060).

    Not an error: a model there may never write a cache. But writes it reports cost at least the
    call's hold, which can be far below the bill (a long prompt written for 1 hour, a short answer).
    Without a clock, only when no entry of the id has a write price: one that has it, such as an
    override of a bundled entry, may be the one in force.
    """
    lines = []
    for alias, route in routes.items():
        if not any(
            d.provider == "openai" and not openai_own_host(d.base_url) for d in route.deployments
        ):
            continue
        try:
            entries = (
                [route.price(catalog, now_ms)]
                if now_ms is not None
                else [e for e in catalog.entries() if e.id == route.catalog_id]
            )
        except ModelNotPriced:
            continue  # already refused
        if entries and all(
            e.mode in _CACHED_MODES and e.meters.cache_write_per_mtok is None for e in entries
        ):
            lines.append(
                f"models.{alias}: {route.catalog_id} has no cache_write_per_mtok and is served by "
                "an OpenAI-compatible server, not OpenAI: cache writes it reports cost at least "
                "the call's hold, which can be below the bill; price them (for an Anthropic "
                "model behind LiteLLM, its 1-hour write price)"
            )
    return lines


_CACHED_MODES = ("chat", "responses")  # what a LiteLLM proxy may cache a prompt for
_IDS_SHOWN = 5
_REGIONS_SHOWN = 10


def unverified_summary(catalog: Catalog) -> str | None:
    """A warning naming how many effective entries have `verified: false` and the first few ids."""
    ids = sorted({e.price_id for e in catalog.entries() if not e.verified})
    if not ids:
        return None
    shown = ", ".join(ids[:_IDS_SHOWN])
    more = f" and {len(ids) - _IDS_SHOWN} more" if len(ids) > _IDS_SHOWN else ""
    noun = "entry has" if len(ids) == 1 else "entries have"
    return (
        f"{len(ids)} catalog {noun} unverified prices (verified: false; not compared with the "
        f"provider's page): {shown}{more}"
    )


def outdated_summary(catalog: Catalog, now_ms: int | None) -> str | None:
    """Each override a bundled entry supersedes on `now_ms` or later, and by which: one warning."""
    by: dict[str, list[str]] = {}
    for ours, bundled in catalog.bundled_over_override(now_ms):
        by.setdefault(ours, []).append(bundled)
    if not by:
        return None
    shown = ", ".join(f"{o} by {' and '.join(b)}" for o, b in list(by.items())[:_IDS_SHOWN])
    more = f" and {len(by) - _IDS_SHOWN} more" if len(by) > _IDS_SHOWN else ""
    noun = "entry is" if len(by) == 1 else "entries are"
    return (
        f"{len(by)} catalog override {noun} superseded by a bundled entry of the same id dated "
        f"after it, from that entry's date: {shown}{more}"
    )


type _Shadowed = dict[str, dict[str, tuple[PriceEntry, PriceEntry, list[str]]]]


def shadowed_summary(
    catalog: Catalog,
    now_ms: int | None,
    routed: Mapping[str, Collection[str]],
    config: str = "spendgate.yaml",
) -> str | None:
    """Each region-less override a bundled Region-scoped entry replaces on `now_ms` or later in a
    Region a deployment uses, by which entry and in which Regions: one warning.

    `routed`: catalog id -> the Regions its routes' deployments have. A Region no deployment
    uses is not named, so an override kept for deployments without a Region warns about nothing.
    An `openai/*` copy needs OpenAI's regional multiplier: its `catalog draft` command is shown.
    """
    by = _shadowed(catalog, now_ms, routed)
    if not by:
        return None
    items = [
        _shadowed_item(ours, bundled, regions, config)
        for theirs in list(by.values())[:_IDS_SHOWN]
        for ours, bundled, regions in theirs.values()
    ]
    more = f"; and {len(by) - _IDS_SHOWN} more" if len(by) > _IDS_SHOWN else ""
    noun = "override is" if len(by) == 1 else "overrides are"
    openai = any(o.provider == "openai" for t in by.values() for o, _, _ in t.values())
    remedy = (
        "; for an `openai/*` id, with the command shown, at OpenAI's multiplier" if openai else ""
    )
    return (
        f"{len(by)} region-less catalog {noun} not used in Regions your deployments use: a "
        "bundled entry of the same id scoped to them prices them instead, whatever the dates: "
        f"{'; '.join(items)}{more}. To keep an override's price in those Regions, add a copy of "
        f"it with the same `regions`{remedy}"
    )


def _shadowed(
    catalog: Catalog, now_ms: int | None, routed: Mapping[str, Collection[str]]
) -> _Shadowed:
    """Override price id -> bundled entry -> (override, bundled, its routed Regions), sorted."""
    entries = catalog.entries()
    ours = [e for e in entries if e.key in catalog.override_keys]
    theirs = [e for e in entries if e.key not in catalog.override_keys]
    today = None if now_ms is None else datetime.fromtimestamp(now_ms // 1000, tz=UTC).date()
    found = sorted(
        shadowing(ours, theirs, today), key=lambda f: (f[0].price_id, f[1].described(), f[2])
    )
    by: _Shadowed = {}
    for o, b, region in found:
        if region in routed.get(o.id, ()):
            row = by.setdefault(o.price_id, {}).setdefault(b.described(), (o, b, []))
            row[2].append(region)
    return by


def _shadowed_item(ours: PriceEntry, bundled: PriceEntry, regions: list[str], config: str) -> str:
    """`<override> by <bundled> in <Regions>`, with the `catalog draft` command for OpenAI."""
    more = f" and {len(regions) - _REGIONS_SHOWN} more" if len(regions) > _REGIONS_SHOWN else ""
    item = f"{ours.price_id} by {bundled.price_id} in {', '.join(regions[:_REGIONS_SHOWN])}{more}"
    if ours.provider != "openai":
        return item
    times = format(bundled.price_multiplier, "f")
    return (
        f"{item} (`spendgate catalog draft --config {shlex.quote(config)} --like {ours.id} --as "
        f"{ours.id} --regions {','.join(regions)} --multiplier {times} --out <file>`, then list "
        "<file> in catalog.paths)"
    )


@dataclass(frozen=True, slots=True)
class CheckReport:
    """Result of `check_config`: nothing is started."""

    errors: tuple[str, ...]
    unpriced: tuple[str, ...]  # routed catalog ids without a price
    unverified: str | None = None  # warning line when the catalog has unverified prices
    unmatched_filters: tuple[str, ...] = ()  # bootstrap budgets whose filter matches no route
    superseded: str | None = None  # warning line when unverified entries replace verified ones
    unlisted_regions: tuple[str, ...] = ()  # deployment Regions their Region-scoped id never lists
    entra: str | None = None  # warning line when Entra ID may sign in as any identity of the host
    outdated_overrides: str | None = (
        None  # warning line when a bundled entry supersedes an override
    )
    override_warnings: tuple[str, ...] = ()  # own regional prices older than own global ones
    # warning line when a bundled Region-scoped entry prices its Regions instead of an override
    shadowed_overrides: str | None = None

    @property
    def ok(self) -> bool:
        return not self.errors
