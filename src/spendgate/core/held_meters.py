"""Which meters a catalog entry may price in each mode: the ones the hold counts (M-25, ADR-0042).

A meter the provider bills but the hold does not count spends money no budget ever saw. So an entry
may only carry the meters its mode's worst case counts; any other is refused when the catalog
loads. How many units the hold counts is `core.estimate`'s matter. Pure: no I/O, no internal
imports.
"""

from collections.abc import Collection, Mapping
from decimal import Decimal

# A cache write's price by lifetime is never above `cache_write_per_mtok` (M-54), so the hold's
# dearest input meter is the same with them or without; they are listed so that it stays so.
INPUT_METERS = (
    "input_per_mtok",
    "cached_input_per_mtok",
    "cache_write_per_mtok",
    "cache_write_5m_per_mtok",
    "cache_write_1h_per_mtok",
)
# Meters that bill reply tokens; the hold prices the output ceiling at the dearest of them.
OUTPUT_METERS = ("output_per_mtok", "reasoning_per_mtok", "audio_output_per_mtok")
AUDIO_TOKEN_METERS = ("audio_input_per_mtok", "cached_audio_input_per_mtok")
# Image generation (M-55, ADR-0065): reference images in, generated images out, each with its own
# price. The hold prices the output ceiling at the dearest of `HOLD_OUTPUT_METERS`, so an image
# model that also bills text and thinking is held as if all of it were image tokens.
IMAGE_INPUT_METER = "image_input_per_mtok"
IMAGE_OUTPUT_METER = "image_output_per_mtok"
HOLD_OUTPUT_METERS = (*OUTPUT_METERS, IMAGE_OUTPUT_METER)
TEXT_MODES = ("chat", "responses", "messages")

_AUDIO_METERS = frozenset({*AUDIO_TOKEN_METERS, "audio_input_per_minute"})
_TEXT = frozenset({*INPUT_METERS, *OUTPUT_METERS}) | _AUDIO_METERS
_SPEECH_TOKENS = frozenset({*INPUT_METERS, *OUTPUT_METERS})
# `per_image` is in no mode: providers bill generated images as image output tokens, which the
# image mode prices per token (M-55), and the hold counts the images a request carries as tokens.
HELD_METERS: Mapping[str, frozenset[str]] = {
    "chat": _TEXT,
    "responses": _TEXT,
    "messages": _TEXT,
    "embedding": frozenset(INPUT_METERS),
    "transcription": _TEXT,
    "speech": _SPEECH_TOKENS | {"per_1k_characters"},
    "image": frozenset(
        {"input_per_mtok", "output_per_mtok", IMAGE_INPUT_METER, IMAGE_OUTPUT_METER}
    ),
}


def meters_problem(
    mode: str,
    provider: str,
    prices: Mapping[str, Decimal],
    has_ceiling: bool,  # the entry sets `limits.max_output_tokens`
    has_sizes: bool = False,  # it sets `limits.image_output_tokens`
) -> str | None:
    """Why an entry's priced meters (`prices`, by meter) must not load, or None."""
    if has_sizes and mode != "image":
        return "limits.image_output_tokens is for the image mode only"
    priced = prices.keys()
    if unheld := sorted(priced - HELD_METERS[mode]):
        return f"{mode} cannot price {', '.join(unheld)}: the hold does not count it"
    if mode == "image":
        return _image_problem(priced, has_ceiling=has_ceiling)
    return _mode_problem(mode, provider, priced, has_ceiling=has_ceiling)


def _mode_problem(
    mode: str, provider: str, priced: Collection[str], *, has_ceiling: bool
) -> str | None:
    if mode in TEXT_MODES:
        # A caller marks blocks for caching, and Anthropic bills the write above the input price.
        # Presence only: whether the price is the right one is the operator's to check.
        if provider == "anthropic" and "cache_write_per_mtok" not in priced:
            return "an anthropic entry needs cache_write_per_mtok"
        return None
    # Speech answers carry no usage: a call is booked by its characters or at its full hold, so
    # an entry that billed both ways would be booked by its characters alone.
    if "per_1k_characters" in priced and not _SPEECH_TOKENS.isdisjoint(priced):
        return "speech is priced per character or per token, not both"
    # No request field bounds a transcript or an utterance: the hold rests on this limit alone.
    if not frozenset(OUTPUT_METERS).isdisjoint(priced) and not has_ceiling:
        return f"{mode} with an output meter needs limits.max_output_tokens"
    return None


def write_fallback_problem(prices: Mapping[str, Decimal]) -> str | None:
    """M-54: `cache_write_per_mtok` prices the writes an answer does not split by lifetime, and
    each lifetime's own price falls back to it, so it is never below either."""
    fallback = prices.get("cache_write_per_mtok")
    for name in ("cache_write_5m_per_mtok", "cache_write_1h_per_mtok"):
        split = prices.get(name)
        if split is not None and (fallback is None or fallback < split):
            return (
                f"{name} needs cache_write_per_mtok at least as high: it prices the writes an "
                "answer does not split by lifetime"
            )
    return None


def _image_problem(priced: Collection[str], *, has_ceiling: bool) -> str | None:
    """An image entry prices the prompt and the images it makes; text out needs a ceiling."""
    if "input_per_mtok" not in priced or IMAGE_OUTPUT_METER not in priced:
        return "image needs input_per_mtok and image_output_per_mtok"
    if "output_per_mtok" in priced and not has_ceiling:
        return "image with output_per_mtok needs limits.max_output_tokens"
    return None
