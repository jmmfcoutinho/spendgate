"""The scalar field types of the price catalog and its strict base model. Pure: no I/O.

Moved out of `core.catalog` so that the image output rule (`core.image_output`) can use them without
importing the catalog that uses it.
"""

import re
from datetime import date
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from spendgate.core.money import INT64_MAX

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# Same patterns as schema.json, so both validators accept exactly the same strings. Pydantic's
# `pattern` is unanchored, hence the explicit ^...$ where one is used as a field pattern.
_DECIMAL = re.compile(r"(0|[1-9][0-9]*)(\.[0-9]+)?")
_MULTIPLIER = re.compile(r"(0\.[0-9]*[1-9][0-9]*|[1-9][0-9]*(\.[0-9]+)?)")
REGION = re.compile(r"[a-z0-9-]+")


def _decimal_string(pattern: re.Pattern[str]) -> BeforeValidator:
    def check(value: object) -> Decimal:
        # YAML floats are rejected on purpose: 0.1 as a float is not 0.1.
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise ValueError("must be a quoted decimal string such as '0.012'")
        return Decimal(value)

    return BeforeValidator(check)


def _iso_date(value: object) -> date:
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise ValueError("must be a quoted YYYY-MM-DD date")
    return date.fromisoformat(value)


Price = Annotated[Decimal, _decimal_string(_DECIMAL)]
Multiplier = Annotated[Decimal, _decimal_string(_MULTIPLIER)]
IsoDate = Annotated[date, BeforeValidator(_iso_date)]
PosInt = Annotated[int, Field(strict=True, ge=1, le=INT64_MAX)]
Text = Annotated[str, Field(strict=True)]
RegionSlug = Annotated[str, Field(strict=True, pattern=f"^{REGION.pattern}$")]


class Strict(BaseModel):
    """Frozen, and any key it does not name is a load error."""

    model_config = ConfigDict(frozen=True, extra="forbid")
