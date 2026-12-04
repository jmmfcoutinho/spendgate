"""Which price entry a deployment's Region resolves to (ADR-0028), on already-validated entries.

Region-scoped entries (`regions: [...]`) price only the Regions they list; region-less entries
price every other deployment, including one without a `region`. The tier is chosen first and the
date second, so a newer region-less entry never displaces an older Region-scoped one: a scoped
price is never used for a Region it does not list, and a listed Region never falls back while a
scoped entry for it is in force.

`listed_only` drops the region-less tier: a deployment that must never take it (a Vertex AI one,
whose region-less entries are the Gemini API's prices, ADR-0034) is priced by a Region-scoped
entry that lists its Region or by nothing.
"""

from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Protocol

type Region = str | None  # a deployment's `region`; None when it has none


class Scoped(Protocol):
    """What resolution reads from a price entry."""

    @property
    def id(self) -> str: ...
    @property
    def effective_from(self) -> date: ...
    @property
    def regions(self) -> tuple[str, ...] | None: ...


def pick[E: Scoped](
    entries: Sequence[E], region: Region, today: date, *, listed_only: bool = False
) -> E | None:
    """The entry that prices `region` on `today`, or None. `entries`: one id, newest first."""
    in_force = [e for e in entries if e.effective_from <= today]
    scoped = [e for e in in_force if e.regions is not None and region in e.regions]
    if listed_only:
        return scoped[0] if scoped else None
    tier = scoped or [e for e in in_force if e.regions is None]
    return tier[0] if tier else None


def can_price(entries: Iterable[Scoped], region: Region, *, listed_only: bool = False) -> bool:
    """Whether any entry of the id could ever price `region` (date-independent)."""
    if listed_only:
        return any(e.regions is not None and region in e.regions for e in entries)
    return any(e.regions is None or region in e.regions for e in entries)


def overlap(entries: Iterable[Scoped]) -> str | None:
    """Why entries sharing an id and `effective_from` are ambiguous for some Region, or None.

    Lookup must always find at most one entry per (id, date, Region): Region sets on one date are
    disjoint and at most one entry of that date omits `regions`.
    """
    seen: dict[tuple[str, date], set[str]] = {}
    plain: set[tuple[str, date]] = set()
    for e in entries:
        key = (e.id, e.effective_from)
        where = f"{e.id}@{e.effective_from.isoformat()}"
        if e.regions is None:
            if key in plain:
                return f"{where} has two entries without regions"
            plain.add(key)
            continue
        taken = seen.setdefault(key, set())
        if shared := taken.intersection(e.regions):
            return f"{where} lists region {sorted(shared)[0]} in two entries"
        taken.update(e.regions)
    return None


def split[E: Scoped](
    entries: Sequence[E],
    regions: Iterable[Region],
    today: date | None,
    *,
    listed_only: bool = False,
) -> Mapping[Region, E] | None:
    """The first date on which `regions` resolve to different entries, as Region -> entry.

    Checked on `today` and on every later `effective_from` (when a new entry comes into force),
    or on every `effective_from` when `today` is None. A Region that resolves to nothing is left
    out here: the unpriced check reports it. None means one price for all, on every such date.
    """
    wanted = tuple(dict.fromkeys(regions))
    dates = {e.effective_from for e in entries if today is None or e.effective_from > today}
    if today is not None:
        dates.add(today)
    for day in sorted(dates):
        found = {
            r: e
            for r in wanted
            if (e := pick(entries, r, day, listed_only=listed_only)) is not None
        }
        if len({id(e) for e in found.values()}) > 1:
            return found
    return None


def outdated[E: Scoped](
    ours: Iterable[E], theirs: Iterable[E], today: date | None
) -> set[tuple[E, E]]:
    """(our entry, their entry) where theirs replaces ours in lookup on `today` or later.

    Per Region as lookup counts candidates: for each Region an entry of theirs prices (none, for a
    region-less one), the entry of ours it displaces is our newest one dated before it, and it
    prices until the next entry of the tier, ours or theirs. A window ended by `today` is left out;
    with `today` None, every window counts.
    """
    mine: dict[str, list[E]] = {}
    for e in ours:
        mine.setdefault(e.id, []).append(e)
    rivals: dict[str, list[E]] = {}
    for e in theirs:
        if e.id in mine:
            rivals.setdefault(e.id, []).append(e)
    found: set[tuple[E, E]] = set()
    for id_, group in rivals.items():
        for later in group:
            for region in later.regions or (None,):
                shown = _displaced(mine[id_], group, later, region, today)
                if shown is not None:
                    found.add((shown, later))
    return found


def shadowing[E: Scoped](
    ours: Iterable[E], theirs: Iterable[E], today: date | None
) -> set[tuple[E, E, str]]:
    """(our region-less entry, their Region-scoped entry, Region) where theirs prices the Region.

    A listed Region takes its Region tier whatever the dates, so our region-less entry never
    prices it while their entry's window there meets ours (each from its date to the next entry
    of its tier) on `today` or later; with `today` None, every window counts. A Region an entry
    of ours lists is left out: `outdated` compares our entries of that tier.
    """
    mine: dict[str, list[E]] = {}
    for e in ours:
        mine.setdefault(e.id, []).append(e)
    rivals: dict[str, list[E]] = {}
    for e in theirs:
        if e.id in mine:
            rivals.setdefault(e.id, []).append(e)
    found: set[tuple[E, E, str]] = set()
    for id_, group in rivals.items():
        listed = {r for e in mine[id_] for r in e.regions or ()}
        everyone = (*mine[id_], *group)
        plain = [(e, _window(everyone, e, None)) for e in mine[id_] if e.regions is None]
        for scoped in group:
            for region in (r for r in scoped.regions or () if r not in listed):
                start, ends = _window(everyone, scoped, region)
                for entry, (since, until) in plain:
                    first = max(start, since, today or start)
                    last = min((d for d in (ends, until) if d is not None), default=None)
                    if last is None or first < last:
                        found.add((entry, scoped, region))
    return found


def _window(entries: Iterable[Scoped], entry: Scoped, region: Region) -> tuple[date, date | None]:
    """From `entry`'s date to the next entry of `region`'s tier (None: open-ended)."""
    start = entry.effective_from
    later = (e.effective_from for e in entries if _in_tier(e, region) and e.effective_from > start)
    return start, min(later, default=None)


def _displaced[E: Scoped](
    mine: Sequence[E], group: Sequence[E], later: E, region: Region, today: date | None
) -> E | None:
    """Our entry that `later` displaces in `region`'s tier, while its window is open."""
    start = later.effective_from
    tier = [e for e in (*mine, *group) if _in_tier(e, region)]
    ends = min((e.effective_from for e in tier if e.effective_from > start), default=None)
    if today is not None and ends is not None and ends <= today:
        return None
    before = [e for e in mine if _in_tier(e, region) and e.effective_from < start]
    return max(before, key=lambda e: e.effective_from, default=None)


def _in_tier(entry: Scoped, region: Region) -> bool:
    if region is None:
        return entry.regions is None
    return entry.regions is not None and region in entry.regions
