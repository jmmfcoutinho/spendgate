"""Whether merged catalog entries can be loaded at all: one per key, FX for every currency, and
every price storable in the ledger (M-21). Moved out of `core.catalog` as it was."""

from collections.abc import Sequence
from decimal import Decimal
from typing import TYPE_CHECKING

from spendgate.core.money import INT64_MAX, FxSnapshot, Money, convert_to
from spendgate.core.price_regions import overlap

if TYPE_CHECKING:
    from spendgate.core.catalog import PriceEntry


def merged_problem(
    entries: Sequence["PriceEntry"], ledger_currency: str, fx: Sequence[FxSnapshot]
) -> str | None:
    """Why the merged entries cannot be loaded, if they cannot. Raises `MissingFxRate` when a
    currency cannot reach the ledger currency."""
    if not entries:
        return "no catalog documents given"
    if (problem := overlap(entries)) is not None:
        return (
            f"catalog documents overlap: {problem}; an override replaces a bundled entry only "
            "with the same `regions`: list the bundled entry's `regions` or give it its own "
            "`effective_from`"
        )
    for currency in sorted({e.currency for e in entries}):
        convert_to(Money.zero(currency), ledger_currency, fx)  # raises MissingFxRate
    for e in entries:
        if not _price_fits(e, ledger_currency, fx):
            return f"{e.described()}: a price is too large for the ledger to store"
    return None


def _price_fits(entry: "PriceEntry", currency: str, fx: Sequence[FxSnapshot]) -> bool:
    """Whether the dearest price, its multipliers (service tier included) applied, fits the
    ledger in the entry's currency and in the ledger's. A dearer one could not book a single priced
    unit (M-21)."""
    prices = [p for p in dict(entry.meters).values() if isinstance(p, Decimal)]
    lc = entry.long_context
    factor = max(Decimal(1), lc.input_multiplier, lc.output_multiplier) if lc else Decimal(1)
    tiers = entry.service_tiers or {}
    try:
        dearest = max(prices, default=Decimal(0)) * factor * max(Decimal(1), entry.price_multiplier)
        dearest *= max((Decimal(1), *tiers.values()))  # the dearest service tier (M-46)
        native = Money.from_amount(dearest, entry.currency)
        booked = convert_to(native, currency, fx)
    except ArithmeticError:  # beyond what decimal maths holds
        return False
    return max(native.nano, booked.nano) <= INT64_MAX
