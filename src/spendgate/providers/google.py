"""Google adapter: Gemini API (API key) and Vertex AI (service account or ADC): chat, and image
generation on the Gemini API only (`google_images`, ADR-0066).

One adapter, two auth strategies, one wire shape. `render()` rebuilds a Gemini body from validated
OpenAI chat fields (`google_request`, refusing what it cannot carry, never dropping silently);
`response()` and `relay()` map answers back (`google_shapes`, `google_stream`).
"""

import json
import re
import time
from collections.abc import Callable
from functools import partial
from http import HTTPStatus

from spendgate.core.cost import Usage
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.outcomes import Least
from spendgate.core.sent import Sent
from spendgate.providers import billing
from spendgate.providers import google_images as images
from spendgate.providers.google_credentials import (
    Credentials,
    VertexTokens,
    application_default,
    service_account,
)
from spendgate.providers.google_request import JSON_FIELDS, STRUCTURED, chat_to_gemini
from spendgate.providers.google_shapes import (
    as_list,
    as_text,
    completion,
    dig,
    has_billed_output,
    has_thinking,
    load,
    read_usage,
)
from spendgate.providers.google_stream import ChatStream, GoogleRelay
from spendgate.providers.port import (
    AuthMode,
    CleanRequest,
    Deployment,
    SseLimits,
    StreamRelay,
    Untranslatable,
    UpstreamError,
    UpstreamRequest,
    UpstreamResponse,
    held_ceiling,
    never_raises_error,
    never_raises_least,
    never_raises_response,
    never_raises_usage,
    retry_after_seconds,
    wire_json,
)
from spendgate.providers.sse import asked_for_usage

CHAT = "/v1/chat/completions"
_SAFE = re.compile(r"[A-Za-z0-9._-]+")  # config values that land in the URL path
# Statuses that mean our own credentials, project or model name are wrong, not the caller's request.
_OPERATOR_FAULTS = frozenset(
    {"UNAUTHENTICATED", "PERMISSION_DENIED", "NOT_FOUND", "FAILED_PRECONDITION"}
)
# Our key, billing or model config, not the caller (protocol.md 4.2 rule 1): a Gemini API account
# out of prepaid credit answers 402 RESOURCE_EXHAUSTED, whatever the status name says.
_OPERATOR_STATUSES = frozenset({401, 402, 403, 404})
# `ErrorInfo.reason` values that say our key, token, identity, project or billing is wrong, whatever
# was sent, so the breaker counts them (ADR-0033, with the sources): googleapis
# google/api/error_reason.proto, and the Gemini API's verification page for the last one. Any other
# reason can answer a single request (RATE_LIMIT_EXCEEDED, SECURITY_POLICY_VIOLATED), or is unknown.
_FAULT_REASONS = frozenset(
    {
        "API_KEY_INVALID", "API_KEY_SERVICE_BLOCKED", "API_KEY_HTTP_REFERRER_BLOCKED",
        "API_KEY_IP_ADDRESS_BLOCKED", "API_KEY_ANDROID_APP_BLOCKED", "API_KEY_IOS_APP_BLOCKED",
        "SERVICE_DISABLED", "BILLING_DISABLED", "CONSUMER_SUSPENDED", "CONSUMER_INVALID",
        "GCP_SUSPENDED", "USER_PROJECT_DENIED", "RESOURCE_PROJECT_INVALID", "ACCOUNT_STATE_INVALID",
        "ACCESS_TOKEN_EXPIRED", "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "ACCESS_TOKEN_TYPE_UNSUPPORTED",
        "CREDENTIALS_MISSING", "IAM_PERMISSION_DENIED", "FREE_TIER_VERIFICATION_REQUIRED",
    }
)  # fmt: skip


class GoogleProvider:
    """Gemini API key or Vertex AI bearer auth. Credentials are injectable for tests."""

    name = "google"

    def __init__(
        self,
        credentials: Callable[[Deployment], Credentials] | None = None,
        *,
        ambient: Callable[[], Credentials] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._tokens = VertexTokens(
            credentials or service_account, ambient or application_default, clock
        )

    def validate(self, req: CleanRequest) -> Refusal | None:
        """Chat completions and images; field refusals come from `render`, after the ceiling."""
        if req.endpoint != CHAT and req.endpoint not in images.ENDPOINTS:
            return Refusal(
                ErrorCode.INVALID_REQUEST,
                "Google supports chat completions and images only.",
                "endpoint",
            )
        return None

    def render(self, req: CleanRequest) -> Sent:
        if req.endpoint in images.ENDPOINTS:  # the ceiling is sent as maxOutputTokens (M-56)
            images.check(req.endpoint, req.body, req.files)
            body = images.to_gemini(req.body, req.files, held_ceiling(req, "model"))
            return Sent(body, partial(wire_json, body), frozenset())
        gemini = chat_to_gemini(req.body, held_ceiling(req, "max_completion_tokens"))
        return Sent(gemini, partial(wire_json, gemini), JSON_FIELDS, STRUCTURED)

    async def prepare(self, deployment: Deployment) -> None:
        """Vertex: load and refresh the token (service account or ADC) in a worker thread."""
        if deployment.auth is AuthMode.BEARER_TOKEN:  # a Gemini API key never expires
            await self._tokens.prepare(deployment)

    def translate(self, req: CleanRequest, deployment: Deployment) -> UpstreamRequest:
        if (refusal := self.validate(req)) is not None:
            raise Untranslatable(refusal.message, refusal.param)
        if req.endpoint in images.ENDPOINTS and deployment.auth is not AuthMode.API_KEY:
            # Vertex AI image prices and limits were not read or measured (ADR-0066).
            raise Untranslatable("Gemini image models are served on the Gemini API only.", "model")
        body = req.wire or self.render(req).wire
        method = "streamGenerateContent" if req.stream else "generateContent"
        url, headers = self._target(deployment, method)
        if req.stream:
            url += "?alt=sse"  # SSE framing instead of a JSON array; the key stays in a header
        return UpstreamRequest("POST", url, headers, body, req.stream)

    def _target(self, d: Deployment, method: str) -> tuple[str, dict[str, str]]:
        if not _SAFE.fullmatch(d.model):
            raise ValueError("google model name must be a plain identifier")
        base, headers = d.base_url.rstrip("/"), {"content-type": "application/json"}
        if d.auth is AuthMode.API_KEY:
            if not d.credential:
                raise ValueError("google deployment has no API key")
            url = f"{base}/v1beta/models/{d.model}:{method}"
            return url, headers | {"x-goog-api-key": d.credential}
        if d.auth is not AuthMode.BEARER_TOKEN:
            raise ValueError(f"google does not support auth mode {d.auth.value}")
        creds = self._tokens.ready(d)
        if not d.region or not _SAFE.fullmatch(d.region) or not creds.project_id:
            raise ValueError("a Vertex deployment needs a region and a credential project")
        where = f"projects/{creds.project_id}/locations/{d.region}/publishers/google/models"
        return f"{base}/v1/{where}/{d.model}:{method}", headers | {
            "authorization": f"Bearer {creds.token}"
        }

    @never_raises_response
    def response(self, req: CleanRequest, resp: UpstreamResponse) -> UpstreamResponse:
        """A complete `generateContent` answer as an OpenAI `chat.completion`."""
        chunk = load(resp.body)
        if chunk is None:
            return UpstreamResponse(
                502, {}, b""
            )  # a 200 we cannot read: the pipeline charges the hold
        if req.endpoint in images.ENDPOINTS:
            body = images.answer(chunk, req.created, images.usage(chunk))
        else:
            body = completion(chunk, req.model, req.response_id, req.created)
        return UpstreamResponse(
            resp.status, {"content-type": "application/json"}, json.dumps(body).encode()
        )

    def relay(self, req: CleanRequest, limits: SseLimits = SseLimits()) -> StreamRelay:  # noqa: B008
        stream = ChatStream(
            req.model, req.response_id, req.created, include_usage=asked_for_usage(req.body)
        )
        return GoogleRelay(stream, limits)

    @never_raises_usage
    def usage(self, req: CleanRequest, response: UpstreamResponse) -> Usage | None:
        body = load(response.body)
        if body is None:
            return None
        if req.endpoint in images.ENDPOINTS:
            return images.usage(body)
        return read_usage(
            body.get("usageMetadata"),
            output_seen=has_billed_output(body),
            thinking_seen=has_thinking(body),
        )

    @never_raises_error
    def error(self, response: UpstreamResponse) -> UpstreamError:
        if response.status == HTTPStatus.UNAUTHORIZED:  # perhaps a revoked Vertex token
            self._tokens.rejected()
        err = dig(load(response.body), "error")
        status_name = as_text(dig(err, "status"))
        # A bad API key arrives as INVALID_ARGUMENT; it is our fault, not the caller's.
        reasons = tuple(as_text(dig(d, "reason")) for d in as_list(dig(err, "details")))
        if (
            response.status == HTTPStatus.TOO_MANY_REQUESTS
        ):  # RESOURCE_EXHAUSTED: nothing was processed
            code = ErrorCode.UPSTREAM_THROTTLED
        elif (
            response.status >= HTTPStatus.INTERNAL_SERVER_ERROR
            or response.status in _OPERATOR_STATUSES
            or status_name in _OPERATOR_FAULTS
            or any(r.startswith("API_KEY") for r in reasons)
        ):
            code = ErrorCode.UPSTREAM_UNAVAILABLE  # an outage, or our own credentials or billing
        else:
            code = ErrorCode.INVALID_REQUEST  # INVALID_ARGUMENT: the request itself was rejected
        text = as_text(dig(err, "message"))[:500]
        retry = retry_after_seconds(response.headers)
        fault = _deployment_fault(response.status, status_name, reasons)
        return UpstreamError(code, True, response.status, retry, text, fault)

    @never_raises_least
    def least(self, req: CleanRequest, deployment: Deployment, response: UpstreamResponse) -> Least:
        """Google bills no error answer of either API.

        Gemini API billing page (aistudio.google.com/docs/billing): "HTTP 4xx or 5xx error
        (request still counts against quota) | Not billed | Not billed" (input, output). Vertex AI
        pricing (cloud.google.com/vertex-ai/generative-ai/pricing): "You're charged only for
        requests that return a 200 response code." Read 2026-11-30; neither page is dated.
        """
        if response.status < HTTPStatus.BAD_REQUEST:
            return billing.answered(response)
        own = billing.at_google(deployment.base_url)
        return billing.rejected(response, self.error(response), own=own, output=True, free=True)


def _deployment_fault(status: int, status_name: str, reasons: tuple[str, ...]) -> bool:
    """Whether the answer fails for every caller, so the breaker counts it (ADR-0033).

    A reason in `_FAULT_REASONS` (a bad key arrives as a 400), a 402 (out of prepaid credit: "every
    API key linked to that billing account stops working"), a rejected token, or a missing model:
    the body names no other resource (media arrive inline).
    """
    if status == HTTPStatus.PAYMENT_REQUIRED or not _FAULT_REASONS.isdisjoint(reasons):
        return True
    return status_name in {"UNAUTHENTICATED", "NOT_FOUND"}
