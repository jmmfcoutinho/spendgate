"""Through the gateway: an ElevenLabs voice is held and charged at its listed multiplier, and a
voice that is not listed never reaches a hold or ElevenLabs (M-47, ADR-0054).

The measured case (2026-12-02): 37 characters on `eleven_flash_v2_5`, listed at 0.04 USD per 1,000
characters; a Voice Library voice with its own rate answered `character-cost: 16` and was billed
0.00315 USD, 2.25 times what the same text cost with a voice at the standard rate.
"""

from pathlib import Path

import pytest

from spendgate.core.errors import ErrorCode
from tests.fakes import FakeUsage, Script
from tests.integration.harness import Stack, async_test, open_stack
from tests.integration.test_rejected_calls_cost import row_of

TEXT = "Testing one two three, a short check."  # 37 characters
DEAR = "dEaRvOiCe2x25rAtE000"
STANDARD = "21m00Tcm4TlvDq8ikWAM"
BILL_NANO = 3_150_000
HELD_NANO = 3_360_000  # ceil(37 x 2.25) = 84 characters at 0.04 USD per 1,000
MODELS = """\
models:
  voice:
    catalog_id: elevenlabs/flash-test
    deployments:
      - {provider: elevenlabs, base_url: "https://api.elevenlabs.io",
         credential: "env:OPENAI_KEY", model: eleven_flash_v2_5}
"""
FLASH = """\
  - id: elevenlabs/flash-test
    mode: speech
    currency: USD
    effective_from: "2026-11-01"
    source_url: https://example.test/pricing
    verified: true
    meters: {per_1k_characters: "0.04"}
"""
LISTED = f'{{"{STANDARD}": 1, "{DEAR}": "2.25"}}'


async def speak(s: Stack, voice: str, credits: int) -> int:
    s.fake.enqueue(Script(usage=FakeUsage(characters=credits)))
    body: dict[str, object] = {"model": "voice", "input": TEXT, "voice": voice}
    return (await s.post("/v1/audio/speech", body)).status_code


@async_test
async def test_t_prv_03_m47_a_listed_dear_voice_is_held_and_charged_at_least_its_bill(
    tmp_path: Path,
) -> None:
    async with open_stack(
        tmp_path, models=MODELS, catalog_override=FLASH, budget="0.01", voices=LISTED
    ) as s:
        assert await speak(s, DEAR, credits=16) == 200
        hold = s.observer.held[-1].hold.nano
        _, charged = await row_of(s)
        assert hold == charged == HELD_NANO >= BILL_NANO


@async_test
async def test_m47_a_budget_below_the_dear_voices_bill_refuses_it_before_upstream(
    tmp_path: Path,
) -> None:
    """The same text with the standard voice fits: the hold, not the text, decides."""
    async with open_stack(
        tmp_path, models=MODELS, catalog_override=FLASH, budget="0.002", voices=LISTED
    ) as s:
        assert await speak(s, DEAR, credits=16) == 402
        assert s.fake.calls == 0
        assert await speak(s, STANDARD, credits=7) == 200


@async_test
async def test_m47_credits_above_the_booking_are_charged_past_the_hold(tmp_path: Path) -> None:
    """A voice listed below its real rate: the header raises the charge, never the reverse."""
    async with open_stack(
        tmp_path, models=MODELS, catalog_override=FLASH, budget="1", voices=LISTED
    ) as s:
        assert await speak(s, DEAR, credits=200) == 200
        _, charged = await row_of(s)
        assert charged == 8_000_000 > s.observer.held[-1].hold.nano


@pytest.mark.parametrize(
    ("voices", "voice"),
    [(f'{{"{STANDARD}": 1}}', DEAR), ("{}", STANDARD)],
    ids=["unlisted", "no-list"],
)
@async_test
async def test_t_prv_03_m47_an_unlisted_voice_is_refused_before_any_hold_or_upstream_call(
    tmp_path: Path, voices: str, voice: str
) -> None:
    """With no list, even the voice every other test here may use is refused."""
    async with open_stack(
        tmp_path, models=MODELS, catalog_override=FLASH, budget="1", voices=voices
    ) as s:
        body: dict[str, object] = {"model": "voice", "input": TEXT, "voice": voice}
        r = await s.post("/v1/audio/speech", body)
        assert r.status_code == 400
        error = r.json()["error"]
        assert (error["code"], error["param"]) == (ErrorCode.INVALID_REQUEST.value, "voice")
        assert s.observer.held == [] and s.fake.calls == 0
        assert await s.totals() == (0, 0)
