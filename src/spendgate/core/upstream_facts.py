"""What an upstream says about one answer in its headers, read without trusting it (ADR-0063).

A LiteLLM proxy (`upstream: litellm`) names the deployment that served a call
(`x-litellm-model-id`), states its own cost (`x-litellm-response-cost`) and, on a response-cache
hit, the cache key it answered from (`x-litellm-cache-key`). Its cache replays the first answer's
`usage`, so a hit priced from usage would be billed again for what the provider billed once.

A hit needs both signals: the cache key, and a stated cost of exactly zero. LiteLLM also states 0
for a model it has no price for, so a zero alone never makes a call free (M-52). Anything missing,
malformed or out of range is no hit, and the call is priced from its usage as before. The stated
cost is recorded beside spendgate's own price, never charged.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation, localcontext
from typing import Final

DIRECT: Final = "direct"
LITELLM: Final = "litellm"
UPSTREAMS: Final = (DIRECT, LITELLM)
# Only these adapters can sit behind a LiteLLM proxy's OpenAI or Anthropic routes.
LITELLM_PROVIDERS: Final = frozenset({"openai", "anthropic"})

CACHE_KEY: Final = "x-litellm-cache-key"
MODEL_ID: Final = "x-litellm-model-id"
RESPONSE_COST: Final = "x-litellm-response-cost"

MAX_HEADER_CHARS: Final = 200
MAX_RELAYED: Final = 16
_RELAY_NAME: Final = re.compile(r"x-[a-z0-9-]{1,60}")
# A relayed header must never carry a credential, a session or spendgate's own facts.
_FORBIDDEN_PARTS: Final = (
    "auth", "key", "token", "secret", "cookie", "session", "credential", "signature", "password",
)  # fmt: skip
# Plain decimal text as LiteLLM writes a float (`0.0`, `0.0096`, `1.5e-05`); no sign, NaN or inf.
_COST: Final = re.compile(r"[0-9]{1,30}(\.[0-9]{1,30})?([eE][-+]?[0-9]{1,3})?")
_NANO: Final = 9
_DIGITS: Final = 100
_INT64_MAX: Final = 2**63 - 1


@dataclass(frozen=True, slots=True)
class UpstreamFacts:
    """One answer's upstream facts: for the record, and `cache_hit` for M-52."""

    cache_hit: bool = False
    model_id: str | None = None
    cost_nano: int | None = None  # the upstream's stated cost in USD nano, rounded up


NO_FACTS: Final = UpstreamFacts()


def header(headers: Mapping[str, str], name: str) -> str | None:
    """The value of `name` (any case), or None."""
    return next((v for k, v in headers.items() if k.lower() == name), None)


def clean(value: str | None) -> str | None:
    """`value` when it is 1 to 200 printable ASCII characters, else None: never stored, logged or
    relayed otherwise."""
    if value is None or not 0 < len(value) <= MAX_HEADER_CHARS:
        return None
    return value if all(" " <= c <= "~" for c in value) else None


def stated_cost_nano(value: str | None) -> int | None:
    """A stated USD cost as integer nano, rounded up; None when it is not plain decimal text that
    fits int64. Read with `Decimal` from the text, never through a float."""
    text = clean(value)
    if text is None or _COST.fullmatch(text) is None:
        return None
    with localcontext() as exact:
        exact.prec = _DIGITS  # more than the pattern allows: nothing is rounded but the ceiling
        try:
            nano = Decimal(text).scaleb(_NANO).to_integral_value(rounding=ROUND_CEILING)
        except InvalidOperation:  # pragma: no cover - the pattern admits only finite decimals
            return None
    return int(nano) if nano <= _INT64_MAX else None


def litellm_facts(headers: Mapping[str, str], *, answered: bool) -> UpstreamFacts:
    """What a LiteLLM proxy's headers say. A cache hit (M-52) only on an `answered` (2xx) call
    with a cache key and a stated cost of exactly zero."""
    cost = stated_cost_nano(header(headers, RESPONSE_COST))
    keyed = clean(header(headers, CACHE_KEY)) is not None
    hit = answered and keyed and cost == 0
    return UpstreamFacts(hit, clean(header(headers, MODEL_ID)), cost)


def facts(upstream: str, headers: Mapping[str, str], *, answered: bool) -> UpstreamFacts:
    """Only an `upstream: litellm` deployment's headers are read; a direct one's are ignored."""
    return litellm_facts(headers, answered=answered) if upstream == LITELLM else NO_FACTS


def relay_name_issue(name: str) -> str | None:
    """Why `name` may not be relayed to clients, or None."""
    if _RELAY_NAME.fullmatch(name) is None:
        return "must be a lower-case x- header name (x-[a-z0-9-], at most 62 characters)"
    if name.startswith("x-spendgate-"):
        return "x-spendgate-* headers are spendgate's own"
    part = next((p for p in _FORBIDDEN_PARTS if p in name), None)
    return None if part is None else f"may carry a credential or a session (contains {part!r})"


def relay(headers: Mapping[str, str], names: Iterable[str]) -> dict[str, str]:
    """The configured headers the upstream sent with a clean value, by their configured name."""
    found = ((name, clean(header(headers, name))) for name in names)
    return {name: value for name, value in found if value is not None}
