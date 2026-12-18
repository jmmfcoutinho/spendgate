"""Step 9: the attempts of one request and the one money transition that closes them.

`Book` is the pipeline's memory of a request after the hold: finished attempts, the attempt in
flight, and what the last attempt is worth. `decide` turns it into exactly one ledger call:
`release` when every attempt was `not_processed` (nothing may have been done), `settle` otherwise.
Charging comes only from `core.outcomes.charge` (M-13); nothing here prices a fact twice.
"""

import logging
from collections.abc import Mapping
from dataclasses import astuple, dataclass, field, replace
from decimal import ROUND_CEILING, Decimal

from spendgate.core.catalog import Catalog, PriceEntry
from spendgate.core.cost import (
    UnpricedUsage,
    Usage,
    actual_cost,
    parts_above_input,
    tier_factor,
    unnamed_tier,
    unpriced_writes,
)
from spendgate.core.failures import CallErrorCode
from spendgate.core.money import INT64_MAX, Money
from spendgate.core.outcomes import Least, Outcome, charge
from spendgate.core.service_tiers import UNNAMED
from spendgate.core.upstream_facts import NO_FACTS, UpstreamFacts, facts, relay
from spendgate.ledger.port import AttemptRecord
from spendgate.ledger.port import Usage as LedgerUsage
from spendgate.pipeline.departure import Departure
from spendgate.providers.port import Deployment

_MS = 1000
_log = logging.getLogger("spendgate.pipeline")
# C-22: reported usage worth more than this many holds is booked in full but flagged for review.
# The hold already contains the full output ceiling, so an honest call stays far below it.
SANITY_FACTOR = 10


@dataclass(frozen=True, slots=True)
class Pricing:
    """The catalog entry that prices the request and what the hold is worth in ledger money."""

    entry: PriceEntry
    fx_rate_nano: int
    worst: Money  # ledger currency: the hold
    # The same hold without its output ceiling: what a rejected prompt may cost. None: not known
    # apart, so the whole hold stands for it.
    worst_input: Money | None = None

    def at_least(self, least: Least | None) -> Money | None:
        """`least` in ledger money; None when no answer was read (the outcome's rule decides)."""
        if least is None:
            return None
        if least is Least.NOTHING:
            return Money.zero(self.worst.currency)
        return self.worst_input or self.worst if least is Least.INPUT else self.worst


@dataclass(frozen=True, slots=True)
class Reading:
    """What one attempt's reported usage is worth, priced once (CR-04, CR-08).

    `cost` None means "charge the full hold": no usage, a meter the entry cannot price, or
    (`absurd`) usage the ledger cannot store. An absurd reading keeps no usage at all. `unsure`:
    the answer names a service tier (M-46), or through an OpenAI-compatible server cache writes its
    entry cannot price or reads and writes above its input (M-50), so the call costs at least the
    hold. `upstream`: what the answer's upstream headers say (ADR-0063); `relayed`, the headers
    copied onto the client's answer.
    """

    usage: Usage | None = None
    native: Money | None = None
    cost: Money | None = None  # ledger currency
    absurd: bool = False
    unsure: bool = False
    upstream: UpstreamFacts = NO_FACTS
    relayed: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Flight:
    """An attempt under way: a cancel from here on counts as sent (M-13) unless `departure` knows
    that nothing of it has left."""

    number: int
    provider: str
    deployment: str
    started_at: int
    region: str | None = None  # the deployment's: names a Region-scoped price on the row
    departure: Departure = field(default_factory=Departure)


@dataclass(slots=True)
class Book:
    """Attempts of one request, in order. Charges are filled in by `decide`, not earlier."""

    pricing: Pricing
    label: str  # first candidate's deployment label: names an attempt-less release in events
    idle_outcome: Outcome = Outcome.INTERNAL_ERROR  # how an attempt-less release is labelled
    attempts: list[AttemptRecord] = field(default_factory=list)
    flight: Flight | None = None
    actual: Money | None = None  # ledger-currency cost of the last attempt's usage, if known
    usage: Usage | None = None
    least: Least | None = None  # the least the last attempt's answer may cost (M-28)
    stop_code: CallErrorCode | None = None  # why the gateway cut the attempt in flight (ADR-0045)
    budget_ids: frozenset[str] | None = None  # what the hold took: the headers report only these
    # What the tier a stream named multiplies its hold by when no usage was read (M-46).
    unread: Decimal = Decimal(1)
    relayed: Mapping[str, str] = field(default_factory=dict)  # the last answer's relayed headers

    def note(self, reading: Reading, least: Least, tier: str | None = None) -> None:
        """Remember what the attempt that just ended is worth (what `decide` charges). `tier`: the
        service tier a stream named before it ended; charged on the hold if no usage was read."""
        self.usage, self.actual, self.relayed = reading.usage, reading.cost, reading.relayed
        self.least = Least.HOLD if reading.unsure else least
        self.unread = max(Decimal(1), tier_factor(self.pricing.entry, tier)[0])

    @property
    def sent(self) -> bool:
        """The attempt under way may have reached the provider."""
        return self.flight is not None and self.flight.departure.sent

    @property
    def next_number(self) -> int:
        return len(self.attempts) + 1


@dataclass(frozen=True, slots=True)
class Decision:
    """The single ledger transition for a request."""

    release: bool
    charge: Money
    attempts: tuple[AttemptRecord, ...]
    outcome: Outcome
    deployment: str
    over: bool = False  # the charge is above the hold: the sweeper's charge would not cover it
    above_nano: int = 0  # by how much; what is lost if the sweeper charges the hold instead


@dataclass(frozen=True, slots=True)
class Closed:
    """The result of closing a request: the decision, what the ledger booked, what is left."""

    decision: Decision
    # What the ledger holds as this request's charge: not always `decision.charge`, as a hold the
    # sweeper already charged stays charged (M-04). None: the ledger did not answer, so it is not
    # known here: it may have booked the close, the heartbeat may still book it, or the sweeper
    # charges the hold.
    cost: Money | None
    remaining: tuple[Money, str] | None = None  # tightest budget room and its scope path

    @property
    def charged(self) -> bool:
        """The call is charged: a settle was decided (the ledger's answer or not: one way or
        another it is booked or the hold is charged), or the hold was swept before its release."""
        return not self.decision.release or (self.cost is not None and self.cost.nano > 0)


def ledger_usage(usage: Usage) -> LedgerUsage:
    """The ledger's counters. Image tokens are booked with the text ones: the call row has no
    columns of their own (ADR-0065), and its cost is priced from the split before this."""
    return LedgerUsage(
        tokens_in=usage.input_tokens + usage.image_input_tokens,
        tokens_out=usage.output_tokens + usage.image_output_tokens,
        tokens_cached=usage.cached_input_tokens,
        tokens_cache_write=usage.cache_write_tokens,
        tokens_cache_write_5m=usage.cache_write_5m_tokens,
        tokens_cache_write_1h=usage.cache_write_1h_tokens,
        tokens_reasoning=usage.reasoning_tokens,
        audio_tokens_in=usage.audio_input_tokens + usage.cached_audio_input_tokens,
        audio_tokens_out=usage.audio_output_tokens,
        audio_ms=int(usage.audio_seconds * _MS),
        characters=usage.characters,
        images=usage.images,
    )


def _fits(usage: Usage) -> bool:
    return all(abs(v) <= INT64_MAX for v in astuple(ledger_usage(usage)))


def read_usage(
    catalog: Catalog, entry: PriceEntry, usage: Usage | None, *, openai_host: bool
) -> Reading:
    """Price reported usage once. Anything unreadable or unstorable charges the full hold.

    `openai_host`: the deployment is on OpenAI's own host, where an answer that names no service
    tier is priced by `unnamed_tier` (M-46), and where cache counts the entry cannot book do not
    raise the cost to the hold (`unpriced_writes`, `parts_above_input`, M-50).

    A meter the entry cannot price keeps the usage for the record but no cost. Usage whose
    counters or price do not fit the ledger's int64 is `absurd` (C-22, M-03): the hold is charged
    and the call is flagged for review; it is never an exception that leaves the hold pending.
    """
    if usage is None:
        return Reading()
    if usage.service_tier == UNNAMED:
        usage = replace(usage, service_tier=unnamed_tier(entry, openai_host))
    try:
        if not _fits(usage):
            return Reading(absurd=True)
        native = actual_cost(entry, usage)
        cost = catalog.in_ledger(native)
    except UnpricedUsage:
        return Reading(usage)
    except (ArithmeticError, ValueError):  # a Decimal overflow, an impossible conversion
        return Reading(absurd=True)
    if max(native.nano, cost.nano) > INT64_MAX:
        return Reading(absurd=True)
    _, sure = tier_factor(entry, usage.service_tier)
    cache = unpriced_writes(entry, usage, openai_host=openai_host) or parts_above_input(
        entry, usage, openai_host=openai_host
    )
    return Reading(usage, native, cost, unsure=not sure or cache)


def upstream_reading(
    reading: Reading, pricing: Pricing, target: Deployment, headers: Mapping[str, str], status: int
) -> Reading:
    """The reading with what the upstream's headers say (ADR-0063).

    M-52: on an `upstream: litellm` deployment, a 2xx that is a LiteLLM response-cache hit costs
    nothing: the provider was not called, and the usage it replays is kept for the record but not
    priced. Every other answer keeps its price; LiteLLM's stated cost is recorded, never charged.
    """
    said = facts(target.upstream, headers, answered=200 <= status < 300)  # noqa: PLR2004
    relayed = relay(headers, target.relay_headers)
    if not said.cache_hit:
        return replace(reading, upstream=said, relayed=relayed)
    native = Money.zero(pricing.entry.currency)
    free = Money.zero(pricing.worst.currency)
    return Reading(reading.usage, native, free, upstream=said, relayed=relayed)


def at_tier(hold: Money, factor: Decimal) -> Money:
    """The hold at the tier a stream named, rounded up and storable (M-46)."""
    nano = (Decimal(hold.nano) * factor).to_integral_value(rounding=ROUND_CEILING)
    return Money(min(int(nano), INT64_MAX), hold.currency)


def needs_review(request_id: str, reading: Reading, hold: Money) -> bool:
    """True when the reading was unstorable or costs more than `SANITY_FACTOR` holds."""
    if reading.absurd:
        _log.warning("unstorable provider usage flagged for review request_id=%s", request_id)
        return True
    return flag_review(request_id, reading.cost, hold)


def flag_review(request_id: str, actual: Money | None, hold: Money) -> bool:
    """C-22: True (and a warning) when reported usage costs more than `SANITY_FACTOR` holds.

    Only a flag: the usage is booked as reported, never clamped (M-03). The warning carries the
    request id and the two amounts, nothing from the request or the provider's text.
    """
    if actual is None or actual.nano <= SANITY_FACTOR * hold.nano:
        return False
    _log.warning(
        "absurd provider usage flagged for review request_id=%s actual=%s hold=%s",
        request_id,
        actual.format(),
        hold.format(),
    )
    return True


def log_full(request_id: str) -> None:
    """C-22, M-22: the ledger booked a charge up to what a period can hold and flagged the call."""
    _log.warning("charge filled a budget period, flagged for review request_id=%s", request_id)


def fx_rate_nano(catalog: Catalog, currency: str) -> int:
    """Units of ledger money per unit of `currency`, as integer nano, for the calls row."""
    one = Money.from_amount(Decimal(1), currency)
    return catalog.in_ledger(one).nano


def attempt_record(  # noqa: PLR0913 - one attempt's facts, built in exactly one place
    book: Book,
    flight: Flight,
    outcome: Outcome,
    now: int,
    *,
    request_id: str = "",
    status: int | None = None,
    not_processed: bool = False,
    error_code: CallErrorCode | None = None,
    reading: Reading | None = None,
    streamed: bool = False,
    ttfb_ms: int | None = None,
) -> AttemptRecord:
    """The `calls` row of one attempt (buffered, streamed or interrupted)."""
    entry, read = book.pricing.entry, reading or Reading()
    return AttemptRecord(
        flight.number,
        flight.provider,
        flight.deployment,
        entry.price_id_in(flight.region),
        outcome,
        0,
        flight.started_at,
        now,
        not_processed,
        entry.currency,
        book.pricing.fx_rate_nano,
        native_cost_nano=read.native.nano if read.native else 0,
        usage_cost_nano=read.cost.nano if read.cost else None,
        usage=ledger_usage(read.usage) if read.usage is not None else LedgerUsage(),
        http_status=status,
        error_code=error_code,
        streamed=streamed,
        review_required=needs_review(request_id, read, book.pricing.worst) if reading else False,
        latency_ms=max(now - flight.started_at, 0),
        ttfb_ms=ttfb_ms,
        cache_hit=read.upstream.cache_hit,
        upstream_model_id=read.upstream.model_id,
        upstream_cost_nano=read.upstream.cost_nano,
    )


def decide(book: Book, interrupted: Outcome | None, now: int) -> Decision:
    """Release or settle. `interrupted` is how the in-flight attempt ended without an answer
    (cancel, gateway error): it counts as sent, so it settles at the full hold unless usage was
    seen (it cannot have been), or its head was one of the `free_statuses`. One of which nothing
    has left is no attempt."""
    hold = book.pricing.worst
    attempts = list(book.attempts)
    if book.flight is not None and book.sent:
        outcome = interrupted or Outcome.INTERNAL_ERROR
        left, code = book.flight.departure, book.stop_code or outcome
        if left.free:  # the head said that nothing was done; only its body was still to come
            outcome = Outcome.THROTTLED
        attempts.append(
            attempt_record(
                book,
                book.flight,
                outcome,
                now,
                status=left.status,
                not_processed=left.free,
                error_code=code,
            )
        )
    if not attempts:  # nothing was ever sent: release with no `calls` row at all
        return Decision(
            True, Money.zero(hold.currency), (), interrupted or book.idle_outcome, book.label
        )
    if all(a.not_processed for a in attempts):
        released = tuple(replace(a, charged_nano=0) for a in attempts)
        last = attempts[-1]
        return Decision(True, Money.zero(hold.currency), released, last.outcome, last.deployment)
    last = attempts[-1]
    read = book.flight is None  # an attempt still in flight has no answer: nothing was read
    amount = charge(
        last.outcome,
        book.actual if read else None,
        at_tier(hold, book.unread) if read else hold,
        not_processed=last.not_processed,
        least=book.pricing.at_least(book.least if read else None),
    )
    attempts[-1] = replace(last, charged_nano=amount.nano)
    above = max(amount.nano - hold.nano, 0)
    return Decision(False, amount, tuple(attempts), last.outcome, last.deployment, above > 0, above)
