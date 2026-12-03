"""Which meters a catalog entry may price in each mode: the ones the hold counts (M-25, ADR-0042).

A meter the provider bills but the hold does not count spends money no budget ever saw. So an entry
may only carry the meters its mode's worst case counts; any other is refused when the catalog
loads. How many units the hold counts is `core.estimate`'s matter. Pure: no I/O, no internal
imports.
"""

from collections.abc import Mapping, Set

INPUT_METERS = ("input_per_mtok", "cached_input_per_mtok", "cache_write_per_mtok")
# Meters that bill reply tokens; the hold prices the output ceiling at the dearest of them.
OUTPUT_METERS = ("output_per_mtok", "reasoning_per_mtok", "audio_output_per_mtok")
AUDIO_TOKEN_METERS = ("audio_input_per_mtok", "cached_audio_input_per_mtok")
TEXT_MODES = ("chat", "responses", "messages")

_AUDIO_METERS = frozenset({*AUDIO_TOKEN_METERS, "audio_input_per_minute"})
_TEXT = frozenset({*INPUT_METERS, *OUTPUT_METERS}) | _AUDIO_METERS
_SPEECH_TOKENS = frozenset({*INPUT_METERS, *OUTPUT_METERS})
# `per_image` is in no mode: no adapter reads a billed image count back, and the hold counts only
# the images a request carries, never the ones a model generates.
HELD_METERS: Mapping[str, frozenset[str]] = {
    "chat": _TEXT,
    "responses": _TEXT,
    "messages": _TEXT,
    "embedding": frozenset(INPUT_METERS),
    "transcription": _TEXT,
    "speech": _SPEECH_TOKENS | {"per_1k_characters"},
}


def meters_problem(mode: str, provider: str, priced: Set[str], *, has_ceiling: bool) -> str | None:
    """Why an entry's `priced` meters must not load, or None.

    `has_ceiling`: the entry sets `limits.max_output_tokens`.
    """
    if unheld := sorted(priced - HELD_METERS[mode]):
        return f"{mode} cannot price {', '.join(unheld)}: the hold does not count it"
    if mode in TEXT_MODES:
        # A caller marks blocks for caching, and Anthropic bills the write above the input price.
        # Presence only: whether the price is the right one is the operator's to check.
        if provider == "anthropic" and "cache_write_per_mtok" not in priced:
            return "an anthropic entry needs cache_write_per_mtok"
        return None
    # Speech answers carry no usage: a call is booked by its characters or at its full hold, so
    # an entry that billed both ways would be booked by its characters alone.
    if "per_1k_characters" in priced and priced & _SPEECH_TOKENS:
        return "speech is priced per character or per token, not both"
    # No request field bounds a transcript or an utterance: the hold rests on this limit alone.
    if priced & frozenset(OUTPUT_METERS) and not has_ceiling:
        return f"{mode} with an output meter needs limits.max_output_tokens"
    return None
