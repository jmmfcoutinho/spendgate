"""Date a regenerated block's entries and keep the prices it replaces (maintainer scripts).

The providers re-date meters without changing their price: on 2026-12-01 Azure and AWS moved
hundreds of meters to that day. An importer that copied the new date moved the bundled entries
with it, so the catalog had no price for those ids before that day, and the daily price watch
proposed a change for every one of them. And a price list only has today's prices, so an importer
that wrote its block from it alone dropped the entry of every price that changed: the `price_id`
of past calls named an entry the catalog no longer had, and a lookup before the new date found no
price at all (#172).

`keep_unchanged_dates` merges a freshly rendered block with the bundled block it replaces:

1. Unchanged price, bundled date. An entry keeps the bundled `effective_from` when every bundled
   entry of the same id that is current in one of its Regions (a Region-less entry prices them
   all) has the same price, and at least one does. Everything an entry holds counts as its price
   except the dates, the `note` (it counts Regions, which change without the price) and
   `regions`: a changed meter, currency, mode, limit, retirement date or any field added later
   takes the provider's date, as does a new id or a Region a bundled entry of the id priced
   differently. A Region no bundled entry of the id priced joins the entry with its date. A
   bundled entry is history, not current, in a Region a later bundled entry of its id prices in
   the same tier (a Region-less entry: once a later Region-less entry exists).
2. A new price never rewrites one already bundled. Any other entry is dated the later of the
   provider's date and the day after the latest bundled entry of its id in the same tier that
   prices one of its Regions (Region-less: the latest Region-less one). A provider that back-dates
   a price to before the bundled one therefore gets it in force from the next day: the bundled
   price stays what calls up to then were charged, and two entries of one id and date never share
   a Region, which the catalog refuses.
3. The bundled entry stays. A readable bundled entry is carried into the block unchanged (its
   `checked_on` and `note` too), just before the first entry of its id, when it is still needed
   for its dates and keeping it changes no current price: Region-scoped, every Region it lists is
   listed by a new entry dated after it, or by one of its own date at its own price (that Region
   is then taken out of the new entry, which is left out if no Region remains), and at least one
   by a later entry; Region-less, the id has a Region-less new entry and every one is dated after
   it. So a lookup before the new date still finds the old price, and the `price_id` of past calls
   still names an entry. A bundled entry is dropped, as before, when one of its Regions is no
   longer priced, or is now priced by a Region-less entry, or when its id is gone: keeping it would
   price those calls at the old price forever (Region-scoped entries win over Region-less ones
   whatever their dates; ADR-0028). Its history goes with it.

Running it again on the same data changes nothing. `checked_on` is not decided here.

Standard library only, so the Azure importer stays free of dependencies. It reads the block as the
importers render it: `  - id: ` opens an entry, a field is one line indented four spaces, and a
line indented deeper continues the field above it (a long `regions` list). Comment lines may
follow an entry's last field (the block's end marker does). Any other line, a comment inside an
entry or a Region that is not a plain name makes the entry unreadable, and an unreadable entry
never keeps, gives or moves a date and is never kept: the provider's date stands, and an id with
an unreadable new entry keeps no bundled entry.
"""

import re
from collections.abc import Sequence
from datetime import date, timedelta
from typing import NamedTuple

NOT_PRICE = frozenset({"effective_from", "checked_on", "note", "regions"})
_ID = "  - id: "
_FIELD = re.compile(r"^    ([a-z_]+):(.*)$")
_CONTINUED = re.compile(r"^     +[^\s#]")
_REGION = re.compile(r"^[a-z0-9-]+$")
_DAY = re.compile(r'^"(\d{4}-\d{2}-\d{2})"$')
_DATE = re.compile(r'^    effective_from: "\d{4}-\d{2}-\d{2}"$')
_REGIONS = "    regions: ["
_WIDTH = 118


class Entry(NamedTuple):
    id: str
    regions: frozenset[str] | None  # None: no `regions`, so every Region
    price: tuple[tuple[str, str], ...] | None  # the fields not in NOT_PRICE; None: unreadable
    effective_from: str


class _Lines(NamedTuple):
    entry: Entry
    lines: list[str]


def keep_unchanged_dates(block: str, previous: str | None) -> str:
    """`block` dated against `previous`, with the entries of `previous` still needed (see above)."""
    if not previous:
        return block
    bundled = [_Lines(_entry(ls), _own(ls)) for ls in _entries(previous.splitlines(True))[1:]]
    old = [b.entry for b in bundled]
    head, *rendered = _entries(block.splitlines(keepends=True))
    fresh = [_dated(_Lines(_entry(lines), lines), old) for lines in rendered]
    kept = [b for b in bundled if _still_needed(b.entry, [f.entry for f in fresh])]
    taken: dict[tuple[str, str], frozenset[str]] = {}
    for k in kept:
        key = (k.entry.id, k.entry.effective_from)
        taken[key] = taken.get(key, frozenset()) | (k.entry.regions or frozenset())
    out, placed = list(head), set()
    for f in fresh:
        if f.entry.id not in placed:
            placed.add(f.entry.id)
            out += [line for k in kept if k.entry.id == f.entry.id for line in k.lines]
        gone = taken.get((f.entry.id, f.entry.effective_from), frozenset())
        out += _without(f, gone)
    _check_no_overlap(out)
    return "".join(out)


def history_keys(previous: str | None) -> set[tuple[str, str, frozenset[str] | None]]:
    """(id, effective_from, regions) of the entries of `previous` that are history, not current."""
    if not previous:
        return set()
    old = [_entry(lines) for lines in _entries(previous.splitlines())[1:]]
    return {(e.id, e.effective_from, e.regions) for e in old if _superseded(e, old)}


def kept_date(entry: Entry, bundled: Sequence[Entry]) -> str | None:
    """The bundled date `entry` keeps, or None when it takes the provider's.

    Only the bundled entries current in a Region `entry` prices count: one that later bundled
    entries replaced there is history, whatever its price.
    """
    if entry.price is None:
        return None
    same = [
        b
        for b in bundled
        if b.id == entry.id
        and _overlap(b.regions, entry.regions)
        and not _superseded(b, bundled, entry.regions)
    ]
    if not same or any(b.price != entry.price or not b.effective_from for b in same):
        return None
    return max(b.effective_from for b in same)


def after_bundled(entry: Entry, bundled: Sequence[Entry]) -> str | None:
    """The provider's date, or the day after the latest bundled entry it would supersede."""
    if entry.price is None or not entry.effective_from:
        return None
    before = [
        b.effective_from
        for b in bundled
        if b.id == entry.id and b.price is not None and b.effective_from and _same_tier(b, entry)
    ]
    if not before:
        return None
    floor = (date.fromisoformat(max(before)) + timedelta(days=1)).isoformat()
    return max(entry.effective_from, floor)


def _dated(fresh: _Lines, old: Sequence[Entry]) -> _Lines:
    day = kept_date(fresh.entry, old) or after_bundled(fresh.entry, old)
    if day is None or day == fresh.entry.effective_from:
        return fresh
    return _Lines(
        fresh.entry._replace(effective_from=day), [_redated(line, day) for line in fresh.lines]
    )


def _superseded(
    entry: Entry, bundled: Sequence[Entry], within: frozenset[str] | None = None
) -> bool:
    """Whether later entries of `bundled` price every Region `entry` prices, in its tier.

    With `within`, only the Regions `entry` prices among those (None: every Region).
    """
    if entry.price is None or not entry.effective_from:
        return False
    later = [
        b
        for b in bundled
        if b.id == entry.id and b.price is not None and b.effective_from > entry.effective_from
    ]
    if entry.regions is None:
        return any(b.regions is None for b in later)
    shared = entry.regions if within is None else entry.regions & within
    return all(any(b.regions is not None and r in b.regions for b in later) for r in shared)


def _still_needed(entry: Entry, fresh: Sequence[Entry]) -> bool:
    """Whether the bundled `entry` stays: needed for its dates, and changing no current price."""
    mine = [f for f in fresh if f.id == entry.id]
    if entry.price is None or not entry.effective_from or not mine:
        return False
    if any(f.price is None or not f.effective_from for f in mine):
        return False
    if entry.regions is None:
        plain = [f for f in mine if f.regions is None]
        return bool(plain) and all(f.effective_from > entry.effective_from for f in plain)
    later = False
    for region in entry.regions:
        listing = [f for f in mine if f.regions is not None and region in f.regions]
        if not listing:
            return False  # no longer priced, or priced by a Region-less entry
        for f in listing:
            if f.effective_from > entry.effective_from:
                later = True
            elif f.effective_from < entry.effective_from or f.price != entry.price:
                return False
    return later


def _without(fresh: _Lines, gone: frozenset[str]) -> list[str]:
    """`fresh`'s lines without the Regions a kept bundled entry of its id and date prices."""
    if fresh.entry.regions is None or not gone & fresh.entry.regions:
        return fresh.lines
    names = _region_names(fresh.lines)
    left = [r for r in names if r not in gone]
    if not left:
        return fresh.lines[len(_own(fresh.lines)) :]  # the comments after it (the end marker)
    out: list[str] = []
    skipping = False
    for line in fresh.lines:
        if line.startswith(_REGIONS):
            out += [f"{text}\n" for text in _region_lines(left)]
            skipping = True
        elif skipping and _CONTINUED.match(line.rstrip("\n")):
            continue
        else:
            skipping = False
            out.append(line)
    return out


def _region_names(lines: Sequence[str]) -> list[str]:
    fields = _fields(lines[1:]) or {}
    text = fields.get("regions", "")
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


def _overlap(a: frozenset[str] | None, b: frozenset[str] | None) -> bool:
    return a is None or b is None or bool(a & b)


def _same_tier(a: Entry, b: Entry) -> bool:
    if a.regions is None or b.regions is None:
        return a.regions is None and b.regions is None
    return bool(a.regions & b.regions)


def _entries(lines: Sequence[str]) -> list[list[str]]:
    """The lines before the first entry, then each entry's lines."""
    out: list[list[str]] = [[]]
    for line in lines:
        if line.startswith(_ID):
            out.append([])
        out[-1].append(line)
    return out


def _own(lines: Sequence[str]) -> list[str]:
    """An entry's lines without the comments after its last field (the block's end marker)."""
    body = list(lines)
    while body and body[-1].startswith("  #"):
        body.pop()
    return [line if line.endswith("\n") else line + "\n" for line in body]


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
