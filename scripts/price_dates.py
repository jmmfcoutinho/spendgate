"""Keep a regenerated entry's `effective_from` when its price did not change (maintainer scripts).

The providers re-date meters without changing their price: on 2026-12-01 Azure and AWS moved
hundreds of meters to that day. An importer that copied the new date moved the bundled entries
with it, so the catalog had no price for those ids before that day, and the daily price watch
proposed a change for every one of them.

`keep_unchanged_dates` compares each entry of a freshly rendered block with the entries of the
block it replaces. An entry keeps the bundled `effective_from` when every bundled entry of the same
id that prices one of its Regions (a Region-less entry prices them all) has the same price, and at
least one does. Everything an entry holds counts as its price except the dates, the `note` (it
counts Regions, which change without the price) and `regions`: a changed meter, currency, mode,
limit, retirement date or any field added later takes the provider's date, as does a new id or a
Region a bundled entry of the id priced differently. A Region no bundled entry of the id priced
joins the entry with its date. `checked_on` is not decided here.

Standard library only, so the Azure importer stays free of dependencies. It reads the block as the
importers render it: `  - id: ` opens an entry, a field is one line indented four spaces, and a
line indented deeper continues the field above it (a long `regions` list). Comment lines may
follow an entry's last field (the block's end marker does). Any other line, a comment inside an
entry or a Region that is not a plain name makes the entry unreadable, and an unreadable entry
never keeps or gives a date: the provider's date stands.
"""

import re
from collections.abc import Sequence
from typing import NamedTuple

NOT_PRICE = frozenset({"effective_from", "checked_on", "note", "regions"})
_ID = "  - id: "
_FIELD = re.compile(r"^    ([a-z_]+):(.*)$")
_CONTINUED = re.compile(r"^     +[^\s#]")
_REGION = re.compile(r"^[a-z0-9-]+$")
_DAY = re.compile(r'^"(\d{4}-\d{2}-\d{2})"$')
_DATE = re.compile(r'^    effective_from: "\d{4}-\d{2}-\d{2}"$')


class Entry(NamedTuple):
    id: str
    regions: frozenset[str] | None  # None: no `regions`, so every Region
    price: tuple[tuple[str, str], ...] | None  # the fields not in NOT_PRICE; None: unreadable
    effective_from: str


def keep_unchanged_dates(block: str, previous: str | None) -> str:
    """`block` with the `effective_from` of `previous` on every entry whose price is unchanged."""
    if not previous:
        return block
    bundled = [_entry(lines) for lines in _entries(previous.splitlines())[1:]]
    head, *entries = _entries(block.splitlines(keepends=True))
    out = list(head)
    for lines in entries:
        kept = kept_date(_entry(lines), bundled)
        out += lines if kept is None else [_redated(line, kept) for line in lines]
    return "".join(out)


def kept_date(entry: Entry, bundled: Sequence[Entry]) -> str | None:
    """The bundled date `entry` keeps, or None when it takes the provider's."""
    if entry.price is None:
        return None
    same = [b for b in bundled if b.id == entry.id and _overlap(b.regions, entry.regions)]
    if not same or any(b.price != entry.price or not b.effective_from for b in same):
        return None
    return max(b.effective_from for b in same)


def _overlap(a: frozenset[str] | None, b: frozenset[str] | None) -> bool:
    return a is None or b is None or bool(a & b)


def _entries(lines: Sequence[str]) -> list[list[str]]:
    """The lines before the first entry, then each entry's lines."""
    out: list[list[str]] = [[]]
    for line in lines:
        if line.startswith(_ID):
            out.append([])
        out[-1].append(line)
    return out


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
