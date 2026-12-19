"""Whether a route's deployments share one price, and which entries may give it.

One route has one price (ADR-0028, point 4). A Vertex AI deployment (ADR-0034) and one on an
OpenAI data residency or FedRAMP host (ADR-0051) are priced only by an entry that lists their
Region, never by the region-less one, which is another product's or another host's price.
"""

import shlex
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import NamedTuple

from spendgate.config.schema import Config, DeploymentSpec, Provider
from spendgate.config.settings import ResolvedDeployment, Route, is_vertex, residency_region
from spendgate.core.catalog import DEPRECATED, Catalog, ModelNotPriced, PriceEntry
from spendgate.core.image_output import default_problem

HINT = " (price it in a catalog.paths file, or draft a stand-in with `spendgate catalog draft`)"


def _unpriced(
    catalog: Catalog, catalog_id: str, region: str | None, now_ms: int | None, listed_only: bool
) -> str | None:
    """None when an entry prices the deployment, else why not (the catalog's reason, or "")."""
    provider, _, model = catalog_id.partition("/")
    if now_ms is None:  # date-independent: could any entry ever price this deployment?
        return None if catalog.could_price(provider, model, region, listed_only=listed_only) else ""
    try:
        catalog.lookup(provider, model, now_ms, region, listed_only=listed_only)
    except ModelNotPriced as missing:
        return missing.reason
    return None


class Placement(NamedTuple):
    """Where a route's deployments are, and whether a region-less entry may price them."""

    regions: list[str | None]
    listed_only: bool  # Vertex AI (ADR-0034), an OpenAI data residency host (ADR-0051)


def price_issue(
    catalog: Catalog, catalog_id: str, where: Placement, now_ms: int | None, unpriced_ids: list[str]
) -> str | None:
    """Why the route's deployments do not share one price (ADR-0028, 0034, 0051), or None."""
    regions, listed_only = where
    why = {
        r: _unpriced(catalog, catalog_id, r, now_ms, listed_only) for r in dict.fromkeys(regions)
    }
    unpriced = [r for r, reason in why.items() if reason is not None]
    provider, _, model = catalog_id.partition("/")
    if unpriced:
        unpriced_ids.append(catalog_id)
        if listed_only:
            return _listed_unpriced(catalog_id, unpriced, catalog.listed_regions(provider, model))
        # A model past its deprecation date is in the catalog: say why it has no price now.
        dead = ": the model is past its deprecation date" if DEPRECATED in why.values() else ""
        if len(unpriced) == len(set(regions)):
            return f"{catalog_id} has no price in the catalog{dead}{HINT}"
        return f"{catalog_id} has no price in the catalog for {_places(unpriced)}{dead}{HINT}"
    split = catalog.split_by_region(provider, model, regions, now_ms, listed_only=listed_only)
    if split is None:
        return None
    prices = ", ".join(f"{_places([r])} -> {e.price_id_in(r)}" for r, e in split.items())
    return (
        f"deployments resolve to different prices ({prices}); one route has one price, "
        "so route differently-priced Regions as separate models"
    )


def _listed_unpriced(catalog_id: str, unpriced: list[str | None], listed: tuple[str, ...]) -> str:
    """A Vertex AI route never takes a region-less (Gemini API) price (ADR-0034), nor a route on
    an OpenAI data residency or FedRAMP host the global price (ADR-0051)."""
    known = (
        f"Regions listed for that id: {', '.join(listed)}" if listed else "no entry of it lists one"
    )
    if catalog_id.startswith("google/"):
        return (
            f"{catalog_id} has no Vertex AI price for {_places(unpriced)}: a Vertex deployment is "
            f"priced only by an entry that lists its Region, never by the region-less Gemini API "
            f"price ({known}){HINT}"
        )
    return (
        f"{catalog_id} has no price for {_places(unpriced)}: a deployment on an OpenAI data "
        "residency or FedRAMP host (<region>.api.openai.com) is priced only by an entry that "
        f"lists that region, never by the global price ({known}){HINT}"
    )


def _places(regions: list[str | None]) -> str:
    named = [f"region {r}" for r in regions if r is not None]
    return ", ".join(named + ["a deployment without a region"] * (None in regions))


def placed_as(
    spec: DeploymentSpec, prov: Provider, built: ResolvedDeployment | None
) -> tuple[str | None, bool]:
    """A deployment's Region, and whether only an entry that lists it may price it: a Vertex AI
    deployment (ADR-0034) or one on an OpenAI data residency or FedRAMP host (ADR-0051)."""
    if built is None:  # already refused: placed as configured
        return spec.region or prov.region, is_vertex(spec.provider, spec.auth or prov.auth)
    host = residency_region(built.provider, built.base_url)
    return built.region, is_vertex(built.provider, built.auth) or host is not None


class Overrides(NamedTuple):
    """The entries `catalog.paths` files give, and the config file that lists them."""

    entries: frozenset[str]  # as `PriceEntry.described()` spells them
    config: str


def operator_entries(documents: Sequence[Mapping[str, object]]) -> frozenset[str]:
    """The entries `catalog.paths` files give (all documents after the bundled one), as
    `PriceEntry.described()` spells them: `id@date`, or `id@date~region,...`."""
    found: set[str] = set()
    for doc in documents[1:]:
        models = doc.get("models")
        for m in models if isinstance(models, list) else ():
            if isinstance(m, Mapping):
                scope = m.get("regions")
                where = "~" + ",".join(map(str, scope)) if isinstance(scope, list) else ""
                found.add(f"{m.get('id')}@{m.get('effective_from')}{where}")
    return frozenset(found)


class Skipped(NamedTuple):
    """What `shadowed_override` found: a refusal, or a warning, or neither."""

    refusal: str | None = None
    warning: str | None = None


def shadowed_override(
    catalog: Catalog,
    catalog_id: str,
    regions: Sequence[str | None],
    overrides: Overrides,
    now_ms: int | None,
) -> Skipped:
    """An operator's region-less OpenAI price that a deployment with a region would skip.

    An entry that lists the deployment's region wins over every region-less one (ADR-0028), and
    a data residency route takes nothing else (ADR-0051). On every date from `now_ms` on (without
    a clock, from the operator's newest entry of the id on) when the operator's region-less entry
    is the one the global host takes: a bundled regional entry in force that is not newer is
    refused; an operator's own regional entry that is older is only warned about, since a region
    may be priced differently on purpose.
    """
    provider, _, model = catalog_id.partition("/")
    operator = overrides.entries
    entries = [e for e in catalog.entries() if e.id == catalog_id]
    own = [e.effective_from for e in entries if e.described() in operator]
    if provider != "openai" or not any(
        e.regions is None and e.price_id in operator for e in entries
    ):
        return Skipped()
    start = max(own) if now_ms is None else datetime.fromtimestamp(now_ms // 1000, tz=UTC).date()
    warning = None
    for day in sorted({start} | {e.effective_from for e in entries if e.effective_from > start}):
        plain = _at(catalog, provider, model, day, None)
        if plain is None or plain.described() not in operator:
            continue
        for region in dict.fromkeys(r for r in regions if r is not None):
            scoped = _at(catalog, provider, model, day, region)
            if scoped is None:
                continue
            if scoped.described() not in operator:
                if scoped.effective_from <= plain.effective_from:
                    return Skipped(_remedy(plain, scoped, region, overrides.config))
            elif scoped.effective_from < plain.effective_from and warning is None:
                times = _uplift(entries, region, operator)
                warning = _stale(
                    plain, scoped, region, _command(overrides.config, plain, region, times)
                )
    return Skipped(None, warning)


def _uplift(entries: Sequence[PriceEntry], region: str, operator: frozenset[str]) -> str:
    """The bundled regional multiplier for `region`, or a placeholder when there is none."""
    bundled = (
        e for e in entries if e.regions and region in e.regions and e.described() not in operator
    )
    found = next(bundled, None)
    return "<multiplier>" if found is None else format(found.price_multiplier, "f")


def _command(config: str, plain: PriceEntry, region: str, times: str) -> str:
    return (
        f"`spendgate catalog draft --config {shlex.quote(config)} --like {plain.id} --as "
        f"{plain.id} --regions {region} --multiplier {times} --out <file>`, then list <file> in "
        "catalog.paths"
    )


def _remedy(plain: PriceEntry, scoped: PriceEntry, region: str, config: str) -> str:
    """Keep the override for the global host; add a regional copy at OpenAI's multiplier."""
    times = format(scoped.price_multiplier, "f")
    return (
        f"{plain.price_id} from a catalog.paths file has no regions, so a deployment in region "
        f"{region} takes {scoped.price_id_in(region)} instead: an entry that lists its region "
        "always wins. Keep the override for the global host and add a copy for that region at "
        f"OpenAI's multiplier for this model there (x{times}): "
        f"{_command(config, plain, region, times)} (ADR-0051)"
    )


def _stale(plain: PriceEntry, scoped: PriceEntry, region: str, command: str) -> str:
    return (
        f"your region-less {plain.price_id} is newer than your {scoped.price_id_in(region)}, "
        f"which region {region} still takes (an entry that lists its region always wins). If that "
        f"region should follow the new price, add a copy at OpenAI's multiplier there: {command} "
        "(ADR-0051)"
    )


def _at(
    catalog: Catalog, provider: str, model: str, day: date, region: str | None
) -> PriceEntry | None:
    """The entry in force on `day`: region-less for None, else one that lists `region`."""
    ms = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) * 1000
    try:
        return catalog.lookup(provider, model, ms, region, listed_only=region is not None)
    except ModelNotPriced:
        return None


def image_default_issues(
    routes: Mapping[str, Route], catalog: Catalog, now_ms: int | None
) -> list[tuple[str, str]]:
    """Each `image_defaults` value the route's entry would not hold (ADR-0065). Without a clock,
    every entry of the id must accept it: any of them may be the one in force."""
    issues = []
    for alias, route in routes.items():
        if not route.image_defaults:
            continue
        try:
            entries = (
                [route.price(catalog, now_ms)]
                if now_ms is not None
                else [e for e in catalog.entries() if e.id == route.catalog_id]
            )
        except ModelNotPriced:
            continue  # already refused on its catalog_id
        for field, value in route.image_defaults:
            for entry in entries:
                spec = entry.limits.image_output if entry.limits is not None else None
                if (why := default_problem(spec, field, value)) is not None:
                    issues.append((f"models.{alias}.image_defaults.{field}", why))
                    break
    return issues


def shadowing_issues(cfg: Config) -> list[tuple[str, str]]:
    """A route key that is another route's catalog id would take that id's callers (ADR-0057).

    A name is looked up as a route key before it is looked up as a catalog id, so such a key
    would send the callers of the other route's id to a route with another catalog id and price.
    A key equal to its own route's catalog id names the same price and is allowed.
    """
    owners: dict[str, list[str]] = {}
    for alias, route in cfg.models.items():
        owners.setdefault(route.catalog_id, []).append(alias)
    return [
        (f"models.{alias}", f"is the catalog id of models.{owners[alias][0]}; rename the route")
        for alias, route in cfg.models.items()
        if alias in owners and route.catalog_id != alias
    ]
