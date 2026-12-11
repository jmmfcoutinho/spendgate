"""Anthropic adapter: native `/v1/messages`, plain and streamed, and count_tokens (protocol.md 2.7).

`validate()` is pure and runs in the pipeline before routing; it checks the body against an
allowlist and the version and beta headers against the constructor's `AnthropicConfig`
(`anthropic_request`).
`translate()` runs per routed candidate and checks the headers again.
Anthropic counts `input_tokens` apart from cache reads and writes; core `Usage` wants cached and
cache-write tokens as subsets of `input_tokens`, so the adapter adds them back.
"""

from collections.abc import Mapping
from functools import partial
from http import HTTPStatus

from spendgate.core.cost import Usage
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.outcomes import Least
from spendgate.core.sent import Sent
from spendgate.providers import billing
from spendgate.providers.anthropic_request import (
    BETA_HEADER,
    COUNT_PATH,
    CURRENT_VERSION,
    PATH,
    VERSION_HEADER,
    AnthropicConfig,
    betas_of,
    check_body,
    check_count,
    forwarded,
    version_of,
)
from spendgate.providers.cache_control import check_one_hour
from spendgate.providers.port import (
    AuthMode,
    CleanRequest,
    Deployment,
    Json,
    SseEvent,
    SseLimits,
    StreamRelay,
    Untranslatable,
    UpstreamError,
    UpstreamRequest,
    UpstreamResponse,
    count_of,
    held_ceiling,
    load_json,
    never_raises_error,
    never_raises_least,
    never_raises_response,
    never_raises_usage,
    retry_after_seconds,
    wire_json,
    with_field,
)
from spendgate.providers.sse import SseRelay, says_nothing
from spendgate.providers.write_split import NO_SPLIT, SplitSeen, iterated, ttl_split

# Re-exported: callers name the adapter module, not where its request checks live.
__all__ = ["COUNT_PATH", "CURRENT_VERSION", "PATH", "AnthropicConfig", "AnthropicProvider"]
_THROTTLED = frozenset({429, 529})
_UNAVAILABLE_4XX = frozenset(
    {401, 402, 403, 404}
)  # our key, billing or model config, not the caller
# `error.type` values that fail for every caller, so the breaker counts them (ADR-0033, with the
# sources; both seen live): a bad key, and a missing or retired model (the URL is ours and the body
# names no other resource: only base64 images are accepted).
# `permission_error` is left out: it can answer one request's feature, not our whole deployment.
_DEPLOYMENT_FAULTS = frozenset({"authentication_error", "not_found_error"})
_CACHE_KEYS = ("cache_creation_input_tokens", "cache_read_input_tokens")
_ENDPOINTS = frozenset({PATH, COUNT_PATH})
# How the deployment's credential is sent: Anthropic's API reads `x-api-key`; a compatible proxy
# (LiteLLM) may want a bearer token instead (ADR-0062). Never both.
_AUTH_HEADERS = {
    AuthMode.API_KEY: "x-api-key",  # pragma: allowlist secret
    AuthMode.BEARER_TOKEN: "authorization",
}


def _count(obj: Mapping[str, Json], key: str) -> int | None:
    return count_of(obj.get(key))


def _normalise(inp: int, output: int, write: int, read: int, split: tuple[int, int]) -> Usage:
    return Usage(
        input_tokens=inp + write + read,
        output_tokens=output,
        cached_input_tokens=read,
        cache_write_tokens=write,
        cache_write_5m_tokens=split[0],
        cache_write_1h_tokens=split[1],
    )


def _usage_obj(value: Json) -> Mapping[str, Json] | None:
    return value if isinstance(value, Mapping) else None


_CONTENT = frozenset({"content_block_start", "content_block_delta"})


def _stop_reason(data: Mapping[str, Json]) -> bool:
    """Whether a `message_delta` says why the answer ended: the model writes no more."""
    delta = data.get("delta")
    reason = delta.get("stop_reason") if isinstance(delta, Mapping) else None
    return isinstance(reason, str) and bool(reason)


class _Collector:
    """`message_start` carries input and cache usage; `message_delta` the cumulative output.

    A stream has "one or more `message_delta` events", so the output count is final once a delta
    has given the stop reason and no content came after it. Until then, or when a count falls or
    cannot be read, the usage is doubtful: it counts only above the hold (M-39). Each count is kept
    at the most it was, which is the last one of a stream whose counts are cumulative.
    """

    def __init__(self) -> None:
        self._fields: dict[str, int] = {}
        self._stopped = False  # a stop reason arrived, and no content since
        self._output_seen = False  # an output count arrived, and no content since
        self._broken = False
        self._split = SplitSeen()  # `cache_creation`, by lifetime (M-54)
        self.failed = False  # an `error` event, at any point of the stream

    def feed(self, event: SseEvent) -> None:
        data = load_json(event.data)
        self.failed = self.failed or billing.failed_event(event.event, data)
        if says_nothing(event):
            return
        body = _usage_obj(data) or {}
        kinds = {event.event, body.get("type")}  # each event is named, and its data says the same
        if not body or kinds & _CONTENT:
            self._stopped = self._output_seen = False
        if not kinds & {"message_start", "message_delta"}:
            return
        self._broken = self._broken or len(kinds - {None}) > 1 or event.event is None or not body
        source = _usage_obj(body.get("message")) if "message_start" in kinds else body
        self._stopped = self._stopped or _stop_reason(body)
        usage = source.get("usage") if source else None
        if isinstance(usage, Mapping):
            self._read(usage, "message_delta" in kinds)
        self._broken = self._broken or not isinstance(usage, Mapping | None)

    def _read(self, usage: Mapping[str, Json], delta: bool) -> None:
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
            if key in usage:
                self._take(usage, key)
        self._split.take(usage)
        if delta:
            self._output_seen = self._take(usage, "output_tokens") or self._output_seen

    def _take(self, usage: Mapping[str, Json], key: str) -> bool:
        count = _count(usage, key)
        if count is None or count < self._fields.get(key, 0):
            self._broken = True  # garbled or falling numbers
            return False
        self._fields[key] = count
        return True

    @property
    def doubtful(self) -> bool:
        return self._broken or not (self._stopped and self._output_seen)

    def result(self) -> Usage | None:
        f = self._fields
        if "input_tokens" not in f or "output_tokens" not in f:
            return None
        written, read = f.get("cache_creation_input_tokens", 0), f.get("cache_read_input_tokens", 0)
        split = self._split.result(written)
        return _normalise(f["input_tokens"], f["output_tokens"], written, read, split)


def _error_fields(body: bytes) -> tuple[str, str]:
    """(`error.type`, `error.message`) of an error body; empty strings when absent."""
    data = load_json(body)
    error = data.get("error") if isinstance(data, Mapping) else None
    error = error if isinstance(error, Mapping) else {}
    kind, message = error.get("type"), error.get("message")
    return (
        kind if isinstance(kind, str) else "",
        message[:500] if isinstance(message, str) else "",
    )


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, config: AnthropicConfig | None = None) -> None:
        self._config = config or AnthropicConfig()

    def validate(self, req: CleanRequest) -> Refusal | None:
        """Check a `/v1/messages` or count_tokens request against the allowlist; header names match
        any case."""
        try:
            if req.endpoint not in _ENDPOINTS:
                raise Untranslatable("endpoint is not an Anthropic endpoint", "endpoint")
            version = version_of(req.headers, self._config)
            betas_of(req.headers, self._config)
            if req.endpoint == COUNT_PATH:
                check_count(req.body)
            else:
                check_body(req.body, version)
            check_one_hour(req)
        except Untranslatable as refused:
            return refused.refusal
        return None

    def render(self, req: CleanRequest) -> Sent:
        # Rebuilt from the allowlist, never copied: any other ceiling spelling is dropped and
        # `max_tokens` is the ceiling the hold was sized with, not a client value (M-15).
        body = forwarded(req.body, req.endpoint)
        if req.endpoint != COUNT_PATH:  # a count has no output, so no ceiling
            body["max_tokens"] = held_ceiling(req, "max_tokens")
        return Sent(body, partial(wire_json, body))

    async def prepare(self, deployment: Deployment) -> None:
        """A static API key or bearer token: nothing to refresh."""

    def translate(self, req: CleanRequest, deployment: Deployment) -> UpstreamRequest:
        header = _AUTH_HEADERS.get(deployment.auth)
        if deployment.provider != self.name or header is None:
            raise ValueError("deployment is not an Anthropic api_key or bearer_token deployment")
        if not deployment.credential:
            raise ValueError("deployment has no credential")  # fail closed before any contact
        bearer = deployment.auth is AuthMode.BEARER_TOKEN
        headers = {
            "content-type": "application/json",
            header: f"Bearer {deployment.credential}" if bearer else deployment.credential,
            VERSION_HEADER: version_of(req.headers, self._config),
        }
        if beta := betas_of(req.headers, self._config):
            headers[BETA_HEADER] = beta
        path = COUNT_PATH if req.endpoint == COUNT_PATH else PATH  # never the client's query
        wire = req.wire or self.render(req).wire
        return UpstreamRequest(
            method="POST",
            url=deployment.base_url.rstrip("/") + path,  # base from config, path fixed
            headers=headers,
            body=with_field(wire, "model", deployment.model),
            stream=req.stream,
        )

    @never_raises_response
    def response(self, req: CleanRequest, resp: UpstreamResponse) -> UpstreamResponse:
        return resp  # already the client's shape

    def relay(self, req: CleanRequest, limits: SseLimits = SseLimits()) -> StreamRelay:  # noqa: B008
        return SseRelay(_Collector(), limits)

    @never_raises_usage
    def usage(self, req: CleanRequest, response: UpstreamResponse) -> Usage | None:
        data = load_json(response.body)
        usage = _usage_obj(data.get("usage")) if isinstance(data, Mapping) else None
        if usage is None:
            return None
        # A cache count that is present but garbled makes the usage unreadable (full hold); a
        # garbled split by lifetime only makes every write unsplit (M-54).
        cache = [_count(usage, k) if k in usage else 0 for k in _CACHE_KEYS]
        base = (_count(usage, "input_tokens"), _count(usage, "output_tokens"))
        if None in cache or None in base:
            return None
        written = cache[0] or 0
        split = NO_SPLIT if iterated(usage) else ttl_split(usage.get("cache_creation"), written)
        return _normalise(base[0] or 0, base[1] or 0, written, cache[1] or 0, split)

    @never_raises_error
    def error(self, response: UpstreamResponse) -> UpstreamError:
        status = response.status
        if status in _THROTTLED:
            code = ErrorCode.UPSTREAM_THROTTLED
        elif status >= 500 or status in _UNAVAILABLE_4XX:  # noqa: PLR2004
            code = ErrorCode.UPSTREAM_UNAVAILABLE
        else:
            code = ErrorCode.INVALID_REQUEST
        kind, message = _error_fields(response.body)
        return UpstreamError(
            code,
            status=status,
            retry_after_seconds=retry_after_seconds(response.headers),
            message=message,
            deployment_fault=kind in _DEPLOYMENT_FAULTS,
        )

    @never_raises_least
    def least(self, req: CleanRequest, deployment: Deployment, response: UpstreamResponse) -> Least:
        """Anthropic's own API bills no error answer.

        Help center, "How do I pay for my Claude API usage?" (support.claude.com/en/articles/
        8977456, 2026-11-17): "You're billed only for successful API calls and completed tasks.
        Failed requests aren't charged." Stop reasons page (platform.claude.com/docs/en/
        build-with-claude/handling-stop-reasons): "Errors (failed requests): HTTP status codes 4xx
        or 5xx". Against it, the OpenTelemetry page says a span's token counts are those "your
        organization is billed for, even when the request fails". The
        help center charges a request whose client went away, so a 499 is the hold. A refusal is a
        200 and reports its usage. Another host (a proxy, another cloud's Claude) made no such
        promise.
        """
        if response.status < HTTPStatus.BAD_REQUEST:
            return billing.answered(response)
        own = billing.at_host(deployment.base_url, *billing.ANTHROPIC)
        return billing.rejected(response, self.error(response), own=own, output=True, free=True)
