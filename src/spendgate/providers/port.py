"""The provider contract every adapter implements, plus the small shared types it needs.

Pure data and protocols: no I/O, no HTTP client. The pipeline owns sending; an adapter validates,
readies its credentials, translates, converts answers back, relays streams, reads usage and maps
errors. The pipeline never branches on `Provider.name` and calls nothing but this protocol.

`translate` is synchronous by contract, so the one blocking step an adapter may need (a token
refresh) lives in the async `prepare`, which the pipeline awaits just before each `translate`.
"""

import email.utils
import functools
import json
import math
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from spendgate.core.cost import Usage, counters
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.json_bytes import compact_json
from spendgate.core.outcomes import Attempt, Least, Outcome, not_processed, outcome_for_status
from spendgate.core.sent import SENT_SLACK_BYTES, Sent

# Parsed JSON. A recursive alias keeps `Any` out of request and response bodies.
type Json = bool | int | float | str | list[Json] | Mapping[str, Json] | None


# What hostile provider input can raise: deep nesting, bad bytes or numbers, wrong shapes.
UNREADABLE = (RecursionError, ValueError, OverflowError, ArithmeticError, TypeError)

INT64_MAX = 2**63 - 1  # the ledger stores counters as int64: a larger one is not a usage figure
_DELTA = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_MAX_RETRY_SECONDS = 86_400  # a longer hint is junk or an attack; the cap keeps it harmless


def load_json(raw: str | bytes) -> Json:
    """Parse JSON from a provider; None when unreadable, whatever the reason. Never raises."""
    try:
        return json.loads(raw)  # type: ignore[no-any-return]
    except UNREADABLE:  # includes undecodable bytes and RecursionError from deep nesting
        return None


def count_of(value: Json) -> int | None:
    """A usage counter: a non-negative int that fits int64, else None (unreadable)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= INT64_MAX:
        return None
    return value


def bounded(usage: Usage | None) -> Usage | None:
    """`usage`, or None when any counter (or a sum an adapter built) does not fit int64."""
    if usage is None:
        return None
    for name in counters(usage):
        value = getattr(usage, name)
        if isinstance(value, Decimal):
            if not value.is_finite() or value > INT64_MAX:
                return None
        elif value > INT64_MAX:
            return None
    return usage


def _header(headers: Mapping[str, str], name: str) -> str | None:
    return next((v for k, v in headers.items() if k.lower() == name), None)


def retry_after_seconds(headers: Mapping[str, str]) -> int | None:
    """`Retry-After` as whole seconds (rounded up, capped at a day); None for anything else.

    Delta-seconds only (a decimal fraction is rounded up). An HTTP-date needs the clock, so it is
    None here and the pipeline reads it with `retry_after_date_ms` against its injected clock. A
    sign, a non-ASCII digit (`isdigit` accepts "²", `int` rejects it) or other garbage is also
    None here; the pipeline then sees the header present but unreadable (`has_retry_after`) and
    cools for its full `cooldown_seconds`. Never raises.
    """
    raw = _header(headers, "retry-after")
    if raw is None:
        return None
    text = raw.strip()
    if _DELTA.fullmatch(text) is None:  # ASCII only: `isdigit` would accept "²" and `int` raise
        return None
    whole, _, fraction = text.partition(".")
    if len(whole) > len(str(_MAX_RETRY_SECONDS)):  # also keeps `int` clear of its digit limit
        return _MAX_RETRY_SECONDS
    seconds = int(whole) + (1 if fraction.strip("0") else 0)  # round up: never retry early
    return min(seconds, _MAX_RETRY_SECONDS)


def has_retry_after(headers: Mapping[str, str]) -> bool:
    """Whether the answer carries any retry hint header, readable or not."""
    return any(k.lower() in {"retry-after", "retry-after-ms"} for k in headers)


def retry_after_date_ms(headers: Mapping[str, str]) -> int | None:
    """An HTTP-date `Retry-After` (RFC 9110 10.2.3) as epoch milliseconds; None otherwise.

    Any of the three date forms `email.utils` reads; a zone-less date is taken as UTC (the RFC
    requires GMT). Never raises.
    """
    raw = _header(headers, "retry-after")
    if raw is None or _DELTA.fullmatch(raw.strip()) is not None:
        return None
    try:
        when = email.utils.parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    try:
        return int(when.timestamp() * 1000)
    except (OverflowError, OSError, ValueError):
        return None


def retry_after_ms_seconds(headers: Mapping[str, str]) -> int | None:
    """Azure's `retry-after-ms` in whole seconds, rounded up (never early); never raises."""
    raw = _header(headers, "retry-after-ms")
    if raw is None:
        return None
    try:
        millis = float(raw)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(millis) or millis < 0:
        return None
    return min(math.ceil(millis / 1000), _MAX_RETRY_SECONDS)


class AuthMode(StrEnum):
    """How the gateway authenticates to the provider (credentials never leave the gateway)."""

    API_KEY = "api_key"  # static key in a header  # pragma: allowlist secret
    # Entra ID or Google service-account token (Vertex).
    BEARER_TOKEN = "bearer_token"  # noqa: S105 - a mode name, not a secret  # pragma: allowlist secret
    SIGV4 = "sigv4"  # AWS request signing, credentials from the standard chain


@dataclass(frozen=True, slots=True)
class Deployment:
    """One routable target from config: a provider endpoint serving one model."""

    provider: str  # provider slug == adapter module name
    base_url: str  # from config, never from the client
    model: str  # the provider's model or deployment name
    auth: AuthMode = AuthMode.API_KEY
    region: str | None = None
    api_version: str | None = None  # Azure OpenAI query version; None for the v1 path
    credential: str = field(default="", repr=False)  # secret or token; kept out of reprs and logs
    ambient: bool = False  # no stored credential: the host's cloud identity (`adc`, `entra`)
    upstream: str = "direct"  # `litellm`: its answers' LiteLLM headers are read (ADR-0063)
    relay_headers: tuple[str, ...] = ()  # upstream headers copied onto the client's answer
    forward_count_tokens: bool = False  # count_tokens may reach a host other than Anthropic's


@dataclass(frozen=True, slots=True)
class CleanRequest:
    """A validated client request (allowlist already applied), before provider translation."""

    endpoint: str  # protocol path, e.g. "/v1/chat/completions"
    model: str  # gateway model name the client asked for
    body: Mapping[str, Json] = field(repr=False)  # user content; only allowlisted fields remain
    stream: bool = False
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)  # client headers
    files: Mapping[str, bytes] = field(default_factory=dict, repr=False)  # multipart parts
    # Set by the pipeline (request id, its clock) so converted answers are deterministic in tests;
    # only adapters that convert shapes read them (`response`, `relay`).
    response_id: str = ""
    created: int = 0  # Unix seconds
    # The output-token ceiling the hold was sized with (set by the pipeline from the estimate).
    # Adapters forward exactly this value in one field and drop the client's ceiling fields, so a
    # second, larger field can never reach the provider (M-15). None on endpoints without one.
    output_ceiling: int | None = None
    # `Provider.render(...).wire`, set by the pipeline before the hold: the bytes the hold was sized
    # on. `translate` sends these and adds only the model name and a deployment's fixed fields
    # (`service_tier` on OpenAI's own hosts, ADR-0053) within `max_sent_bytes` (M-42); empty for
    # direct callers.
    wire: bytes = field(default=b"", repr=False)
    # Set by the pipeline from the route's catalog entry: it prices cache writes, so a chat body may
    # mark blocks for caching (M-51, ADR-0061). False for direct callers: such marks are refused.
    cache_write_priced: bool = False
    # It prices 1-hour writes (`cache_write_1h_per_mtok`, or a cache write price of at least twice
    # its input price, what such a write is billed): only then may a mark ask for `ttl: 1h` (M-51,
    # M-54). False for direct callers.
    cache_write_one_hour: bool = False

    @property
    def max_sent_bytes(self) -> int:
        """The most `translate` may return for this request; the pipeline refuses anything larger
        before it is sent (M-42)."""
        return len(self.wire) + sum(map(len, self.files.values())) + SENT_SLACK_BYTES


@dataclass(frozen=True, slots=True)
class UpstreamRequest:
    """What the pipeline sends: plain parts, so adapters need no HTTP library."""

    method: str
    url: str
    headers: Mapping[str, str] = field(repr=False)  # carries provider credentials
    body: bytes = field(repr=False)  # may contain user content
    stream: bool = False


@dataclass(frozen=True, slots=True)
class UpstreamResponse:
    """A complete (non-streamed) provider answer, or the head plus body of an error.

    `path` is the URL path of the request it answers, without the query, when the transport knows
    it; empty otherwise. An adapter whose codes mean something else on another path reads it.
    """

    status: int
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)
    path: str = ""


@dataclass(frozen=True, slots=True)
class SseEvent:
    """One parsed event: named (`event:` line) or not, with its joined `data:` lines.

    Binary framings (Bedrock event-stream) are decoded by the adapter into the same shape, with
    the frame's event type as `event`.
    """

    event: str | None
    data: str


@dataclass(frozen=True, slots=True)
class SseLimits:
    """Stream limits (threat-model C-22), enforced by every `StreamRelay`.

    The defaults are placeholders: the docs name the limits but not the numbers, so 5.3 sets them
    and passes them to `Provider.relay`.
    """

    max_line_bytes: int = 1024 * 1024  # an event is one line: below the next limit, it replaces it
    max_event_bytes: int = 1024 * 1024
    max_events: int = 100_000
    max_stream_bytes: int = 64 * 1024 * 1024


# Providers whose 401 may answer one request (ADR-0048): their `UpstreamError` says `by_code_only`,
# and an unread body of theirs with a 401 says nothing to the breaker.
UNAUTHORIZED_BY_CODE_ONLY: frozenset[str] = frozenset({"elevenlabs"})


@dataclass(frozen=True, slots=True)
class UpstreamError:
    """A provider failure mapped to core terms.

    `sent` is False for failures before the request left (connect, DNS, TLS); `status` is the
    provider's HTTP status when one came back. Whether the attempt is free depends on the
    catalog's `free_statuses`, so it is a method, not a stored flag.

    `deployment_fault` is the adapter's reading of the provider's own error code: the answer says
    our credential, account or deployment is wrong (an invalid key, a missing deployment or
    model), so it would fail for every caller. Only then does a 403 or 404 count towards the
    deployment's circuit breaker; a 401 always does, a 403 or 404 without such a code is taken as
    an answer to this one request (ADR-0033). It never changes `code` or the charge.

    `by_code_only` says that this provider's 401 may answer one request too, so its 4xx counts
    towards the breaker by `deployment_fault` alone, a 401 included.
    """

    code: ErrorCode
    sent: bool = True
    status: int | None = None
    retry_after_seconds: int | None = None
    message: str = field(default="", repr=False)  # provider text; never shown to the client
    deployment_fault: bool = False
    by_code_only: bool = False

    def not_processed(self, free_statuses: Collection[int]) -> bool:
        return not_processed(Attempt(self.sent, self.status), free_statuses)

    def outcome(self, free_statuses: Collection[int]) -> Outcome:
        """Settlement outcome for an answered error; a never-sent failure is `unreachable`."""
        if not self.sent:
            return Outcome.UNREACHABLE
        if self.status is None:
            raise ValueError("a sent attempt without a status has no answered outcome")
        return outcome_for_status(self.status, free_statuses)


class Untranslatable(Exception):
    """A request the adapter cannot accept; the pipeline answers with `refusal` (invalid_request).

    Raised by `validate` helpers and by `translate`. The message names the field, never its value.
    """

    def __init__(self, message: str, param: str | None = None) -> None:
        super().__init__(message)
        self.refusal = Refusal(ErrorCode.INVALID_REQUEST, message, param)


def wire_json(value: Mapping[str, Json]) -> bytes:
    """The one encoder of request bodies: compact UTF-8, so text is sent at its own size.

    ASCII escapes would send up to 6 bytes for one the client wrote; only a lone surrogate, which
    UTF-8 cannot carry, keeps its escape. `NaN` and `Infinity` are not JSON: the caller's fault.
    """
    try:
        return compact_json(value, allow_nan=False)
    except ValueError:
        raise Untranslatable("The body holds a number that is not finite.") from None


def with_field(wire: bytes, name: str, value: str) -> bytes:
    """A non-empty rendered JSON object plus one field: the rest of the bytes are untouched."""
    return b"".join((memoryview(wire)[:-1], b",", wire_json({name: value})[1:]))


def held_ceiling(req: CleanRequest, param: str) -> int:
    """The ceiling to forward; a ceiling endpoint without one is refused, never sent unbounded."""
    ceiling = req.output_ceiling
    if isinstance(ceiling, bool) or not isinstance(ceiling, int) or ceiling <= 0:
        raise Untranslatable("An output token ceiling is required.", param)
    return ceiling


class StreamBroken(Exception):
    """The upstream stream is malformed (framing, CRC, JSON): settled as `stream_broken`."""


class StreamLimitExceeded(StreamBroken):
    """A `SseLimits` bound was crossed (threat-model C-22): also settled as `stream_broken`."""


class StreamRelay(Protocol):
    """One streamed request: upstream bytes in, client bytes out, usage on the side.

    Created per request by `Provider.relay`. Raises `StreamBroken` (or its subclass
    `StreamLimitExceeded`) on malformed or oversized input; `usage()` still answers afterwards.
    """

    def feed(self, chunk: bytes) -> bytes:
        """Bytes to send to the client for this upstream chunk (possibly empty)."""
        ...

    def close(self) -> bytes:
        """End of the upstream body: trailing bytes (e.g. `[DONE]`); rejects a half event."""
        ...

    def usage(self) -> Usage | None:
        """The answer's FINAL usage, normalised, or None (the pipeline then charges the hold).

        Final means end-of-stream usage (OpenAI's usage-only chunk or a terminal Responses event,
        Anthropic's `message_delta`, Bedrock's `metadata`, Gemini's totals sent with the finish
        reason). A running total from mid-stream is never returned: a stream cut, cancelled or
        stopped before its final usage arrived is charged the full hold (M-13).
        """
        ...

    def tier(self) -> str | None:
        """The service tier the stream has named so far, for a stream that ends without its final
        usage: its hold is then charged at that tier (M-46), never below the hold. None when the
        stream named none (the hold as is); `core.service_tiers.UNKNOWN` when what it named cannot
        be read or trusted (two different tiers, or one that is not a string)."""
        ...

    def least(self) -> Least:
        """`HOLD` once the stream carried an error event: the provider says the call failed, so
        the usage it reported may be short of what it bills and only raises the charge (M-28).
        `NOTHING` otherwise: `usage` alone decides."""
        ...


class Provider(Protocol):
    name: str  # provider slug, equal to the adapter module name

    def validate(self, req: CleanRequest) -> Refusal | None:
        """Pure endpoint, body, header and file checks, once before routing (one provider serves
        every candidate of a catalog id). Adapter configuration is given to the constructor."""
        ...

    def render(self, req: CleanRequest) -> Sent:
        """The upstream body in full but for the model name, before routing and the hold.

        Pure. The hold is sized on the result. `translate` sends its `wire` with the model name and
        what the deployment adds (`service_tier` on OpenAI's own hosts, ADR-0053), never more than
        `max_sent_bytes` (M-42, ADR-0049): what was not held is at most those few bytes of input.
        Raises `Untranslatable` for a request this provider cannot carry: refused before any limit
        or hold.
        """
        ...

    async def prepare(self, deployment: Deployment) -> None:
        """Ready the deployment's credentials before `translate`, without blocking the loop.

        A token refresh (Entra ID, google-auth, the AWS chain) is a blocking network call: an
        adapter that needs one runs it here in a worker thread, one refresh at a time per
        credential (`providers.refresh`), so `translate` then finds a cached token. Static-key
        adapters do nothing. A credential fault raises, as it would from `translate`: the
        pipeline answers internal_error and nothing is sent. `translate` then signs with what
        `prepare` readied and never refreshes on the loop; without a `prepare` (direct callers,
        tests) Bedrock and Vertex fetch inline, and the Azure adapters raise instead.
        """
        ...

    def translate(self, req: CleanRequest, deployment: Deployment) -> UpstreamRequest:
        """URL (config base plus a fixed path) and auth around `req.wire`, for one candidate.

        Without a `wire` (direct callers, tests) it renders first, and may raise `Untranslatable`.
        """
        ...

    def response(self, req: CleanRequest, resp: UpstreamResponse) -> UpstreamResponse:
        """A non-streamed answer in the client's shape: identity unless the adapter converts.

        Converting adapters take the id, time and model from `req` (`response_id`, `created`,
        `model`); an unreadable 2xx becomes a bodiless 502 and the pipeline charges the hold.
        """
        ...

    def relay(self, req: CleanRequest, limits: SseLimits = SseLimits()) -> StreamRelay:  # noqa: B008
        """A fresh relay for one streamed request, enforcing `limits` (frozen, shared default)."""
        ...

    def usage(self, req: CleanRequest, response: UpstreamResponse) -> Usage | None:
        """Usage of a non-streamed answer; None when absent or unreadable.

        Request-priced calls (OpenAI speech: characters) are read from `req`; others ignore it.
        """
        ...

    def error(self, response: UpstreamResponse) -> UpstreamError:
        """Map an error answer to a core error code."""
        ...

    def least(self, req: CleanRequest, deployment: Deployment, response: UpstreamResponse) -> Least:
        """The least a complete answer may cost, whatever usage it reports (M-28, ADR-0044).

        For an error answer, `HOLD` always for usage reported on it, a 408, 424, 499 or 5xx, a
        charged 429 or 529, and any host but the provider's own. Otherwise `NOTHING` where the
        provider documents that a failed request is not billed, or the answer says that our
        credential or deployment is wrong; `INPUT` for a plain rejection; and `HOLD` where the
        adapter cannot show that no output was made, or the answer speaks of an output or of a
        verdict, unless its provider documents it as not billed or it is a documented refusal of
        the prompt (`INPUT`). For a 2xx: `NOTHING`, unless the body says the call failed.
        """
        ...


# --- adapters never raise after a send ----------------------------------------------------------
# A raise from `usage`/`error`/`response` would lose the attempt and release the hold at cost 0.
# These make "unreadable" the answer instead: usage None (the hold stands), a mapped 5xx-like
# error, a bodiless 502.


def never_raises_usage[S](
    fn: Callable[[S, CleanRequest, UpstreamResponse], Usage | None],
) -> Callable[[S, CleanRequest, UpstreamResponse], Usage | None]:
    @functools.wraps(fn)
    def run(self: S, req: CleanRequest, resp: UpstreamResponse) -> Usage | None:
        try:
            return bounded(fn(self, req, resp))
        except UNREADABLE:
            return None

    return run


def never_raises_response[S](
    fn: Callable[[S, CleanRequest, UpstreamResponse], UpstreamResponse],
) -> Callable[[S, CleanRequest, UpstreamResponse], UpstreamResponse]:
    @functools.wraps(fn)
    def run(self: S, req: CleanRequest, resp: UpstreamResponse) -> UpstreamResponse:
        try:
            return fn(self, req, resp)
        except UNREADABLE:
            return UpstreamResponse(502, {}, b"")  # unreadable: the pipeline charges the hold

    return run


def never_raises_least[S](
    fn: Callable[[S, CleanRequest, Deployment, UpstreamResponse], Least],
) -> Callable[[S, CleanRequest, Deployment, UpstreamResponse], Least]:
    @functools.wraps(fn)
    def run(self: S, req: CleanRequest, deployment: Deployment, resp: UpstreamResponse) -> Least:
        try:
            return fn(self, req, deployment, resp)
        except UNREADABLE:
            return Least.HOLD  # nobody can say what it cost

    return run


def never_raises_error[S](
    fn: Callable[[S, UpstreamResponse], UpstreamError],
) -> Callable[[S, UpstreamResponse], UpstreamError]:
    @functools.wraps(fn)
    def run(self: S, resp: UpstreamResponse) -> UpstreamError:
        try:
            return fn(self, resp)
        except UNREADABLE:
            return UpstreamError(ErrorCode.UPSTREAM_UNAVAILABLE, True, resp.status)

    return run
