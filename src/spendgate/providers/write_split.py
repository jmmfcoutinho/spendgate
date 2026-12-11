"""Cache writes split by lifetime, as Anthropic and a LiteLLM proxy report them (M-54, ADR-0064).

Anthropic's `usage.cache_creation` and a LiteLLM proxy's
`prompt_tokens_details.cache_creation_token_details` count the writes made for 5 minutes
(`ephemeral_5m_input_tokens`) and for 1 hour (`ephemeral_1h_input_tokens`). Each part is priced at
its own meter where the entry has one; the writes the split does not name are priced at
`cache_write_per_mtok`, which the catalog keeps at least as dear as either. So a split that cannot
be read is no split: every write is then priced as unsplit, never below its bill.

An answer that reports `usage.iterations` (server-side compaction and other features that run
several model calls) is no split either, wherever the field sits in its usage. LiteLLM 1.113.2
counts the writes of an iteration that carries no split as 5-minute writes (read in its source,
`llms/anthropic/chat/transformation.py`, lines 3303-3316), and Anthropic's top-level split need not
cover every iteration, so neither is known to name the lifetime of every write.
"""

from collections.abc import Mapping

from spendgate.providers.port import Json, count_of

FIVE_MINUTES = "ephemeral_5m_input_tokens"
ONE_HOUR = "ephemeral_1h_input_tokens"
NO_SPLIT = (0, 0)
ITERATIONS = "iterations"


def iterated(usage: Json) -> bool:
    """Whether `usage` holds an `iterations` field that is neither null nor empty, at any depth.

    A garbled one counts: it only makes every write unsplit, which costs at least as much.
    """
    pending = [usage]
    while pending:
        value = pending.pop()
        if isinstance(value, Mapping):
            found = value.get(ITERATIONS)
            if found is not None and found != []:
                return True
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False


def _counts(details: Json) -> tuple[int, int] | None:
    """The two counts; None when `details` is not an object or a count is neither null nor one.

    An absent or null count is 0: fewer split writes leave more unsplit, which costs at least as
    much.
    """
    if not isinstance(details, Mapping):
        return None
    values = (details.get(key) for key in (FIVE_MINUTES, ONE_HOUR))
    five, hour = (count_of(0 if value is None else value) for value in values)
    return None if five is None or hour is None else (five, hour)


def ttl_split(details: Json, written: int) -> tuple[int, int]:
    """(5-minute, 1-hour) writes of `details`, or `NO_SPLIT` when they cannot be read or count
    more than `written` together."""
    counts = _counts(details)
    return NO_SPLIT if counts is None or sum(counts) > written else counts


class SplitSeen:
    """The split a stream reports: each count at the most it was, as the stream's other counts.

    Two readings that move writes from one lifetime to the other then count more than the writes
    together, and read as no split.
    """

    def __init__(self) -> None:
        self._most = NO_SPLIT
        self._broken = False

    def take(self, usage: Mapping[str, Json]) -> None:
        """One reading of a usage's `cache_creation`; None (absent) says nothing. A usage that
        reports iterations voids the split for the whole stream."""
        details = usage.get("cache_creation")
        if iterated(usage):
            self._broken = True
        if details is None:
            return
        counts = _counts(details)
        if counts is None:
            self._broken = True
            return
        self._most = (max(self._most[0], counts[0]), max(self._most[1], counts[1]))

    def result(self, written: int) -> tuple[int, int]:
        """The split, or `NO_SPLIT` when a reading was garbled or the counts exceed `written`."""
        return NO_SPLIT if self._broken or sum(self._most) > written else self._most
