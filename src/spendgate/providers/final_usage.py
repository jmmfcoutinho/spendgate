"""The usage a stream ends with, and whether it can be trusted (M-39).

Shared by the adapters whose final usage is one object: OpenAI, Azure OpenAI and Bedrock. A usage
that cannot be trusted is never dropped: a host may have reported more than the hold. The stream
is then worth at least the hold (`StreamRelay.least`), and each part of the usage counts at the
most it was ever reported, so the charge is the larger of the two.
"""

from spendgate.core.cost import Usage
from spendgate.core.service_tiers import UNKNOWN


class FinalUsage:
    """Fed what a stream says of its usage, in order."""

    def __init__(self) -> None:
        self._last: Usage | None = None  # the final usage that came last
        self._before: Usage | None = None  # the reading before the next one, final or not
        self._most: Usage | None = None
        self._ended = False  # `_last` came and the answer has not gone on since
        self._broken = False

    def take(self, usage: Usage | None) -> None:
        """A final usage; None when it cannot be read."""
        self._broken = self._broken or usage is None
        if usage is not None:
            self._note(usage)
            self._last, self._ended = usage, True

    def aside(self, usage: Usage | None) -> None:
        """A usage that is not where the final one belongs: it only counts against that one."""
        if usage is not None:
            self._broken = self._broken or (self._last is not None and usage != self._last)
            self._note(usage)

    def goes_on(self) -> None:
        """More of the answer, or something unreadable, after which a usage is not the last word."""
        self._ended = False

    def _note(self, usage: Usage) -> None:
        self._broken = self._broken or lowers(self._before, usage)
        self._before, self._most = usage, most(self._most, usage)

    @property
    def doubtful(self) -> bool:
        return self._broken or not self._ended

    def result(self) -> Usage | None:
        """None until a final usage was read: a running total is never one (M-13)."""
        return self._most if self._last is not None and self.doubtful else self._last


def lowers(before: Usage | None, after: Usage) -> bool:
    """Whether a later usage of the same answer lowers any separately priced part.

    Final usage is sent once, or as totals that only grow: one that falls is not trusted. Every
    part counts, a cached or reasoning share included: which of two parts costs more is the
    catalog's to say (a cached price can be above the full one).
    """
    if before is None:
        return False
    return any(b > a for b, a in zip(_every_part(before), _every_part(after), strict=True))


def _every_part(usage: Usage) -> tuple[int, ...]:
    """The priced parts, and the totals a long-context price is chosen by."""
    audio = (usage.audio_input_tokens, usage.cached_audio_input_tokens, usage.audio_output_tokens)
    return (usage.input_tokens, usage.output_tokens, *_parts(usage), *audio)


def most(one: Usage | None, other: Usage) -> Usage:
    """A usage that costs at least as much as either, whatever the prices.

    Each separately priced part (plain, cached and written input, the writes by lifetime, plain and
    reasoning output, plain and cached audio input, audio output) is taken at the larger of the
    two, then the parts are put back together.
    """
    if one is None:
        return other
    a, b = _parts(one), _parts(other)
    parts = (max(x, y) for x, y in zip(a, b, strict=True))
    plain, cached, unsplit, five, hour, text, reasoning = parts
    return Usage(
        input_tokens=plain + cached + unsplit + five + hour,
        output_tokens=text + reasoning,
        cached_input_tokens=cached,
        cache_write_tokens=unsplit + five + hour,
        cache_write_5m_tokens=five,
        cache_write_1h_tokens=hour,
        reasoning_tokens=reasoning,
        audio_input_tokens=max(one.audio_input_tokens, other.audio_input_tokens),
        cached_audio_input_tokens=max(
            one.cached_audio_input_tokens, other.cached_audio_input_tokens
        ),
        audio_output_tokens=max(one.audio_output_tokens, other.audio_output_tokens),
        # Two readings that name different tiers leave the tier unknown: its dearest (M-46).
        service_tier=one.service_tier if one.service_tier == other.service_tier else UNKNOWN,
    )


def _parts(usage: Usage) -> tuple[int, int, int, int, int, int, int]:
    cached, written = usage.cached_input_tokens, usage.cache_write_tokens
    return (
        max(usage.input_tokens - cached - written, 0),
        cached,
        usage.unsplit_writes,
        usage.cache_write_5m_tokens,
        usage.cache_write_1h_tokens,
        max(usage.output_tokens - usage.reasoning_tokens, 0),
        usage.reasoning_tokens,
    )
