"""M-25: which meters each mode of the catalog schema may price, and that the hold counts them.

The table is generated: every pair is built as an entry, priced by the estimator for every place a
ceiling can come from and for each price tier, and compared with `hold_bill`'s yardstick, for the
generated requests (`SHAPES`: common words or dense text, three clips). It proves which meters and
tiers a hold counts, not that the counts are right: the input estimate (M-14), the audio rate and
the model's documented output limit stay assumptions. A new mode or meter fails here until its hold
is decided in `DECIDED`.

Regression guards, which pass on 0.6.0 and prove nothing about the fix: the completeness test (but
for the estimate's new field), the zero-price test, and `never_loads_without_a_ceiling` for the text
modes and transcription.
"""

from collections.abc import Iterator, Mapping
from dataclasses import fields
from decimal import Decimal
from itertools import combinations
from typing import NamedTuple, get_args

import pytest
from pydantic import ValidationError

from spendgate.core.catalog import Meters, PriceEntry
from spendgate.core.cost import Estimate, Usage, worst_case
from spendgate.core.errors import Refusal
from spendgate.core.estimate import RequestKind, estimate
from spendgate.core.held_meters import HELD_METERS
from tests.unit.audio_builders import wav
from tests.unit.hold_bill import (
    GROUP,
    NOT_A_PRICE,
    Sent,
    calculator_tokens,
    most_billed,
    quantities,
)

MODES: tuple[str, ...] = get_args(PriceEntry.model_fields["mode"].annotation)
METERS = tuple(m for m in Meters.model_fields if m not in NOT_A_PRICE)
LIMIT, KEY_LOW, KEY_HIGH, CALLER = 500, 3, 9_000, 40
PATCHES = {"low": 16, "medium": 24, "high": 48, "xhigh": 64, "max": 96}
MULTIPLIERS = {"low": "4.2", "medium": "3.3"}
PICTURE = b"\x89PNG\r\n\x1a\n" + bytes(64)
SIZES = {"512": 747, "1K": 1120, "2K": 1680, "4K": 2520}  # Gemini 3.1 Flash Image (ADR-0066)


class Shape(NamedTuple):
    """What a generated request carries: `tokens` tokens of text and, when transcribed, a clip."""

    tokens: int
    seconds: Decimal
    dense: bool = False  # one token per byte, instead of common words

    @property
    def text(self) -> str:
        if self.dense:
            return ("7@" * self.tokens)[: self.tokens]
        return " ".join(["word"] * self.tokens)


SHAPES = (
    Shape(100, Decimal(4)),
    # Almost no text, whose estimate would otherwise hide what the clip adds.
    Shape(1, Decimal(60)),
    # Neither the text (644 at most) nor the clip (950) reaches 1,000: only the two together do. The
    # text has no slack between its tokens and its bytes, or the bytes alone would cross.
    Shape(499, Decimal(19), dense=True),
)
WAVS = {shape: wav(float(shape.seconds), rate=1000) for shape in SHAPES}
# The least each mode loads with; a mode that can be priced in two ways has one row for each.
TEXT_BASE = ("input_per_mtok", "output_per_mtok")
BASES: Mapping[str, tuple[tuple[str, ...], ...]] = {
    "chat": (TEXT_BASE,),
    "responses": (TEXT_BASE,),
    "messages": ((*TEXT_BASE, "cache_write_per_mtok"),),
    "embedding": (("input_per_mtok",),),
    "transcription": (("audio_input_per_minute",), ("audio_input_per_mtok",)),
    "speech": (("per_1k_characters",), ("audio_output_per_mtok",)),
    # GPT Image (patches), and Gemini (sizes), which also bills text and thinking (ADR-0066).
    "image": (
        ("input_per_mtok", "image_output_per_mtok"),
        ("input_per_mtok", "output_per_mtok", "image_output_per_mtok"),
    ),
}
PROVIDER = {"messages": "anthropic"}
TIERS: tuple[dict[str, object] | None, ...] = (
    None,
    {"threshold_input_tokens": 90, "input_multiplier": "2", "output_multiplier": "3"},
    # No text crosses this one alone: the long clip does, and the dense text with its clip.
    {"threshold_input_tokens": 1000, "input_multiplier": "2", "output_multiplier": "3"},
)
HELD, REFUSED, NEVER = "held", "refused at load", "cannot occur"
# HELD: the hold covers the dearest use. REFUSED: no entry of the mode may price it. NEVER: no
# adapter forwards a request of the mode that causes it (tests/integration/test_hold_table.py).
# A cache write's price by lifetime loads only beside `cache_write_per_mtok` at least as high
# (M-54): `verdict` makes that one as dear.
SPLIT_WRITES = {"cache_write_5m_per_mtok": HELD, "cache_write_1h_per_mtok": HELD}
TEXT_CELLS = {
    "input_per_mtok": HELD,
    "cached_input_per_mtok": HELD,
    "cache_write_per_mtok": HELD,
    **SPLIT_WRITES,
    "output_per_mtok": HELD,
    "reasoning_per_mtok": HELD,
    "audio_output_per_mtok": HELD,
    "audio_input_per_mtok": NEVER,
    "cached_audio_input_per_mtok": NEVER,
    "audio_input_per_minute": NEVER,
}
DECIDED: Mapping[str, Mapping[str, str]] = {
    mode: dict.fromkeys(METERS, REFUSED) | cells
    for mode, cells in {
        "chat": TEXT_CELLS,
        "responses": TEXT_CELLS,
        "messages": TEXT_CELLS,
        "embedding": {
            "input_per_mtok": HELD,
            "cached_input_per_mtok": HELD,
            "cache_write_per_mtok": HELD,
            **SPLIT_WRITES,
        },
        "transcription": {
            "input_per_mtok": HELD,
            "cached_input_per_mtok": HELD,
            "cache_write_per_mtok": HELD,
            **SPLIT_WRITES,
            "output_per_mtok": HELD,
            "reasoning_per_mtok": HELD,
            "audio_output_per_mtok": HELD,
            "audio_input_per_mtok": HELD,
            "cached_audio_input_per_mtok": HELD,
            "audio_input_per_minute": HELD,
        },
        "speech": {
            "input_per_mtok": HELD,
            "cached_input_per_mtok": HELD,
            "cache_write_per_mtok": HELD,
            **SPLIT_WRITES,
            "output_per_mtok": HELD,
            "reasoning_per_mtok": HELD,
            "audio_output_per_mtok": HELD,
            "per_1k_characters": HELD,
        },
        "image": {
            "input_per_mtok": HELD,
            "output_per_mtok": HELD,
            "image_input_per_mtok": HELD,
            "image_output_per_mtok": HELD,
        },
    }.items()
}
CEILING_FIELD = {
    "chat": "max_tokens",
    "responses": "max_output_tokens",
    "messages": "max_tokens",
}


def build(
    mode: str, prices: Mapping[str, str], tier: dict[str, object] | None, limit: int | None = LIMIT
) -> PriceEntry | None:
    """The entry, or None when it does not load."""
    raw: dict[str, object] = {
        "id": f"{PROVIDER.get(mode, 'openai')}/m",
        "mode": mode,
        "currency": "USD",
        "effective_from": "2026-01-01",
        "source_url": "https://example.com/p",
        "verified": False,
        "meters": dict(prices),
        "price_multiplier": "1.5",
        "long_context": tier,
        "limits": {"max_output_tokens": limit, "context_window": 9_000},
    }
    if mode == "image":  # its ceiling is `image_output`: absent with `limit` None
        gemini = "output_per_mtok" in prices  # sizes (ADR-0066), else GPT Image 2.6's (ADR-0065)
        spec: dict[str, object] = (
            {"sizes": SIZES, "extra_tokens": 1024}
            if gemini
            else {"patches": PATCHES, "multipliers": MULTIPLIERS}
        )
        raw["limits"] = {"image_output": spec} if limit is not None else {}
        if gemini:  # its adapter enforces the cap; text output is never dearer than a picture
            raw["id"] = "google/m"
            out, made = (
                Decimal(prices.get(k, "0")) for k in ("output_per_mtok", "image_output_per_mtok")
            )
            raw["meters"] = dict(prices) | (
                {"image_output_per_mtok": str(out)} if out > made else {}
            )
    try:
        return PriceEntry.model_validate(raw)
    except ValidationError:
        return None


def priced(entry: PriceEntry) -> set[str]:
    return {m for m in METERS if getattr(entry.meters, m) is not None}


def request(mode: str, shape: Shape) -> dict[str, object]:
    if mode in ("chat", "messages"):
        return {"messages": [{"role": "user", "content": shape.text}]}
    if mode == "transcription":
        return {"file": WAVS[shape], "prompt": shape.text}
    if mode == "image":  # an edit of one picture, its size and quality left to the model
        return {"prompt": shape.text, "image": PICTURE}
    return {"input": shape.text}


def sent(mode: str, shape: Shape, ceiling: int | None, entry: PriceEntry | None = None) -> Sent:
    seconds = shape.seconds if mode == "transcription" else Decimal(0)
    if mode != "image":
        return Sent(ceiling, shape.tokens, len(shape.text), seconds)
    spec = entry.limits.image_output if entry is not None and entry.limits is not None else None
    if spec is not None and spec.sizes is not None:  # Google stops all output at the cap sent
        return Sent(ceiling, shape.tokens, len(shape.text), seconds, 1, ceiling or 0, shared=True)
    made = max(  # the largest picture the API takes (2880 squared pixels), at every quality
        calculator_tokens(patches, float(MULTIPLIERS.get(q, "1")), 2880, 2880)
        for q, patches in PATCHES.items()
    )
    return Sent(ceiling, shape.tokens, len(shape.text), seconds, pictures=1, picture_tokens=made)


def uncovered(mode: str, entry: PriceEntry) -> Iterator[str]:
    """Every (caller, key) ceiling for which the hold is below what the provider could bill."""
    for shape in SHAPES:
        yield from uncovered_request(mode, entry, shape)


def uncovered_request(mode: str, entry: PriceEntry, shape: Shape) -> Iterator[str]:
    body = request(mode, shape)
    field = CEILING_FIELD.get(mode)
    for caller in (None, CALLER):
        for key in (None, KEY_LOW, KEY_HIGH):  # a config default takes the key's place
            # A ceiling in a body whose endpoint has none is dropped by every adapter.
            asked = {} if caller is None else {field or "max_output_tokens": caller}
            kind = RequestKind(mode)
            held = estimate(kind, body | asked, entry=entry, key_max_output_tokens=key)
            if isinstance(held, Refusal):
                continue  # nothing is sent
            forwarded = field or (mode == "image" and entry.meters.output_per_mtok is not None)
            billed = most_billed(
                entry, sent(mode, shape, held.max_output_tokens if forwarded else None, entry)
            )
            if Decimal(worst_case(entry, held).nano) / 10**9 < billed:
                yield f"{mode} {sorted(priced(entry))} {shape} caller={caller} key={key}"


def dearest(meter: str, price: str) -> dict[str, str]:
    """`meter` at `price`, with the fallback a cache write's price by lifetime needs (M-54)."""
    fallback = {"cache_write_per_mtok": price} if meter in SPLIT_WRITES else {}
    return {meter: price} | fallback


def verdict(mode: str, meter: str) -> str:
    """What the code does with `meter` in `mode`, made the dearest price of the entry."""
    loads = [
        entry
        for base in BASES[mode]
        for tier in TIERS
        for dear in ("1000", "2")  # also a price only just above the others'
        if (entry := build(mode, dict.fromkeys(base, "1") | dearest(meter, dear), tier)) is not None
    ]
    if not loads:
        return REFUSED
    for entry in loads:
        if missing := next(uncovered(mode, entry), None):
            return f"NOT HELD: {missing}"
    units = quantities(loads[0], sent(mode, SHAPES[0], None))
    return HELD if units[GROUP[meter]] else NEVER


@pytest.mark.parametrize("mode", MODES)
def test_m25_the_hold_covers_every_meter_a_mode_may_price(mode: str) -> None:
    assert {meter: verdict(mode, meter) for meter in METERS} == DECIDED[mode]


def test_m25_every_mode_meter_and_counter_has_a_decided_hold() -> None:
    # A new one fails here first: decide how it is billed (`GROUP`), held and refused (`DECIDED`).
    assert set(MODES) == set(DECIDED) == set(BASES) == set(HELD_METERS)
    assert set(MODES) == {kind.value for kind in RequestKind}
    assert set(METERS) == set(GROUP)
    assert all(set(cells) == set(METERS) for cells in DECIDED.values())
    for mode, cells in DECIDED.items():
        assert HELD_METERS[mode] == {m for m, cell in cells.items() if cell != REFUSED}
    # A provider counter or an estimate that the table does not know of.
    # (`service_tier` is not a counter: it scales the price, M-46.)
    assert {f.name for f in fields(Usage)} - {"service_tier"} == {
        "input_tokens", "cached_input_tokens", "cache_write_tokens", "cache_write_5m_tokens",
        "cache_write_1h_tokens", "output_tokens",
        "reasoning_tokens", "audio_input_tokens", "cached_audio_input_tokens",
        "audio_output_tokens", "audio_seconds", "characters", "images", "image_input_tokens",
        "image_output_tokens",
    }  # fmt: skip
    assert {f.name for f in fields(Estimate)} == {
        "input_tokens", "input_tokens_bound", "max_output_tokens", "audio_input_tokens",
        "unsplit_audio_tokens", "audio_seconds", "characters", "images",
    }  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_m25_the_hold_covers_every_set_of_meters_that_loads(mode: str) -> None:
    """All 65,536 sets of meters, at prices that make any of them the dearest of its group."""
    checked = 0
    for size in range(len(METERS) + 1):
        for chosen in combinations(METERS, size):
            for order in (chosen, chosen[::-1]):
                prices = {m: str(1 + 7 * i) for i, m in enumerate(order)}
                if build(mode, prices, None) is None:
                    break  # the prices and the tier do not decide what loads
                for tier in TIERS:
                    entry = build(mode, prices, tier)
                    assert entry is not None
                    assert next(uncovered(mode, entry), None) is None
                    checked += 1
    assert checked


@pytest.mark.parametrize("mode", MODES)
def test_m25_an_entry_that_bills_output_never_loads_without_a_ceiling(mode: str) -> None:
    for base in BASES[mode]:
        for meter in METERS:
            entry = build(mode, dict.fromkeys((*base, meter), "1"), None, limit=None)
            if entry is not None:
                assert not any(GROUP[m] == "output" for m in priced(entry)), meter


@pytest.mark.parametrize("mode", MODES)
def test_m25_a_zero_price_is_a_price(mode: str) -> None:
    """A meter refused at any price, or that needs a ceiling, is treated alike at price "0"."""
    for base in BASES[mode]:
        for meter in METERS:
            for limit in (LIMIT, None):
                loads = [
                    build(mode, dict.fromkeys(base, "1") | {meter: price}, None, limit=limit)
                    is not None
                    for price in ("0", "1")
                ]
                assert loads[0] == loads[1], (base, meter, limit)


@pytest.mark.parametrize("meter", [m for m in METERS if GROUP.get(m) in ("text", "output")])
def test_m25_speech_is_never_priced_per_character_and_per_token(meter: str) -> None:
    # A speech answer carries no usage, so such a call would be booked by its characters alone.
    assert build("speech", {"per_1k_characters": "1", meter: "1"}, None) is None
