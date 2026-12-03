"""Service tiers: the processing tier an answer reports, as a catalog entry may price it (M-46).

OpenAI and Azure OpenAI bill one model at several tiers (standard, Fast or priority, Flex, ...),
chosen by the request or by a project or deployment default, and name the tier that served a call
in its answer. A catalog entry's meters are the standard price; `service_tiers` lists what each
other tier multiplies them by. Pure: no I/O.
"""

import re
from decimal import Decimal
from typing import Annotated, Final, NoReturn

from pydantic import AfterValidator, BeforeValidator

STANDARD: Final = "default"  # what OpenAI and Azure call the standard tier in an answer
UNNAMED: Final = ""  # the answer names no tier (`cost.unnamed_tier` decides what that costs)
UNKNOWN: Final = "?"  # it names one that cannot be read or trusted: never a listed tier
_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")


def _tier_name(value: object) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value) or value == STANDARD:
        raise ValueError(
            "a service tier is a lower-case name of up to 32 letters, digits or underscores, "
            f"and not {STANDARD!r} (the entry's own prices)"
        )
    return value


TierName = Annotated[str, BeforeValidator(_tier_name)]


class Tiers(dict[str, Decimal]):
    """An entry's `service_tiers`: read-only and hashable, as a frozen catalog entry must be."""

    def __hash__(self) -> int:  # type: ignore[override]
        return hash(tuple(sorted(self.items())))

    def _read_only(self, *_: object, **__: object) -> NoReturn:
        raise TypeError("an entry's service tiers are read-only")

    __setitem__ = __delitem__ = __ior__ = _read_only
    clear = pop = popitem = setdefault = update = _read_only


FROZEN: Final = AfterValidator(Tiers)  # a parsed `service_tiers` map becomes `Tiers`
