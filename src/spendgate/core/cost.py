"""Compute the cost of a call from usage and a price row.

One table (`_RULES`) maps every usage field to its price meter, its unit and its long-context side.
Actual cost and worst case both go through it, so a new meter is a new row, not new code.
Cost is exact in the entry's currency with a single ceiling to nano-units at the end.
"""

from dataclasses import dataclass, fields
from decimal import ROUND_CEILING, Context, Decimal, DivisionByZero, InvalidOperation, Overflow
from typing import Literal

from spendgate.core.catalog import PriceEntry
from spendgate.core.held_meters import (
    AUDIO_TOKEN_METERS,
    HOLD_OUTPUT_METERS,
    IMAGE_INPUT_METER,
    IMAGE_OUTPUT_METER,
    INPUT_METERS,
)
from spendgate.core.money import Money
from spendgate.core.service_tiers import STANDARD, UNKNOWN

type Side = Literal["in", "out"] | None

_MTOK = 1_000_000
_SECONDS_PER_MINUTE = 60
# Ceiling inside the context: an intermediate that runs out of digits can only round up.
_CTX = Context(prec=80, rounding=ROUND_CEILING, traps=[InvalidOperation, DivisionByZero, Overflow])
_ZERO = Decimal(0)
# The estimate is a count without the provider's tokenizer, so a real count can sit above it. A
# long-context tier bills the whole call at its multiplier once the real count crosses the
# threshold, so the worst case takes that tier as soon as the estimate is within this margin of it.
LONG_CONTEXT_MARGIN_PERCENT = 25


class UnpricedUsage(ValueError):
    """Usage on a meter the entry has no price for; the caller must charge the full hold."""


@dataclass(frozen=True, slots=True)
class Usage:
    """Provider-reported usage, normalised by the adapter.

    Text counters include their cached and cache-write subsets and `output_tokens` includes
    reasoning; the audio counters are separate from the text ones, so no token is billed twice.
    `service_tier` is the tier the answer says served it (M-46): None where answers name none,
    "" where one was due and none could be read. `cache_write_5m_tokens` and
    `cache_write_1h_tokens` are the writes the answer says were made for 5 minutes and for 1 hour,
    together at most `cache_write_tokens`; the rest of the writes is unsplit (M-54).
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    audio_input_tokens: int = 0
    cached_audio_input_tokens: int = 0
    audio_output_tokens: int = 0
    audio_seconds: Decimal = _ZERO
    characters: int = 0
    images: int = 0
    service_tier: str | None = None
    # Last, so that positional construction keeps its meaning.
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    # Image generation (M-55): reference images read and images made, apart from the text counters.
    image_input_tokens: int = 0
    image_output_tokens: int = 0

    def __post_init__(self) -> None:
        _require_counts(self)
        if self.service_tier is not None and not isinstance(self.service_tier, str):
            raise TypeError("service_tier must be a str or None")
        if self.cache_write_5m_tokens + self.cache_write_1h_tokens > self.cache_write_tokens:
            raise ValueError("the 5-minute and 1-hour writes must be part of cache_write_tokens")

    @property
    def unsplit_writes(self) -> int:
        """Cache writes whose lifetime the answer does not say: at `cache_write_per_mtok`."""
        return self.cache_write_tokens - self.cache_write_5m_tokens - self.cache_write_1h_tokens

    @property
    def tokens(self) -> int:
        """Every token, text and audio, each once (M-34). 0: billed by other units, not counted."""
        audio = self.audio_input_tokens + self.cached_audio_input_tokens + self.audio_output_tokens
        images = self.image_input_tokens + self.image_output_tokens
        return self.input_tokens + self.output_tokens + audio + images


@dataclass(frozen=True, slots=True)
class Estimate:
    """Upper bounds for one request: what it may consume before it is sent.

    `max_output_tokens` bounds `output_tokens + audio_output_tokens` of the reply.
    `input_tokens` is the estimate the hold is priced at. `input_tokens_bound` is the ceiling used
    only to choose a long-context tier: the UTF-8 bytes of the text (tool JSON and opaque inputs
    included), which no byte-level tokenizer exceeds, plus overheads, image tokens and the clip as
    tokens, which are assumptions (hidden prompts fit the documented overheads, an image the
    catalog's ceiling, audio the estimator's rate). `unsplit_audio_tokens` is the clip as text
    tokens, for an answer that reports one input count: it only prices the hold, it is no usage.
    """

    input_tokens: int = 0
    input_tokens_bound: int = 0
    max_output_tokens: int = 0
    audio_input_tokens: int = 0
    unsplit_audio_tokens: int = 0
    audio_seconds: Decimal = _ZERO
    characters: int = 0
    images: int = 0
    image_input_tokens: int = 0

    def __post_init__(self) -> None:
        _require_counts(self)

    @property
    def held_tokens(self) -> int:
        """The tokens a rate limit counts for the hold: billed input and the output ceiling."""
        text = self.input_tokens + self.max_output_tokens
        return text + self.audio_input_tokens + self.image_input_tokens


def counters(obj: Usage | Estimate) -> tuple[str, ...]:
    """The names of the counts (every field but the tier)."""
    return tuple(f.name for f in fields(obj) if f.name != "service_tier")


def _require_counts(obj: Usage | Estimate) -> None:
    for name in counters(obj):
        value = getattr(obj, name)
        want = Decimal if name == "audio_seconds" else int
        if isinstance(value, bool) or not isinstance(value, want):
            raise TypeError(f"{name} must be a {want.__name__}, not {type(value).__name__}")
        if value < 0:
            raise ValueError(f"{name} must not be negative")


@dataclass(frozen=True, slots=True)
class _Rule:
    field: str  # Usage attribute
    meter: str  # Meters attribute
    per: int  # units per price
    side: Side  # which long-context multiplier applies
    fallback: tuple[str, ...] = ()  # meters used in turn when `meter` is absent: never cheaper


_WRITE_FALLBACK = ("cache_write_per_mtok", "input_per_mtok")
_RULES = (
    _Rule("input_tokens", "input_per_mtok", _MTOK, "in"),
    _Rule("cached_input_tokens", "cached_input_per_mtok", _MTOK, "in", ("input_per_mtok",)),
    # Unsplit writes only (`_billable`); each lifetime falls back to the price of unsplit writes,
    # which the catalog keeps at least as dear as either (M-54).
    _Rule("cache_write_tokens", "cache_write_per_mtok", _MTOK, "in", ("input_per_mtok",)),
    _Rule("cache_write_5m_tokens", "cache_write_5m_per_mtok", _MTOK, "in", _WRITE_FALLBACK),
    _Rule("cache_write_1h_tokens", "cache_write_1h_per_mtok", _MTOK, "in", _WRITE_FALLBACK),
    _Rule("output_tokens", "output_per_mtok", _MTOK, "out"),
    _Rule("reasoning_tokens", "reasoning_per_mtok", _MTOK, "out", ("output_per_mtok",)),
    _Rule("audio_input_tokens", "audio_input_per_mtok", _MTOK, "in"),
    _Rule(
        "cached_audio_input_tokens",
        "cached_audio_input_per_mtok",
        _MTOK,
        "in",
        ("audio_input_per_mtok",),
    ),
    _Rule("audio_output_tokens", "audio_output_per_mtok", _MTOK, "out"),
    _Rule("audio_seconds", "audio_input_per_minute", _SECONDS_PER_MINUTE, None),
    _Rule("characters", "per_1k_characters", 1000, None),
    _Rule("images", "per_image", 1, None),
    _Rule("image_input_tokens", IMAGE_INPUT_METER, _MTOK, "in"),
    _Rule("image_output_tokens", IMAGE_OUTPUT_METER, _MTOK, "out"),
)
_BY_FIELD = {rule.field: rule for rule in _RULES}
# Worst case bills each group's units at the dearest meter present in the entry.


@dataclass(frozen=True, slots=True)
class _Line:
    units: Decimal
    price: Decimal
    per: int
    side: Side

    @property
    def base(self) -> Decimal:
        return _CTX.divide(_CTX.multiply(self.units, self.price), self.per)

    def scaled(self, factor: Decimal) -> Decimal:
        return _CTX.multiply(self.base, factor)


def _price(entry: PriceEntry, meter: str) -> Decimal | None:
    price: Decimal | None = getattr(entry.meters, meter)
    return price


def _dearest(entry: PriceEntry, meters: tuple[str, ...]) -> Decimal | None:
    prices = [p for m in meters if (p := _price(entry, m)) is not None]
    return max(prices) if prices else None


def _round_seconds(seconds: Decimal, granularity: int) -> Decimal:
    # Whole granularity units, rounded up, at least one unit for any non-zero duration.
    if seconds == 0:
        return _ZERO
    units = _CTX.divide(seconds, granularity).to_integral_value(rounding=ROUND_CEILING)
    return _CTX.multiply(max(units, Decimal(1)), granularity)


def _billable(entry: PriceEntry, usage: Usage) -> dict[str, Decimal]:
    # Partition the text counters so no token is billed twice; over-reported subsets are billed
    # in full (never under-state) and simply leave nothing for the parent meter.
    plain_input = max(usage.input_tokens - usage.cached_input_tokens - usage.cache_write_tokens, 0)
    plain_output = max(usage.output_tokens - usage.reasoning_tokens, 0)
    seconds = _round_seconds(usage.audio_seconds, entry.meters.audio_granularity_seconds)
    units = {name: Decimal(getattr(usage, name)) for name in counters(usage)}
    return units | {
        "input_tokens": Decimal(plain_input),
        "cache_write_tokens": Decimal(usage.unsplit_writes),
        "output_tokens": Decimal(plain_output),
        "audio_seconds": seconds,
    }


def _priced_lines(entry: PriceEntry, usage: Usage) -> list[_Line]:
    lines = []
    for field, units in _billable(entry, usage).items():
        if units == 0:
            continue
        rule = _BY_FIELD[field]
        prices = (_price(entry, meter) for meter in (rule.meter, *rule.fallback))
        price = next((p for p in prices if p is not None), None)
        if price is None:
            raise UnpricedUsage(f"{entry.id} has no price for {rule.meter} (usage: {field})")
        lines.append(_Line(units, price, rule.per, rule.side))
    return lines


def _factor(entry: PriceEntry, side: Side, *, long_tier: bool, worst: bool) -> Decimal:
    lc = entry.long_context
    if not long_tier or lc is None or side is None:
        return Decimal(1)
    factor = lc.input_multiplier if side == "in" else lc.output_multiplier
    # The real request may stay in the short tier: the worst case never goes below it.
    return max(factor, Decimal(1)) if worst else factor


def _total(
    entry: PriceEntry,
    lines: list[_Line],
    *,
    long_tier: bool,
    worst: bool,
    service: Decimal = Decimal(1),
) -> Money:
    total = _ZERO
    for line in lines:
        factor = _factor(entry, line.side, long_tier=long_tier, worst=worst)
        total = _CTX.add(total, line.scaled(factor))
    multiplier = _CTX.multiply(entry.price_multiplier, service)
    return Money.from_amount(_CTX.multiply(total, multiplier), entry.currency)


def unnamed_tier(entry: PriceEntry, openai_host: bool) -> str:
    """The tier an answer that names none is priced at: the one place of this rule (ADR-0053).

    An entry without `service_tiers` says nothing of tiers: its own prices (`default`). On OpenAI's
    own hosts the request names `default` and every answer names its tier, so one that does not is
    priced at the entry's dearest tier (`UNKNOWN`). On Azure and every other host it is `default`:
    an operator whose account runs a dearer tier there prices it with an override.
    """
    return UNKNOWN if openai_host and entry.service_tiers is not None else STANDARD


def tier_factor(entry: PriceEntry, tier: str | None) -> tuple[Decimal, bool]:
    """What the reported tier multiplies the entry's prices by, and whether the entry can say.

    M-46: no tier where answers name none (None) and the standard tier are the entry's prices; a
    tier the entry lists is its multiplier. Any other (`UNKNOWN`, or `UNNAMED` that
    `unnamed_tier` did not resolve) takes the dearest tier the entry lists, never below 1: the
    catalog lists every tier of the model, so nothing is billed above it. An entry without
    `service_tiers` lists none, so it cannot say (False): the call then costs at least its hold
    too (`pipeline.settle`).
    """
    if tier is None or tier == STANDARD:
        return Decimal(1), True
    tiers = entry.service_tiers
    if tiers is not None and tier in tiers:
        return tiers[tier], True
    return max((Decimal(1), *(tiers or {}).values())), tiers is not None


def compatible_server(entry: PriceEntry, *, openai_host: bool) -> bool:
    """Where cache counts the entry cannot book make a call cost at least its hold (M-50).

    Only an `openai` deployment off OpenAI's own hosts: a LiteLLM proxy or another compatible
    server, which may serve a model that bills writes above the input price and counts them its
    own way. OpenAI's own hosts, Azure OpenAI, Bedrock and the other adapters are booked as their
    usage says (ADR-0042), as the maintainer decided (ADR-0060). Returning True here would apply
    both rules (`unpriced_writes`, `parts_above_input`) to every adapter.
    """
    return entry.provider == "openai" and not openai_host


def unpriced_writes(entry: PriceEntry, usage: Usage, *, openai_host: bool) -> bool:
    """Reported cache writes that the entry gives no price for, where that matters (M-50).

    `actual_cost` books them at the input price, its fallback. A provider that bills writes bills
    them above it (Anthropic: 1.25 or 2 times), and the entry cannot say by how much, so such a
    call also costs at least its hold (`pipeline.settle`), as a tier the entry cannot price does.
    `openai_host`: the deployment is on OpenAI's own host (`compatible_server`).
    """
    unpriced = usage.cache_write_tokens > 0 and entry.meters.cache_write_per_mtok is None
    return unpriced and compatible_server(entry, openai_host=openai_host)


def parts_above_input(entry: PriceEntry, usage: Usage, *, openai_host: bool) -> bool:
    """Reads and writes above the input total that should hold them, where that matters (M-50).

    `_billable` then books the plain input as nothing: booked low, so such a call also costs at
    least its hold (`pipeline.settle`). An answer whose counts add up never trips it.
    """
    above = usage.cached_input_tokens + usage.cache_write_tokens > usage.input_tokens
    return above and compatible_server(entry, openai_host=openai_host)


def actual_cost(entry: PriceEntry, usage: Usage) -> Money:
    """Cost of reported usage in the entry's currency (convert once with `Catalog.in_ledger`)."""
    lc = entry.long_context
    long_tier = lc is not None and usage.input_tokens > lc.threshold_input_tokens
    service, _ = tier_factor(entry, usage.service_tier)
    lines = _priced_lines(entry, usage)
    return _total(entry, lines, long_tier=long_tier, worst=False, service=service)


def _audio_line(entry: PriceEntry, est: Estimate, long_tier: bool) -> list[_Line]:
    # Minute and token meters are alternatives for one clip; reserve the dearer one, compared with
    # the long-context factor that only the tokens take.
    candidates: list[_Line] = []
    if est.audio_seconds > 0 and (minute := _price(entry, "audio_input_per_minute")) is not None:
        seconds = _round_seconds(est.audio_seconds, entry.meters.audio_granularity_seconds)
        candidates.append(_Line(seconds, minute, _SECONDS_PER_MINUTE, None))
    tokens = _dearest(entry, AUDIO_TOKEN_METERS)
    if est.audio_input_tokens > 0 and tokens is not None:
        candidates.append(_Line(Decimal(est.audio_input_tokens), tokens, _MTOK, "in"))
    if (est.audio_seconds > 0 or est.audio_input_tokens > 0) and not candidates:
        raise UnpricedUsage(f"{entry.id} has no audio meter for this request")
    # Not an audio meter: it prices the same clip when the answer reports its tokens as text.
    text = _dearest(entry, INPUT_METERS)
    if est.unsplit_audio_tokens > 0 and text is not None:
        candidates.append(_Line(Decimal(est.unsplit_audio_tokens), text, _MTOK, "in"))

    def cost(line: _Line) -> Decimal:
        return line.scaled(_factor(entry, line.side, long_tier=long_tier, worst=True))

    return [max(candidates, key=cost)] if candidates else []


def _worst_lines(entry: PriceEntry, est: Estimate, long_tier: bool) -> list[_Line]:
    lines = _audio_line(entry, est, long_tier)
    text: tuple[tuple[int, tuple[str, ...], Side], ...] = (
        (est.input_tokens, INPUT_METERS, "in"),
        (est.image_input_tokens, (IMAGE_INPUT_METER,), "in"),
        (est.max_output_tokens, HOLD_OUTPUT_METERS, "out"),
    )
    for count, group, side in text:
        if count == 0:
            continue
        price = _dearest(entry, group)
        if price is None:
            raise UnpricedUsage(f"{entry.id} has no {side}put token meter")
        lines.append(_Line(Decimal(count), price, _MTOK, side))
    for field in ("characters", "images"):
        count = getattr(est, field)
        rule = _BY_FIELD[field]
        if count == 0:
            continue
        price = _price(entry, rule.meter)
        if price is None:
            raise UnpricedUsage(f"{entry.id} has no price for {rule.meter}")
        lines.append(_Line(Decimal(count), price, rule.per, rule.side))
    return lines


def worst_case(entry: PriceEntry, estimate: Estimate) -> Money:
    """Most the request can cost: dearest meters, no cache discount, dearer long-context tier.

    The long tier applies when the input estimate plus `LONG_CONTEXT_MARGIN_PERCENT` reaches the
    threshold, or when the byte bound does: chosen text can beat the estimate but not the bytes,
    so a tier is never missed while hidden prompts and images stay within their assumed sizes
    (M-14). The bound counts a clip as tokens too, billed or not: a provider's tier may count them,
    and an answer that does not split them from the text is settled with all of them as input.
    """
    lc = entry.long_context
    long_tier = lc is not None and (
        estimate.input_tokens * (100 + LONG_CONTEXT_MARGIN_PERCENT)
        >= lc.threshold_input_tokens * 100
        or estimate.input_tokens_bound >= lc.threshold_input_tokens
    )
    lines = _worst_lines(entry, estimate, long_tier)
    return _total(entry, lines, long_tier=long_tier, worst=True)
