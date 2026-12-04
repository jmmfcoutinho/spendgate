"""Date a regenerated block's entries and keep the prices it replaces (maintainer scripts).

The providers re-date meters without changing their price: on 2026-12-01 Azure and AWS moved
hundreds of meters to that day. An importer that copied the new date moved the bundled entries
with it, so the catalog had no price for those ids before that day, and the daily price watch
proposed a change for every one of them. And a price list only has today's prices, so an importer
that wrote its block from it alone dropped the entry of every price that changed: the `price_id`
of past calls named an entry the catalog no longer had, and a lookup before the new date found no
price at all (#172).

`keep_unchanged_dates` merges a freshly rendered block with the bundled block it replaces, one id
at a time. It reads Regions as lookup does (`core/price_regions.py`, ADR-0028): a Region-scoped
entry prices the Regions it lists and wins over every entry without `regions` whatever their
dates; an entry without `regions` prices every other Region and a deployment without one ("any
other Region" below). The Regions of an id are those any of its entries lists, old or new.

1. Unchanged price, bundled date. A new entry keeps the bundled `effective_from` when, for every
   Region it prices (an entry without `regions`: any other Region and each Region only bundled
   entries list), the bundled entry lookup picks today has its price, and there is at least one.
   It takes the latest of their dates. Everything an entry holds counts as its price except the
   dates, the `note` (it counts Regions, which change without the price) and `regions`: a changed
   meter, currency, mode, limit, retirement date or any field added later takes the provider's
   date, as does a new id. A Region no bundled entry priced joins the entry with its date.
2. A new price never rewrites one already bundled. Any other new entry is dated the later of the
   provider's date and the day after the latest bundled entry lookup picks today for one of its
   Regions. A provider that back-dates a price to on or before the bundled one therefore gets it
   in force from the next day: the bundled price stays what calls up to then were charged.
3. The bundled prices stay. For each Region (and any other Region) a new entry prices from date
   D, every bundled entry lookup picked for it on a day before D is kept, so a lookup before D
   finds the old price and from D the new one. A kept Region-scoped entry lists only the Regions
   it is kept for (its other lines unchanged, so `<id>@<date>~<region>` still names it); a kept
   entry without `regions` stays as it was when any other Region needs it, and gets a
   Region-scoped copy (the same `<id>@<date>`) for each Region it priced before D that a
   Region-scoped entry now prices, since an entry without `regions` cannot stop at D for one
   Region. When a Region kept Region-scoped history but only the new entry without `regions`
   prices it now, that entry also gets a Region-scoped copy at D for it, or the kept entry would
   win over it for ever. Kept entries keep their `checked_on` and `note` and come just before the
   first new entry of their id.
4. What cannot be kept. A Region no new entry prices (no longer sold, or any other Region once
   the id has no entry without `regions`), and an id that is gone, lose their bundled entries:
   kept, they would go on charging the old price there, since an entry has no end date. The price
   watch lists them (`scripts/price_watch.py`).

Running it again on the same data changes nothing. `checked_on` is not decided here.

Standard library only, so the Azure importer stays free of dependencies. It reads the block as the
importers render it: `  - id: ` opens an entry, a field is one line indented four spaces, and a
line indented deeper continues the field above it (a long `regions` list). Comment lines may
follow an entry's last field (the block's end marker does). Any other line, a comment inside an
entry, a Region that is not a plain name or a missing date makes the entry unreadable. An id with
an unreadable entry, old or new, or with two new entries without `regions`, is left as rendered:
the provider's dates stand and no bundled entry of it is kept.
"""

import re
from collections.abc import Iterable, Sequence
from datetime import date, timedelta
from typing import NamedTuple

NOT_PRICE = frozenset({"effective_from", "checked_on", "note", "regions"})
_ID = "  - id: "
_FIELD = re.compile(r"^    ([a-z_]+):(.*)$")
_CONTINUED = re.compile(r"^     +[^\s#]")
_REGION = re.compile(r"^[a-z0-9-]+$")
_DAY = re.compile(r'^"(\d{4}-\d{2}-\d{2})"$')
_DATE = re.compile(r'^    effective_from: "\d{4}-\d{2}-\d{2}"$')
_CHECKED = re.compile(r'^    checked_on: "[0-9-]*"$', re.MULTILINE)
_REGIONS = "    regions: ["
_WIDTH = 118
_TODAY_ON = "9999-12-31"  # a day after every date: what lookup picks from now on

type Where = str | None  # a Region, or None: any other Region (the tier without `regions`)


class Entry(NamedTuple):
    id: str
    regions: frozenset[str] | None  # None: no `regions`, so every Region
    price: tuple[tuple[str, str], ...] | None  # the fields not in NOT_PRICE; None: unreadable
    effective_from: str


class _Lines(NamedTuple):
    entry: Entry
    lines: list[str]  # its own lines, without the comments after it
    tail: list[str]  # the comments after it (the block's end marker)


def keep_unchanged_dates(block: str, previous: str | None) -> str:
    """`block` dated against `previous`, with the bundled prices it replaces (see above)."""
    if not previous:
        return block
    old = [_split(ls) for ls in _entries(previous.splitlines(keepends=True))[1:]]
    head, *rendered = _entries(block.splitlines(keepends=True))
    fresh = [_split(ls) for ls in rendered]
    plans = {
        i: _plan([o for o in old if o.entry.id == i], [f for f in fresh if f.entry.id == i])
        for i in dict.fromkeys(f.entry.id for f in fresh)
    }
    out, next_of = list(head), dict.fromkeys(plans, 0)
    for f in fresh:
        history, outputs = plans[f.entry.id]
        if next_of[f.entry.id] == 0:
            out += history
        out += outputs[next_of[f.entry.id]]
        next_of[f.entry.id] += 1
    _check_no_overlap(out)
    return "".join(out)


def history_keys(previous: str | None) -> set[tuple[str, str, frozenset[str] | None]]:
    """(id, effective_from, regions) of the readable entries of `previous` lookup picks no more."""
    if not previous:
        return set()
    old = [_entry(lines) for lines in _entries(previous.splitlines())[1:]]
    found = set()
    for id_ in dict.fromkeys(e.id for e in old):
        mine = [e for e in old if e.id == id_ and _usable(e)]
        now = {_pick(mine, r, _TODAY_ON) for r in [None, *_listed(mine)]}
        found |= {(e.id, e.effective_from, e.regions) for e in mine if e not in now}
    return found


def without_checked_on(block: str) -> str:
    """`block` with every `checked_on` blanked, so `--check` ignores the day of each check."""
    return _CHECKED.sub('    checked_on: ""', block)


def _plan(old: Sequence[_Lines], fresh: Sequence[_Lines]) -> tuple[list[str], list[list[str]]]:
    """One id: the bundled lines to keep, then each new entry's lines (dated, with copies)."""
    as_rendered = [f.lines + f.tail for f in fresh]
    plain = [f for f in fresh if f.entry.regions is None]
    if len(plain) > 1 or not all(_usable(x.entry) for x in (*old, *fresh)):
        return [], as_rendered
    bundled = [o.entry for o in old]
    listed_new = _listed(f.entry for f in fresh)
    others = sorted(_listed(bundled) - listed_new)  # priced now, if at all, without `regions`

    def prices(entry: Entry) -> list[Where]:
        if entry.regions is None:
            return [None, *others]
        listed: list[Where] = [r for r in sorted(entry.regions)]
        return listed

    dated = [_dated(f, [_pick(bundled, r, _TODAY_ON) for r in prices(f.entry)]) for f in fresh]
    owner: dict[Where, _Lines] = {r: f for f in dated for r in prices(f.entry)}
    keep: dict[int, set[str]] = {}  # bundled entry -> the Regions it is kept for
    plain_kept: set[int] = set()  # bundled entries without `regions` kept as they are
    copies: set[str] = set()  # Regions the new entry without `regions` gets a copy for
    days = sorted({e.effective_from for e in bundled})
    for region in [None, *sorted(_listed(bundled) | listed_new)]:
        if (now := owner.get(region)) is None:
            continue  # no longer priced: its history cannot be kept (point 4)
        before = {_pick(bundled, region, t) for t in days if t < now.entry.effective_from} - {None}
        indexes = {bundled.index(e) for e in before if e is not None}
        if region is None:
            plain_kept |= indexes
        elif now.entry.regions is not None or any(bundled[i].regions for i in indexes):
            for i in indexes:
                keep.setdefault(i, set()).add(region)
            if now.entry.regions is None:
                copies.add(region)
    history: list[str] = []
    for i, o in enumerate(old):
        if i in plain_kept:
            history += o.lines
        if i in keep:
            history += _with_regions(o.lines, keep[i])
    outputs = [
        f.lines + (_with_regions(f.lines, copies) if copies and f.entry.regions is None else [])
        for f in dated
    ]
    return history, [lines + f.tail for lines, f in zip(outputs, dated, strict=True)]


def _dated(fresh: _Lines, now: Sequence[Entry | None]) -> _Lines:
    """`fresh` with the bundled date it keeps (point 1) or a date after the bundled ones (2)."""
    picked = [e for e in now if e is not None]
    if not picked:
        return fresh
    latest = max(e.effective_from for e in picked)
    if all(e.price == fresh.entry.price for e in picked):
        day = latest
    else:
        after = (date.fromisoformat(latest) + timedelta(days=1)).isoformat()
        day = max(fresh.entry.effective_from, after)
    if day == fresh.entry.effective_from:
        return fresh
    lines = [_redated(line, day) for line in fresh.lines]
    return _Lines(fresh.entry._replace(effective_from=day), lines, fresh.tail)


def _pick(entries: Sequence[Entry], region: Where, day: str) -> Entry | None:
    """The entry lookup takes for `region` on `day` (`core/price_regions.pick`)."""
    live = [e for e in entries if e.effective_from <= day]
    if region is not None:
        scoped = [e for e in live if e.regions is not None and region in e.regions]
        if scoped:
            return max(scoped, key=lambda e: e.effective_from)
    plain = [e for e in live if e.regions is None]
    return max(plain, key=lambda e: e.effective_from) if plain else None


def _listed(entries: Iterable[Entry]) -> set[str]:
    return {r for e in entries for r in e.regions or ()}


def _usable(entry: Entry) -> bool:
    return entry.price is not None and bool(entry.effective_from)


def _with_regions(lines: Sequence[str], regions: set[str]) -> list[str]:
    """`lines` listing only `regions`: the entry's own order kept, or added after the date."""
    names = _region_names(lines)
    if names is not None and set(names) == regions:
        return list(lines)
    wanted = [r for r in names if r in regions] if names is not None else sorted(regions)
    out: list[str] = []
    skipping = False
    for line in lines:
        if line.startswith(_REGIONS):
            out += [f"{text}\n" for text in _region_lines(wanted)]
            skipping = True
            continue
        if skipping and _CONTINUED.match(line.rstrip("\n")):
            continue
        skipping = False
        out.append(line)
        if names is None and _DATE.match(line.rstrip("\n")):
            out += [f"{text}\n" for text in _region_lines(wanted)]
    return out


def _region_names(lines: Sequence[str]) -> list[str] | None:
    text = (_fields(lines[1:]) or {}).get("regions")
    if text is None:
        return None
    return [r.strip() for r in text.removeprefix("[").removesuffix("]").split(",")]


def _region_lines(names: Sequence[str]) -> list[str]:
    """`regions: [...]`, wrapped as the Azure importer wraps it."""
    lines, line = [], _REGIONS
    for i, name in enumerate(names):
        piece = name + (", " if i < len(names) - 1 else "]")
        if len(line) + len(piece.rstrip()) > _WIDTH and line != _REGIONS:
            lines.append(line.rstrip())
            line = " " * len(_REGIONS)
        line += piece
    return [*lines, line]


def _check_no_overlap(lines: Sequence[str]) -> None:
    """Refuse a block the catalog would refuse: two entries of one id and date for one Region."""
    seen: dict[tuple[str, str], set[str]] = {}
    plain: set[tuple[str, str]] = set()
    for e in (_entry(ls) for ls in _entries(lines)[1:]):
        if e.price is None:
            continue
        key = (e.id, e.effective_from)
        if e.regions is None:
            if key in plain:
                raise ValueError(f"internal: {e.id}@{e.effective_from} twice without regions")
            plain.add(key)
        elif shared := seen.setdefault(key, set()) & e.regions:
            raise ValueError(f"internal: {e.id}@{e.effective_from} lists {min(shared)} twice")
        else:
            seen[key] |= e.regions


def _entries(lines: Sequence[str]) -> list[list[str]]:
    """The lines before the first entry, then each entry's lines."""
    out: list[list[str]] = [[]]
    for line in lines:
        if line.startswith(_ID):
            out.append([])
        out[-1].append(line)
    return out


def _split(lines: Sequence[str]) -> _Lines:
    """An entry, its own lines and the comments after its last field (the block's end marker)."""
    body = list(lines)
    tail: list[str] = []
    while body and body[-1].startswith("  #"):
        tail.insert(0, body.pop())
    own = [line if line.endswith("\n") else line + "\n" for line in body]
    return _Lines(_entry(own), own, tail)


def _entry(lines: Sequence[str]) -> Entry:
    entry_id = lines[0].rstrip("\n").removeprefix(_ID)
    fields = _fields(lines[1:])
    regions = _regions(fields["regions"]) if fields and "regions" in fields else None
    if fields is None or regions == frozenset():
        return Entry(entry_id, None, None, "")  # unreadable: every Region, no price, no date
    day = _DAY.match(fields.get("effective_from", ""))
    return Entry(
        id=entry_id,
        regions=regions,
        price=tuple(sorted((k, v) for k, v in fields.items() if k not in NOT_PRICE)),
        effective_from=day.group(1) if day else "",
    )


def _fields(lines: Sequence[str]) -> dict[str, str] | None:
    """Each field's text, continuation lines joined; None for a line this reader does not know."""
    body = [line.rstrip("\n") for line in lines]
    while body and body[-1].startswith("  #"):  # the end marker, or a comment after the entry
        body.pop()
    fields: dict[str, str] = {}
    name = ""
    for line in body:
        if match := _FIELD.match(line):
            name = match.group(1)
            fields[name] = match.group(2).strip()
        elif name and _CONTINUED.match(line):
            fields[name] += " " + line.strip()
        else:
            return None
    return fields


def _regions(text: str) -> frozenset[str]:
    """The Regions of a `[a, b]` list; empty when any of them is not a plain Region name."""
    names = [r.strip() for r in text.removeprefix("[").removesuffix("]").split(",")]
    ok = text.startswith("[") and text.endswith("]") and all(_REGION.match(r) for r in names)
    return frozenset(names) if ok else frozenset()


def _redated(line: str, day: str) -> str:
    if _DATE.match(line.rstrip("\n")):
        return f'    effective_from: "{day}"' + ("\n" if line.endswith("\n") else "")
    return line
