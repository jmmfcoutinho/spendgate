"""A yardstick for the hold: the most a provider bills for a request, under this file's model.

The model: one token per common word, 32 audio tokens a second, the characters of the input, the
output up to the forwarded ceiling or else the entry's limit, one generated image, a minute of
generated speech, `PICTURE_INPUT_TOKENS` per picture an image edit sends, and the output tokens
of the pictures asked for by OpenAI's calculator (`calculator_tokens`). A provider that counts
otherwise is not modelled. Written apart from `core.cost` and `core.estimate` on purpose, from
what was sent and the entry's prices alone, so a mistake there is not repeated here. Every meter
of the catalog must be in `GROUP`; the tests that use this fail until a new one is (M-25).
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal

from spendgate.core.catalog import PriceEntry

# How each meter is billed. Meters of one group are alternatives for the same units: a token is
# plain, cached or a cache write, so the provider bills at most all of them at the dearest.
GROUP: Mapping[str, str] = {
    "input_per_mtok": "text",
    "cached_input_per_mtok": "text",
    "cache_write_per_mtok": "text",
    "cache_write_5m_per_mtok": "text",
    "cache_write_1h_per_mtok": "text",
    "output_per_mtok": "output",
    "reasoning_per_mtok": "output",
    "audio_output_per_mtok": "output",
    "audio_input_per_mtok": "audio tokens",
    "cached_audio_input_per_mtok": "audio tokens",
    "audio_input_per_minute": "audio minutes",
    "per_1k_characters": "characters",
    "per_image": "images",
    "image_input_per_mtok": "pictures in",
    "image_output_per_mtok": "pictures out",
}
NOT_A_PRICE = frozenset({"audio_granularity_seconds"})
PROVIDER_AUDIO_TOKENS_PER_SECOND = 32  # Gemini audio input, the higher of two documented rates
UNKNOWN_OUTPUT_TOKENS = (
    100_000  # a model's own limit when neither the request nor the entry has one
)
GENERATED_SECONDS = Decimal(60)  # audio a speech call may produce: no request field bounds it
# A GPT Image input picture: the most the images-vision guide gives for one (gpt-image-1 at high
# fidelity, 6,240 tokens, read 2026-12-18), rounded up. No figure is published for later models.
PICTURE_INPUT_TOKENS = 6_500


def calculator_tokens(patches: int, multiplier: float, width: int, height: int) -> int:
    """Output tokens of one picture as the script of OpenAI's image cost calculator works them out
    (`GptImageTokenCalculator`, read 2026-12-18), in its own floating point."""
    longer, shorter = max(width, height), min(width, height)
    s = patches / (longer / shorter)
    whole = math.floor(s)
    across = whole + whole % 2 if s - whole == 0.5 else math.floor(s + 0.5)
    count = math.ceil(patches * across * (2e6 + width * height) / 4e6)
    return math.ceil(count * multiplier)


@dataclass(frozen=True, slots=True)
class Sent:
    """What reached the provider. `ceiling` is the output ceiling in the forwarded body, if any."""

    ceiling: int | None
    text_tokens: int
    characters: int
    audio_seconds: Decimal = Decimal(0)
    pictures: int = 0  # pictures an image edit sends
    picture_tokens: int = 0  # output tokens of the pictures asked for (`calculator_tokens`)
    # Gemini: text, thinking and pictures all count against the one `maxOutputTokens` sent, so the
    # output is billed at most once, at whichever price is dearer (ADR-0066).
    shared: bool = False


def _ceil(value: Decimal) -> Decimal:
    return value.to_integral_value(rounding=ROUND_CEILING)


def quantities(entry: PriceEntry, sent: Sent) -> Mapping[str, Decimal]:
    """Units per group the provider can bill. 0 means the request cannot cause that bill."""
    limit = entry.limits.max_output_tokens if entry.limits is not None else None
    own_limit = UNKNOWN_OUTPUT_TOKENS if limit is None else limit
    audio = sent.audio_seconds or (GENERATED_SECONDS if entry.mode == "speech" else Decimal(0))
    step = entry.meters.audio_granularity_seconds
    return {
        "text": Decimal(sent.text_tokens),
        "output": Decimal(own_limit if sent.ceiling is None else sent.ceiling),
        "audio tokens": _ceil(audio * PROVIDER_AUDIO_TOKENS_PER_SECOND),
        "audio minutes": _ceil(audio / step) * step / 60,
        "characters": Decimal(sent.characters),
        "images": Decimal(1),  # one the model may generate; none has to be sent
        "pictures in": Decimal(sent.pictures * PICTURE_INPUT_TOKENS),
        "pictures out": Decimal(sent.picture_tokens),
    }


_PER = {"audio minutes": 1, "characters": 1000, "images": 1}


def most_billed(entry: PriceEntry, sent: Sent) -> Decimal:
    """In the entry's currency, unrounded."""
    units = quantities(entry, sent)
    lc = entry.long_context
    # Read with the audio tokens: a provider may report them all as input tokens.
    heard = units["audio tokens"] if sent.audio_seconds else Decimal(0)
    tier = lc if lc and units["text"] + heard > lc.threshold_input_tokens else None
    into = max(tier.input_multiplier, Decimal(1)) if tier else Decimal(1)
    out = max(tier.output_multiplier, Decimal(1)) if tier else Decimal(1)
    factors = {"text": into, "audio tokens": into, "output": out}

    def line(group: str, *price_groups: str) -> Decimal:
        prices = [
            price
            for meter, of in GROUP.items()
            if of in (price_groups or (group,)) and (price := getattr(entry.meters, meter))
        ]
        per = _PER.get(group, 1_000_000)
        return units[group] * max(prices, default=Decimal(0)) * factors.get(group, 1) / per

    # A clip is billed by the minute or by the token; an unsplit answer bills its tokens as text.
    unsplit = ("audio tokens", "text") if sent.audio_seconds else ("audio tokens",)
    audio = max(line("audio minutes"), line("audio tokens", *unsplit))
    made = (max if sent.shared else _plus)(line("output"), line("pictures out"))
    total = line("text") + audio + line("characters") + line("images") + made
    total += line("pictures in")
    return total * entry.price_multiplier


def _plus(a: Decimal, b: Decimal) -> Decimal:
    return a + b
