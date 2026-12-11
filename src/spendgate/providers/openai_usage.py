"""OpenAI response side, shared with Azure OpenAI: usage readers, stream collector, errors.

Usage is normalised to `core.cost.Usage`: text counters keep their cached and reasoning subsets,
audio tokens move to the separate audio counters so nothing is billed twice. Anything that does
not parse cleanly is "no usage" (None), which the pipeline settles as the full hold.

Each endpoint accepts only its own usage shape, so a chat answer cannot pass for a free
transcription. The input and output counters are required (embeddings have no output): a missing
one is unreadable, never 0, or a call that produced output would book as free. The detail
counters are optional, since most answers have no cached, reasoning or audio part, but a present
one must be a count. A transcription's input is audio but for what its answer calls text: audio
costs more, and which tokens are audio is not for us to guess (M-40). Cache writes are the largest
count any field the answer has for them gives, wherever a LiteLLM proxy puts them (M-50), and its
split by lifetime is read where LiteLLM gives it (M-54).

Chat and Responses usage carries the service tier the answer names (M-46): a plain answer's, the
usage chunk's (every chat chunk that names one must name the same), or the terminal Responses
event's.
The earlier Responses events repeat what the request asked for (`auto`), not what served it.
"""

import math
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal

from spendgate.core.cost import Usage
from spendgate.core.errors import ErrorCode
from spendgate.core.service_tiers import STANDARD, UNKNOWN, UNNAMED
from spendgate.providers import billing
from spendgate.providers import openai_shapes as shapes
from spendgate.providers.final_usage import FinalUsage
from spendgate.providers.port import (
    INT64_MAX,
    Json,
    SseEvent,
    UpstreamError,
    UpstreamResponse,
    load_json,
    retry_after_seconds,
)
from spendgate.providers.sse import says_nothing
from spendgate.providers.write_split import FIVE_MINUTES, NO_SPLIT, ONE_HOUR, iterated

_CONTEXT_CODES = frozenset({"context_length_exceeded", "string_above_max_length"})
# `error.code` values that say our key or configured model is wrong whatever was sent, so the
# breaker counts them (ADR-0033, with the sources). Both were seen live: a wrong key, and a model
# name that does not exist or was retired; the model name is the deployment's, never the caller's.
# A 403 or 404 without one answered one request: a model sent to an endpoint it is not served on
# ("You are not allowed to generate embeddings from this model", "This model is only supported in
# v1/responses") carries `code: null`.
DEPLOYMENT_FAULTS = frozenset({"invalid_api_key", "model_not_found"})
# Free by our reading (ADR-0044), as before, but not counted by the breaker: no OpenAI page or
# recorded answer shows the code (the guide documents the 403 without one).
FREE_CODES = DEPLOYMENT_FAULTS | {"unsupported_country_region_territory"}
_MAX_MESSAGE = 500


def _count(
    obj: Mapping[str, Json], key: str, *, required: bool = False, null_is_zero: bool = False
) -> int:
    """A counter: absent is 0 only when optional; a present key must be a count.

    `null_is_zero` is only for a counter that can lower the cost (cached reads): reading its null
    as 0 bills those tokens at the full input price, which over-charges. A null counter that can
    raise the cost (audio, cache writes, reasoning) or a required one stays unreadable.
    """
    if key not in obj and not required:
        return 0
    value = obj.get(key)
    if value is None and null_is_zero and not required:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= INT64_MAX:
        raise ValueError(key)
    return value


def _details(usage: Mapping[str, Json], *keys: str) -> Mapping[str, Json]:
    """The first details object; null is "no details", any other non-object is unreadable."""
    for key in keys:
        value = usage.get(key)
        if isinstance(value, Mapping):
            return value
        if value is not None:
            raise ValueError(key)
    return {}


_INPUT_DETAILS = ("prompt_tokens_details", "input_tokens_details", "input_token_details")
# Where an answer may count cache writes (M-50, ADR-0060): OpenAI's name, and the one a LiteLLM
# proxy gives for an Anthropic model (1.95.0 and later send both, 1.80.0 to 1.94.0 only the second;
# read in its source), each with its split by lifetime.
_WRITES = ("cache_write_tokens", "cache_creation_tokens")
_WRITE_SPLITS = ("cache_write_tokens_details", "cache_creation_token_details")


def _writes(u: Mapping[str, Json], inp: Mapping[str, Json]) -> tuple[int, int]:
    """Cache writes, the largest count any field gives, and how many of them may be outside the
    input total: those only the top-level `cache_creation_input_tokens` names.

    LiteLLM before 1.80.0 names writes only there; 1.72.0 and 1.76.0 leave them out of
    `prompt_tokens`, 1.60.0 counts them in it (read in its source). Taking them as outside books
    the second too high by their input price, never the first too low.
    """
    named = max(_count(inp, key) for key in _WRITES)
    for key in _WRITE_SPLITS:
        split = _details(inp, key)
        named = max(named, sum(_count(split, k) for k in split if k.endswith("_tokens")))
    top = _count(u, "cache_creation_input_tokens")
    return max(named, top), max(top - named, 0)


def _by_lifetime(u: Mapping[str, Json], inp: Mapping[str, Json]) -> tuple[int, int]:
    """The 5-minute and 1-hour writes in LiteLLM's `cache_creation_token_details` (M-54; read in
    its source, `types/utils.py`). `_writes` counts at least their sum. A count there that is no
    count makes the usage unreadable, as for every write counter (M-50). A usage that reports
    `iterations` has no split (`write_split`): LiteLLM may have filled in its 5-minute count."""
    split = _details(inp, "cache_creation_token_details")
    counts = _count(split, FIVE_MINUTES), _count(split, ONE_HOUR)
    return NO_SPLIT if iterated(u) else counts


def _text_usage(
    u: Mapping[str, Json], in_key: str, out_key: str | None, *, audio: bool = False
) -> Usage:
    """Chat (`prompt_tokens`/`completion_tokens`) and Responses (`input_tokens`/...) usage.

    `audio`: the input is audio, so what the usage does not call text is audio (`_spoken`).
    """
    inp = _details(u, *_INPUT_DETAILS)
    out = _details(u, "completion_tokens_details", "output_tokens_details")
    written, outside = _writes(u, inp)
    five, hour = _by_lifetime(u, inp)
    total = _count(u, in_key, required=True) + outside
    cached = _count(inp, "cached_tokens", null_is_zero=True)
    if not audio and "cache_creation_input_tokens" in u and "text_tokens" in inp:
        # LiteLLM's answer for an Anthropic model: its `text_tokens` is the plain input, beside the
        # reads and writes (read in its source). OpenAI's own `text_tokens` overlaps its cached
        # tokens, and OpenAI sends no top-level writes, so it is not read so (M-50).
        total = max(total, _count(inp, "text_tokens", null_is_zero=True) + cached + written)
    audio_in = _spoken(inp, total) if audio else _count(inp, "audio_tokens")
    audio_out = _count(out, "audio_tokens")
    return Usage(
        input_tokens=max(total - audio_in, 0),
        output_tokens=max((_count(u, out_key, required=True) if out_key else 0) - audio_out, 0),
        # Cached tokens are counted over text and audio together. Those that may be audio get no
        # discount, so that what is booked is never below the bill, however they were split (M-41).
        cached_input_tokens=max(cached - audio_in, 0),
        cache_write_tokens=written,
        cache_write_5m_tokens=five,
        cache_write_1h_tokens=hour,
        reasoning_tokens=_count(out, "reasoning_tokens"),
        audio_input_tokens=audio_in,
        audio_output_tokens=audio_out,
    )


def _unsplit(details: Mapping[str, Json]) -> bool:
    """No audio tokens, for an answer about a clip: the split is missing or cannot be right."""
    return not details.get("audio_tokens")


def _spoken(details: Mapping[str, Json], total: int) -> int:
    """A transcription's audio tokens: all its input when unsplit, else all that is not text."""
    if _unsplit(details):
        return total
    audio = _count(details, "audio_tokens")
    return max(audio, total - _count(details, "text_tokens", null_is_zero=True))


def unsplit(response: UpstreamResponse) -> bool:
    """Whether a token-billed transcription does not say how much of its input was audio (M-40)."""
    body = load_json(response.body)
    usage = body.get("usage") if isinstance(body, Mapping) else None
    if not isinstance(usage, Mapping) or not usage.get("input_tokens"):
        return False
    if usage.get("type") == "duration":
        return False  # billed by seconds (`_duration`): its token counters are not read
    try:
        return _unsplit(_details(usage, *_INPUT_DETAILS))
    except ValueError:
        return True


def _duration(u: Mapping[str, Json]) -> Usage:
    seconds = u.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, int | float):
        raise ValueError("seconds")
    if not math.isfinite(seconds) or not 0 <= seconds <= INT64_MAX:
        raise ValueError("seconds")
    return Usage(audio_seconds=Decimal(str(seconds)))


# Input and output counter names per endpoint (embeddings have no output). Transcription billed
# by tokens uses the Responses names; billed by duration it has its own shape (`_duration`).
_TOKEN_KEYS: Mapping[str, tuple[str, str | None]] = {
    shapes.CHAT: ("prompt_tokens", "completion_tokens"),
    shapes.RESPONSES: ("input_tokens", "output_tokens"),
    shapes.TRANSCRIPTIONS: ("input_tokens", "output_tokens"),
    shapes.EMBEDDINGS: ("prompt_tokens", None),
}


def _by_endpoint(u: Mapping[str, Json], endpoint: str) -> Usage | None:
    transcription = endpoint == shapes.TRANSCRIPTIONS
    if transcription and u.get("type") == "duration":
        return _duration(u)
    if "type" in u and not (transcription and u["type"] == "tokens"):
        return None  # only transcription usage is typed: this is not this endpoint's usage
    if (keys := _TOKEN_KEYS.get(endpoint)) is None:
        return None
    in_key, out_key = keys
    if endpoint == shapes.EMBEDDINGS and in_key not in u:
        in_key = "input_tokens"  # embeddings usage is spelled either way
    return _text_usage(u, in_key, out_key, audio=transcription)


def parse_usage(value: Json, endpoint: str) -> Usage | None:
    """Read the usage object of an `endpoint` answer; any other shape is unreadable (None)."""
    if not isinstance(value, Mapping):
        return None
    try:
        return _by_endpoint(value, endpoint)
    except ValueError:
        return None


def usage_of(response: UpstreamResponse, endpoint: str) -> Usage | None:
    """Usage of a non-streamed answer. Speech is audio bytes, so it has none (None)."""
    body = load_json(response.body)
    if not isinstance(body, Mapping):
        return None
    return tiered(parse_usage(body.get("usage"), endpoint), body, endpoint)


# Endpoints whose answers name the service tier that served them (M-46).
_TIERED = frozenset({shapes.CHAT, shapes.RESPONSES})


def reported_tier(holder: Mapping[str, Json]) -> str:
    """The tier an answer object names: `UNNAMED` when it has none (no field, null or ""),
    `UNKNOWN` when it is not a string."""
    tier = holder.get("service_tier")
    if tier is None or tier == UNNAMED:
        return UNNAMED
    return tier if isinstance(tier, str) else UNKNOWN


def tiered(usage: Usage | None, holder: Mapping[str, Json], endpoint: str) -> Usage | None:
    """`usage` with the tier `holder` names, on an endpoint whose answers name one."""
    if usage is None or endpoint not in _TIERED:
        return usage
    return replace(usage, service_tier=reported_tier(holder))


# Responses events that end the answer; only their `response.usage` is the final usage.
_TERMINAL_EVENTS = frozenset({"response.completed", "response.incomplete", "response.failed"})
# Echoes that name no dearer tier: `auto` (the request named none) and `default`, which the
# gateway sends on OpenAI's own hosts; an answer that names none there is priced by its own rule.
_ASKED_NONE = frozenset({"auto", STANDARD})


class OpenAIStreamUsage:
    """Keeps final usage only: chat's usage-only chunk, or a terminal Responses event.

    A compatible upstream may also put running totals on content chunks (or on
    `response.in_progress`); those are partial, so a stream cut after one must still be charged
    the full hold (M-13) and they are ignored here. A final usage object that does not parse, one
    that a later one lowers, or one the answer goes on after, is doubtful (`FinalUsage`, M-39).
    """

    def __init__(self, endpoint: str) -> None:
        self._endpoint = endpoint
        self._final = FinalUsage()
        self._tiers: set[str] = set()  # every tier the stream named where it says what served it
        self._asked: str | None = None  # a tier a Responses stream's early events echo
        self.failed = False  # an error event, or `response.failed`

    def feed(self, event: SseEvent) -> None:
        obj = load_json(event.data)  # malformed events simply carry nothing
        self.failed = self.failed or billing.failed_event(event.event, obj)
        if not isinstance(obj, Mapping):
            if not says_nothing(event):
                self._final.goes_on()
            return
        holder = _final_holder(obj)
        # A chat chunk or a terminal Responses event; the earlier Responses events carry the
        # request's echo inside `response`, never at the top. One that names none says nothing.
        named = reported_tier(obj if holder is None else holder)
        if named != UNNAMED:
            self._tiers.add(named)
        elif isinstance(echo := obj.get("response"), Mapping):
            asked = echo.get("service_tier")
            if isinstance(asked, str) and asked not in _ASKED_NONE:
                self._asked = asked
        if holder is None:
            if _continues(obj):
                self._final.goes_on()
            else:  # a chunk without `choices`
                self._final.aside(self._read(obj.get("usage"), obj))
        elif (raw := holder.get("usage")) is not None:
            self._final.take(self._read(raw, holder))

    def _read(self, raw: Json, holder: Mapping[str, Json]) -> Usage | None:
        return tiered(parse_usage(raw, self._endpoint), holder, self._endpoint)

    @property
    def doubtful(self) -> bool:
        return self._final.doubtful

    def tier(self) -> str | None:
        """What the stream named: the tier its chunks named (`UNKNOWN` for two), else a tier other
        than `auto` or `default` that a Responses stream's early events echo (the request's, as
        the deployment set it); None when it named none."""
        if self._tiers:
            return next(iter(self._tiers)) if len(self._tiers) == 1 else UNKNOWN
        return self._asked

    def result(self) -> Usage | None:
        """The final usage at the tier the stream named, wherever it named it, as `tier` says for a
        cut stream: a Responses stream whose last event names none takes its echo.

        Its cache writes are unsplit (M-54, ADR-0064): LiteLLM 1.113.2 rebuilds a stream's final
        usage without `iterations` (read in its source), so a split it filled in from them cannot
        be told from one the backend reported.
        """
        usage = self._final.result()
        if usage is not None:
            usage = replace(usage, cache_write_5m_tokens=0, cache_write_1h_tokens=0)
        named = self.tier()
        if usage is None or usage.service_tier is None or named is None:
            return usage
        return replace(usage, service_tier=named)


def _final_holder(obj: Mapping[str, Json]) -> Mapping[str, Json] | None:
    """The object whose `usage` is final in this event, or None for a mid-stream event."""
    response = obj.get("response")
    if isinstance(response, Mapping):
        return response if obj.get("type") in _TERMINAL_EVENTS else None
    return obj if obj.get("choices") == [] else None


def _continues(obj: Mapping[str, Json]) -> bool:
    """A chat chunk with choices, or any non-terminal Responses event: the answer is not over."""
    choices = obj.get("choices")
    return bool(choices) if isinstance(choices, list) else isinstance(obj.get("type"), str)


def is_usage_only_chunk(event: SseEvent) -> bool:
    """The final chat chunk that carries usage and no choices."""
    obj = load_json(event.data)
    return isinstance(obj, Mapping) and obj.get("choices") == [] and bool(obj.get("usage"))


# --- errors --------------------------------------------------------------------------------------


def map_error(
    response: UpstreamResponse, faults: frozenset[str] = DEPLOYMENT_FAULTS
) -> UpstreamError:
    """Core error for an OpenAI error answer (protocol.md section 4.2, rule 1).

    An `error.code` in `faults` marks a deployment fault (Azure passes its own codes as well).
    """
    status = response.status
    err = error_object(response)
    code, text, param = err.get("code"), err.get("message"), err.get("param")
    message = text[:_MAX_MESSAGE] if isinstance(text, str) else ""
    provider_code = code if isinstance(code, str) else ""
    mapped = _code_for(status, provider_code)
    retry = retry_after_seconds(response.headers) if status == 429 else None  # noqa: PLR2004
    del param  # provider param names are not ours; the pipeline reports its own
    return UpstreamError(mapped, True, status, retry, message, provider_code in faults)


def _code_for(status: int, provider_code: str) -> ErrorCode:
    if status == 429:  # noqa: PLR2004
        # Out of quota is a billing problem on our key, not throttling (rule 1).
        quota = provider_code in {"insufficient_quota", "billing_hard_limit_reached"}
        return ErrorCode.UPSTREAM_UNAVAILABLE if quota else ErrorCode.UPSTREAM_THROTTLED
    if provider_code in _CONTEXT_CODES or status == 413:  # noqa: PLR2004
        return ErrorCode.REQUEST_TOO_LARGE
    if status in (400, 409, 422):
        return ErrorCode.INVALID_REQUEST
    # 401/403/404 mean our key, model or deployment is wrong; 408 and 5xx are the provider's.
    return ErrorCode.UPSTREAM_UNAVAILABLE


# Codes that name a fault of the request itself. That they are sent only before generation is our
# reading: no page says so, and none says otherwise.
_INPUT_CODES = _CONTEXT_CODES | {
    "unsupported_parameter",
    "unsupported_value",
    "unknown_parameter",
    "missing_required_parameter",
    "invalid_type",
    "invalid_value",
}


def may_have_output(response: UpstreamResponse) -> bool:
    """Whether the model may have written something before OpenAI or Azure sent this error.

    Read 2026-11-30 and 2026-12-01 (ADR-0044 has the quotes): OpenAI blocks requests by classifiers
    "that are run as model outputs are generated", and stops one with a 403 even mid-stream. A 400
    can follow the output too: "Could not finish the message because max_tokens or model output
    limit was reached", of which Microsoft's staff say "the service can sometimes fail mid
    generation and return a generic token limit style error". So an error is a rejected input only
    when it can be read and says what it rejects (and `billing` finds no word of an answer in it).
    """
    error = error_object(response)
    code, kind, message = (_text(error.get(key)) for key in ("code", "type", "message"))
    if not (code or kind or message):
        return True  # no error we can read: never cheaper than one we can
    status = str(response.status)
    if kind not in ("", "invalid_request_error") or code not in {"", status, *_INPUT_CODES}:
        return True
    if status == "400":
        return code not in _INPUT_CODES and not _text(error.get("param"))
    return status == "403" and code != ""  # a refusal nobody explains


def _text(value: Json) -> str:
    return value.strip() if isinstance(value, str) else ""


def error_object(response: UpstreamResponse) -> Mapping[str, Json]:
    """The `error` object of an answer; empty when there is none."""
    body = load_json(response.body)
    error = body.get("error") if isinstance(body, Mapping) else None
    return error if isinstance(error, Mapping) else {}


def error_code(response: UpstreamResponse) -> str:
    """The answer's `error.code`; empty when there is none or it is not text."""
    code = error_object(response).get("code")
    return code if isinstance(code, str) else ""
