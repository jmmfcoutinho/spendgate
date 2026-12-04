"""An ElevenLabs 401 opens the shared breaker only when its code is about our credential (T-PRV-01).

ElevenLabs may answer 401 for what one caller sent: its help page "API - Error Code 400 or 401"
lists `voice_not_found`, `max_character_limit_exceeded` and `quota_exceeded` beside
`invalid_api_key`, without saying which of the two statuses they have. If one is a 401, counting it
let one key refuse the deployment to every other key.
"""

import json
from pathlib import Path

import pytest

from spendgate.pipeline import routing
from spendgate.pipeline.departure import Departure
from spendgate.pipeline.model import Sender
from spendgate.pipeline.transport import MAX_RESPONSE_BYTES, exchange
from spendgate.providers.elevenlabs import ElevenLabs
from spendgate.providers.port import UpstreamError, UpstreamRequest, UpstreamResponse
from tests.fakes import Script
from tests.integration.harness import Stack, async_test
from tests.integration.test_rejected_calls_cost import VOICE_ID, stack
from tests.integration.uploads import second_key

BREAKER_TRIPS = 5  # `routing.min_requests`

# What a caller's own text or voice can bring about, or may: no code, or one we do not know.
CALLERS = [
    "voice_not_found",
    "max_character_limit_exceeded",
    "quota_exceeded",
    "insufficient_credits",
    "text_too_long",
    "voice_access_denied",
    "insufficient_permissions",
    "subscription_required",
    "detected_unusual_activity",
    "unauthorized",
    "sign_in_required",
    "forbidden",
    "feature_not_available",
    "model_access_denied",
    "model_not_found",
    "a_code_nobody_has_seen",
]
OURS = [
    "invalid_api_key",
    "missing_api_key",
    "invalid_authorization_header",
    "missing_permissions",
]


def refused(status: int, detail: object) -> Script:
    return Script(status=status, body=json.dumps({"detail": detail}).encode())


async def speak(s: Stack, key: str) -> int:
    body: dict[str, object] = {"model": "voice", "input": "hello", "voice": VOICE_ID}
    return (await s.post("/v1/audio/speech", body, key=key)).status_code


async def after_refusals(s: Stack, answer: Script) -> int:
    """The status another key gets once one key has drawn `answer` enough times to trip it."""
    victim = await second_key(s)
    for _ in range(BREAKER_TRIPS):
        s.fake.enqueue(answer)
        assert await speak(s, s.secret) in (400, 502)
    return await speak(s, victim)


@pytest.mark.parametrize("code", CALLERS)
@async_test
async def test_t_prv_01_an_elevenlabs_401_one_key_can_cause_does_not_refuse_another_keys_calls(
    tmp_path: Path, code: str
) -> None:
    async with stack(tmp_path) as s:
        assert await after_refusals(s, refused(401, {"code": code, "status": code})) == 200


@pytest.mark.parametrize(
    "detail", ["text", None, {}, {"message": "x"}, {"type": "authentication_error"}, [{"msg": "x"}]]
)
@async_test
async def test_t_prv_01_an_elevenlabs_401_without_a_code_does_not_open_the_breaker(
    tmp_path: Path, detail: object
) -> None:
    async with stack(tmp_path) as s:
        assert await after_refusals(s, refused(401, detail)) == 200


@pytest.mark.parametrize("code", OURS)
@pytest.mark.parametrize("field", ["code", "status"])
@async_test
async def test_t_prv_01_an_elevenlabs_credential_that_is_wrong_still_opens_the_breaker(
    tmp_path: Path, code: str, field: str
) -> None:
    async with stack(tmp_path) as s:
        assert await after_refusals(s, refused(401, {field: code})) == 503


@async_test
async def test_t_prv_01_a_wrong_elevenlabs_key_as_the_live_api_answers_it_opens_the_breaker(
    tmp_path: Path,
) -> None:
    """Seen 2026-12-04 (request id left out): the generic code, the reason in the legacy status."""
    detail = {
        "type": "authentication_error",
        "code": "unauthorized",
        "message": "Invalid API key",
        "status": "invalid_api_key",
    }
    async with stack(tmp_path) as s:
        assert await after_refusals(s, refused(401, detail)) == 503


@pytest.mark.parametrize("status", [408, 500, 503])
@async_test
async def test_t_prv_01_an_elevenlabs_failure_still_opens_the_breaker(
    tmp_path: Path, status: int
) -> None:
    async with stack(tmp_path) as s:
        assert await after_refusals(s, refused(status, {"code": "voice_not_found"})) == 503


def _unread(monkeypatch: pytest.MonkeyPatch, how: str) -> list[bool]:
    """While the switch is on, the answer's code is never read: its body is over the cap, or the
    adapter raised on it. The caller turns it off for the other key's call."""
    on = [True]
    if how == "too large":
        real = exchange

        async def capped(
            sender: Sender, up: UpstreamRequest, departure: Departure | None = None
        ) -> UpstreamResponse:
            return await real(sender, up, departure, 8 if on[0] else MAX_RESPONSE_BYTES)

        monkeypatch.setattr(routing, "exchange", capped)
    else:
        real_error = ElevenLabs.error

        def raises(self: ElevenLabs, response: UpstreamResponse) -> UpstreamError:
            if on[0]:
                raise RuntimeError("an adapter bug")
            return real_error(self, response)

        monkeypatch.setattr(ElevenLabs, "error", raises)
    return on


@pytest.mark.parametrize("how", ["too large", "adapter raised"])
@pytest.mark.parametrize(("status", "victim"), [(401, 200), (500, 503)])
@async_test
async def test_t_prv_01_an_elevenlabs_401_whose_code_was_not_read_does_not_open_the_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, status: int, victim: int
) -> None:
    """A 500 still does: the status alone says it would fail for everyone."""
    unread = _unread(monkeypatch, how)
    async with stack(tmp_path) as s:
        other = await second_key(s)
        for _ in range(BREAKER_TRIPS):
            s.fake.enqueue(refused(status, {"code": "invalid_api_key"}))
            assert await speak(s, s.secret) >= 500
        unread[0] = False
        assert await speak(s, other) == victim
