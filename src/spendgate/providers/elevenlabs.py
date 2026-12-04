"""ElevenLabs adapter: OpenAI `/v1/audio/speech` over `POST /v1/text-to-speech/{voice_id}`.

Text-to-speech is billed by characters, at the voice's rate: a Voice Library voice may cost a
multiple of the standard rate per character. Only voices the operator lists are accepted, each with
its credit multiplier, and the hold and the charge are the input's characters times it, rounded up
(ADR-0054). The `character-cost` header counts credits, not characters; it can only raise the
charge. The URL is the configured base plus a fixed path and a listed voice id that matched a strict
pattern (SSRF, path tricks); the body is rebuilt from validated fields, never forwarded.
`language_code` is the one field beyond the OpenAI speech shape (ADR-0026); the shared allowlist
refuses it for the others.
"""

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from functools import partial
from http import HTTPStatus

from spendgate.core.cost import Usage
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.outcomes import Least
from spendgate.core.sent import Sent
from spendgate.providers import billing
from spendgate.providers import openai_shapes as openai
from spendgate.providers.port import (
    CleanRequest,
    Deployment,
    Json,
    SseLimits,
    StreamRelay,
    Untranslatable,
    UpstreamError,
    UpstreamRequest,
    UpstreamResponse,
    load_json,
    never_raises_error,
    never_raises_least,
    never_raises_response,
    never_raises_usage,
    retry_after_seconds,
    wire_json,
    with_field,
)

VOICE_ID = re.compile(
    r"[A-Za-z0-9]{10,40}"
)  # ElevenLabs ids are 20 alphanumerics; OpenAI names fail
COST_HEADER = "character-cost"
MIN_SPEED, MAX_SPEED = 0.7, 1.2  # ElevenLabs voice_settings.speed range
LANGUAGE_CODE = re.compile(r"[a-z]{2}")  # ISO 639-1; a model that cannot use it ignores it
_MAX_MESSAGE = 200
_log = logging.getLogger("spendgate.providers")
_QUOTA_CODES = frozenset({"quota_exceeded", "insufficient_credits", "payment_required"})
_VOICE_CODES = frozenset({"voice_not_found", "invalid_uid", "voice_not_fine_tuned"})
# The caller's voice ID or text. No page documents any of these on a 401: the errors page
# (elevenlabs.io/docs/eleven-api/resources/errors, read 2026-12-01) lists them as
# `validation_error`, "The request contains invalid parameter values", with HTTP status 400, each
# about the request itself. A 401 with one of them is charged as on any other status (ADR-0048).
# Anything else on a 401, no code included, stays free: `voice_not_found` (the help page sends the
# reader to their own voices, which are the gateway account's), `max_character_limit_exceeded`
# (given for accounts that are not signed in) and `voice_access_denied` (an `authorization_error`)
# may each be ours.
_CALLERS = frozenset(
    {"invalid_voice_id", "text_too_long", "text_too_short", "empty_text", "invalid_text"}
)
# What the breaker counts, whatever the status (ADR-0033, ADR-0048): our key is wrong or missing, or
# lacks a permission.
# - elevenlabs.io/docs/eleven-api/resources/errors (read 2026-12-01), `authentication_error`: "The
#   provided API key is invalid", "No API key was provided in the request", "The Authorization
#   header format is invalid".
# - `missing_permissions` is our reading, as it was: that page has no such code, and the only page
#   that names it (changelog of 2026-11-17, "Voice design permission") is about text-to-voice paths
#   we do not call. We take it to be about the key on text-to-speech too. ElevenLabs' own CLI
#   (github.com/elevenlabs/cli, onboard/auth.rs) reads a 401 or 403 with `detail.status`
#   `missing_permissions` as a valid key without a permission.
# Not counted, although each may be ours: a voice, a length or a quota (help page "API - Error Code
# 400 or 401"), `unauthorized` ("Authentication is required to access this resource"),
# `sign_in_required`, `insufficient_permissions` ("the required permissions for this action"), as
# those can be about the voice the caller names, and every code we do not know.
_KEY_CODES = frozenset(
    {"invalid_api_key", "missing_api_key", "invalid_authorization_header", "missing_permissions"}
)
# The live API answers a wrong key with `code` `unauthorized` and the reason only in the legacy
# `status` (`invalid_api_key`, seen 2026-12-04), so behind this generic code `status` is read too.
_GENERIC_CODE = "unauthorized"

# Our key, its permissions or its empty balance, from elevenlabs.io/docs/eleven-api/resources/errors
# (2026-11-25) and the help page "API - Error Code 400 or 401", whose `quota_exceeded` is "You have
# insufficient quota to complete the request". None says whether credits are taken; that nothing ran
# is our reading. Charge only (M-28).
_OURS = _KEY_CODES | _QUOTA_CODES | {"insufficient_permissions"}


@dataclass(frozen=True, slots=True)
class ElevenLabsConfig:
    """The voices callers may name, each with its credit multiplier (at least 1). Empty: none."""

    voices: Mapping[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Format:
    output: str  # ElevenLabs output_format
    content_type: str


# OpenAI response_format -> ElevenLabs output_format. aac and flac have no ElevenLabs equivalent;
# wav and pcm use 24 kHz, which needs no paid tier (44.1 kHz does) and is OpenAI's pcm rate.
FORMATS = {
    "mp3": _Format("mp3_44100_128", "audio/mpeg"),
    "opus": _Format("opus_48000_64", "audio/opus"),
    "wav": _Format("wav_24000", "audio/wav"),
    "pcm": _Format("pcm_24000", "audio/pcm"),
}


def _format(body: Mapping[str, Json]) -> _Format:
    name = body.get("response_format", "mp3")
    found = FORMATS.get(name) if isinstance(name, str) else None
    if found is None:
        raise Untranslatable("response_format is not available from ElevenLabs", "response_format")
    return found


def _language(body: Mapping[str, Json]) -> str | None:
    """The ISO 639-1 `language_code` to forward; None when absent or null (ElevenLabs infers it)."""
    code = body.get("language_code")
    if code is None:
        return None
    if not isinstance(code, str) or not LANGUAGE_CODE.fullmatch(code):
        raise Untranslatable("language_code must be an ISO 639-1 code", "language_code")
    return code


@dataclass(frozen=True, slots=True)
class _Checked:
    format: _Format
    voice: str
    text: str
    characters: int  # what ElevenLabs bills: the text's characters times the voice's multiplier


def _billed(text: str, multiplier: Decimal) -> int:
    return int((len(text) * multiplier).to_integral_value(ROUND_CEILING))


def _check(req: CleanRequest, voices: Mapping[str, Decimal]) -> _Checked:
    """The request ElevenLabs can serve with a listed voice, else `Untranslatable`."""
    if req.endpoint != openai.SPEECH:
        raise Untranslatable("endpoint is not served by elevenlabs", "endpoint")
    if req.stream:
        raise Untranslatable("speech does not stream", "stream")
    _language(req.body)
    shared = {k: v for k, v in req.body.items() if k != "language_code"}  # ours, checked above
    openai.check(req.endpoint, shared, req.files)  # the shared allowlist and input length
    if "instructions" in req.body:
        raise Untranslatable("instructions are not supported by ElevenLabs", "instructions")
    speed = req.body.get("speed")
    if speed is not None and (
        isinstance(speed, bool)
        or not isinstance(speed, int | float)
        or not MIN_SPEED <= speed <= MAX_SPEED
    ):
        raise Untranslatable(f"speed must be {MIN_SPEED} to {MAX_SPEED} for ElevenLabs", "speed")
    voice, text = req.body.get("voice"), req.body.get("input")
    if not isinstance(voice, str) or not VOICE_ID.fullmatch(voice):
        raise Untranslatable("voice must be an ElevenLabs voice id", "voice")
    if not isinstance(text, str) or not text.strip():
        raise Untranslatable("input must contain text", "input")
    multiplier = voices.get(voice)
    if multiplier is None:  # its rate is unknown, so no hold can be sized for it
        raise Untranslatable("voice is not one this gateway lists for ElevenLabs", "voice")
    return _Checked(_format(req.body), voice, text, _billed(text, multiplier))


def _header(headers: Mapping[str, str], name: str) -> str | None:
    return next((v for k, v in headers.items() if k.lower() == name), None)


class ElevenLabs:
    name = "elevenlabs"

    def __init__(self, config: ElevenLabsConfig | None = None) -> None:
        self._voices = (config or ElevenLabsConfig()).voices

    def validate(self, req: CleanRequest) -> Refusal | None:
        try:
            _check(req, self._voices)
        except Untranslatable as refused:
            return refused.refusal
        return None

    def render(self, req: CleanRequest) -> Sent:
        checked = _check(req, self._voices)
        payload: dict[str, Json] = {"text": checked.text}
        speed = req.body.get("speed")
        if speed is not None:
            payload["voice_settings"] = {"speed": speed}
        if (language := _language(req.body)) is not None:
            payload["language_code"] = language
        # Billed by the characters of `text` alone, at the voice's rate (M-47).
        return Sent(req.body, partial(wire_json, payload), characters=checked.characters)

    async def prepare(self, deployment: Deployment) -> None:
        """A static API key: nothing to refresh."""

    def translate(self, req: CleanRequest, deployment: Deployment) -> UpstreamRequest:
        """Raises `Untranslatable` for a request ElevenLabs cannot carry."""
        checked = _check(req, self._voices)
        if not deployment.credential:
            raise ValueError("the deployment has no credential")  # misconfiguration, fail closed
        base = deployment.base_url.rstrip("/").removesuffix("/v1")
        url = f"{base}/v1/text-to-speech/{checked.voice}?output_format={checked.format.output}"
        headers = {
            "xi-api-key": deployment.credential,
            "Content-Type": "application/json",
            "Accept": checked.format.content_type,
        }
        body = with_field(req.wire or self.render(req).wire, "model_id", deployment.model)
        return UpstreamRequest("POST", url, headers, body)

    @never_raises_response
    def response(self, req: CleanRequest, resp: UpstreamResponse) -> UpstreamResponse:
        """Raw audio bytes with the requested format's content type (the OpenAI speech shape)."""
        if not HTTPStatus.OK <= resp.status < HTTPStatus.MULTIPLE_CHOICES:
            return resp
        if not resp.body:
            return UpstreamResponse(502, {}, b"")  # a 2xx without audio is unreadable
        return UpstreamResponse(
            resp.status, {"Content-Type": _format(req.body).content_type}, resp.body
        )

    def relay(self, req: CleanRequest, limits: SseLimits = SseLimits()) -> StreamRelay:  # noqa: B008
        raise Untranslatable("speech does not stream", "stream")

    @never_raises_usage
    def usage(self, req: CleanRequest, response: UpstreamResponse) -> Usage | None:
        """Billed characters: the input's times the voice's multiplier, as held (M-47).

        `character-cost` counts credits. A standard-rate character costs at most one credit, so a
        count above the characters booked shows a voice dearer than its listed multiplier: it is
        booked instead (an overrun past the hold) and logged. A lower count says nothing.
        """
        if not HTTPStatus.OK <= response.status < HTTPStatus.MULTIPLE_CHOICES:
            return None
        text, voice = req.body.get("input"), req.body.get("voice")
        multiplier = self._voices.get(voice) if isinstance(voice, str) else None
        if not isinstance(text, str) or multiplier is None:
            return None
        billed = _billed(text, multiplier)
        reported = _reported_characters(_header(response.headers, COST_HEADER))
        if reported > billed:
            _log.warning(
                "elevenlabs reported %d credits for a call booked at %d characters: voice %s "
                "may cost more than the multiplier elevenlabs.voices lists for it",
                reported,
                billed,
                voice,
            )
        return Usage(characters=max(billed, reported))

    @never_raises_error
    def error(self, response: UpstreamResponse) -> UpstreamError:
        return _map_error(response)

    @never_raises_least
    def least(self, req: CleanRequest, deployment: Deployment, response: UpstreamResponse) -> Least:
        """ElevenLabs does not say whether a rejected generation costs credits, so only our own
        key or balance (`_OURS`) and a 401 that is not about the caller's text or voice ID
        (`_CALLERS`) are free. Anything else costs the whole hold, which is the input part: speech
        is billed by the characters sent ("per 1,000 characters for Text to Speech",
        elevenlabs.io/pricing/api), so the audio it may have made adds nothing."""
        if response.status < HTTPStatus.BAD_REQUEST:
            return Least.NOTHING  # audio bytes: nothing to read
        code = _detail(response.body)[0]
        if code in _CALLERS:
            return Least.HOLD
        own = billing.at_host(deployment.base_url, *billing.ELEVENLABS)
        return billing.rejected(
            response, self.error(response), own=own, output=True, ours=code in _OURS
        )


_MAX_DIGITS = 15  # keeps the count far below int64


def _reported_characters(raw: str | None) -> int:
    """ElevenLabs' billed credits; 0 (the booked characters stand) unless plain ASCII digits."""
    text = (raw or "").strip()
    return int(text) if text.isascii() and text.isdigit() and len(text) <= _MAX_DIGITS else 0


def _detail(body: bytes) -> tuple[str, str]:
    """(code, message) from `{"detail": {"code", "message"}}`; empty strings when absent.

    `code` first: `status` is "a legacy field that is no longer used, instead use the `code`
    property" (errors page, read 2026-12-01). It is what an answer without a code still has.
    """
    data = load_json(body)
    detail = data.get("detail") if isinstance(data, Mapping) else None
    if not isinstance(detail, Mapping):
        return "", ""
    found = (detail.get(k) for k in ("code", "status", "type"))
    code = next((value for value in found if isinstance(value, str) and value), "")
    message = detail.get("message")
    return code, message[:_MAX_MESSAGE] if isinstance(message, str) else ""


def _map_error(resp: UpstreamResponse) -> UpstreamError:
    """Core error for an ElevenLabs failure (protocol.md section 4.2, rule 1)."""
    status = resp.status
    code, message = _detail(resp.body)
    if code in _QUOTA_CODES:  # our account is out of credits: ours to fix, whatever the status
        mapped = ErrorCode.UPSTREAM_UNAVAILABLE
    elif status == HTTPStatus.TOO_MANY_REQUESTS:
        mapped = ErrorCode.UPSTREAM_THROTTLED
    elif status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE:
        mapped = ErrorCode.REQUEST_TOO_LARGE
    elif (
        status in (HTTPStatus.BAD_REQUEST, HTTPStatus.UNPROCESSABLE_ENTITY) or code in _VOICE_CODES
    ):
        mapped = ErrorCode.INVALID_REQUEST
    else:  # 401/402/403 are our key or plan; 5xx and the rest are the provider's
        mapped = ErrorCode.UPSTREAM_UNAVAILABLE
    retry = retry_after_seconds(resp.headers) if status == HTTPStatus.TOO_MANY_REQUESTS else None
    legacy = _legacy_status(resp.body) if code == _GENERIC_CODE else ""
    fault = code in _KEY_CODES or legacy in _KEY_CODES
    return UpstreamError(mapped, True, status, retry, message, fault, by_code_only=True)


def _legacy_status(body: bytes) -> str:
    """`detail.status`, the field the errors page calls legacy; empty when absent or not text."""
    data = load_json(body)
    detail = data.get("detail") if isinstance(data, Mapping) else None
    found = detail.get("status") if isinstance(detail, Mapping) else None
    return found if isinstance(found, str) else ""
