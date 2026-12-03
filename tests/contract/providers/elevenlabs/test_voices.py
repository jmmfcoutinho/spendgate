"""Only listed voices, each held and booked at its credit multiplier (M-47, ADR-0054).

A Voice Library voice can cost a multiple of the standard rate per character. Measured on one
account (2026-12-02), 37 characters on `eleven_flash_v2_5`: a voice at the standard rate answered
`character-cost: 7` and was billed 0.0014 USD; a voice with its own rate answered 16 and was billed
0.00315 USD, 2.25 times as much. The header counts credits, not characters.
"""

import logging
from dataclasses import replace
from decimal import Decimal

import pytest

from spendgate.core.cost import Usage, actual_cost
from spendgate.core.errors import ErrorCode
from spendgate.providers.elevenlabs import ElevenLabs
from spendgate.providers.port import Json, Untranslatable
from tests.contract.providers.elevenlabs.helpers import (
    NOW_MS,
    VOICE,
    adapter,
    audio,
    catalog,
    deployment,
    request,
)

TEXT = "Testing one two three, a short check."  # 37 characters
DEAR = "dEaRvOiCe2x25rAtE000"
RATES = {VOICE: Decimal(1), DEAR: Decimal("2.25")}
STANDARD_BILL_NANO = 1_400_000
DEAR_BILL_NANO = 3_150_000


def said(voice: str = DEAR) -> dict[str, Json]:
    return {"input": TEXT, "voice": voice}


def booked_nano(usage: Usage | None) -> int:
    assert usage is not None
    return actual_cost(catalog().lookup("elevenlabs", "eleven_flash_v2_5", NOW_MS), usage).nano


@pytest.mark.parametrize("eleven", [adapter({VOICE: Decimal(1)}), ElevenLabs()])
def test_m47_a_voice_that_is_not_listed_is_refused(eleven: ElevenLabs) -> None:
    """Listed: the voices of `elevenlabs.voices`. Without the list, every voice is refused."""
    refusal = eleven.validate(request(said()))
    assert refusal is not None
    assert (refusal.code, refusal.param) == (ErrorCode.INVALID_REQUEST, "voice")
    assert DEAR not in refusal.message
    for build in (eleven.render, lambda r: eleven.translate(r, deployment())):
        with pytest.raises(Untranslatable):
            build(request(said()))


def test_m47_translate_refuses_an_unlisted_voice_also_with_the_rendered_body() -> None:
    """The pipeline renders before the hold and gives `translate` those bytes: the voice is checked
    there too, not only by `render`."""
    rendered = replace(request(said()), wire=adapter(RATES).render(request(said())).wire)
    assert (
        adapter(RATES)
        .translate(rendered, deployment())
        .url.endswith(f"/v1/text-to-speech/{DEAR}?output_format=mp3_44100_128")
    )
    with pytest.raises(Untranslatable):
        adapter({VOICE: Decimal(1)}).translate(rendered, deployment())


@pytest.mark.parametrize(
    ("voice", "characters"), [(VOICE, 37), (DEAR, 84)], ids=["standard", "dear"]
)
def test_m47_the_rendering_names_the_characters_times_the_multiplier_rounded_up(
    voice: str, characters: int
) -> None:
    assert adapter(RATES).render(request(said(voice))).characters == characters


@pytest.mark.parametrize(
    ("voice", "credits", "bill"),
    [(VOICE, "7", STANDARD_BILL_NANO), (DEAR, "16", DEAR_BILL_NANO)],
    ids=["standard", "dear"],
)
def test_m47_a_listed_voice_is_booked_at_least_its_measured_bill(
    voice: str, credits: str, bill: int
) -> None:
    usage = adapter(RATES).usage(request(said(voice)), audio({"character-cost": credits}))
    held = adapter(RATES).render(request(said(voice))).characters
    assert usage == Usage(characters=held)  # booked as held: the header does not lower it
    assert booked_nano(usage) >= bill


@pytest.mark.parametrize("header", [None, "", "junk", "0", "3"])
def test_m47_a_missing_or_lower_header_books_the_held_characters(header: str | None) -> None:
    headers = None if header is None else {"character-cost": header}
    usage = adapter(RATES).usage(request(said()), audio(headers))
    assert usage == Usage(characters=84)


def test_m47_a_header_above_the_booking_raises_it_and_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Credits above the booked characters: the voice costs more than its listed multiplier."""
    with caplog.at_level(logging.WARNING, logger="spendgate.providers"):
        usage = adapter(RATES).usage(request(said()), audio({"character-cost": "90"}))
    assert usage == Usage(characters=90)
    (line,) = [r.getMessage() for r in caplog.records]
    assert "90 credits" in line and "84 characters" in line and DEAR in line
    assert TEXT not in line


def test_m47_usage_for_a_voice_that_is_not_listed_is_unreadable() -> None:
    """Never reached after `validate`; were it, the call would be charged its full hold."""
    usage = adapter({VOICE: Decimal(1)}).usage(request(said()), audio({"character-cost": "7"}))
    assert usage is None
