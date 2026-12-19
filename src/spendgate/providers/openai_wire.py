"""The OpenAI wire half that `openai` and `azure_openai` share.

Both adapters carry the same bodies: the allowlist and forced fields of `openai_shapes`, the usage
readers and error mapping of `openai_usage`, and the hidden usage-only stream chunk. Only the URL
and the auth headers differ, so each adapter subclasses `OpenAIWire` and writes `translate` (and
`prepare`, and any error refinement) itself. One copy means a fix to a reader lands in both.
"""

from collections.abc import Mapping
from http import HTTPStatus

from spendgate.core.cost import Usage
from spendgate.core.errors import Refusal
from spendgate.core.outcomes import Least
from spendgate.core.sent import Sent
from spendgate.providers import billing
from spendgate.providers import openai_fields as fields
from spendgate.providers import openai_images as images
from spendgate.providers import openai_shapes as shapes
from spendgate.providers import openai_usage as wire
from spendgate.providers.cache_control import ONE_HOUR_PRICE
from spendgate.providers.port import (
    CleanRequest,
    Deployment,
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
)
from spendgate.providers.sse import SseRelay

# `thinking` on chat (ADR-0058) is for an OpenAI-compatible server that hands it to a model that
# thinks, such as LiteLLM to Claude. Thinking tokens are output tokens, inside the one ceiling that
# is held and forwarded (M-15); a budget below that ceiling keeps it so, whatever the server makes
# of the field (M-48).
# The fields each `type` takes in Anthropic's Messages API reference (`ThinkingConfig*`); any
# other is refused here, before the hold, rather than by the provider behind the server (M-28).
_THINKING_FIELDS: Mapping[str, frozenset[str]] = {
    "enabled": frozenset({"type", "budget_tokens", "display"}),
    "adaptive": frozenset({"type", "display"}),
    "disabled": frozenset({"type"}),
    "between_tools": frozenset({"type"}),  # Claude Sonnet 5.5's lowest setting
}
_THINKING_TYPES = tuple(_THINKING_FIELDS)
# The values of Anthropic's Messages API reference and its beta `updates`, which the server must
# send with its beta header. All three are billed alike: the full thinking, as output tokens.
_THINKING_DISPLAYS = ("summarized", "omitted", "updates")


def _check_thinking(req: CleanRequest) -> None:
    """Raises `Untranslatable` for a chat `thinking` object the hold might not cover."""
    if req.endpoint != shapes.CHAT or "thinking" not in req.body:
        return
    value = req.body["thinking"]
    if not isinstance(value, Mapping):
        raise Untranslatable("thinking must be an object", "thinking")
    kind = value.get("type")
    if not isinstance(kind, str) or kind not in _THINKING_FIELDS:
        raise Untranslatable(
            f"thinking.type must be one of {', '.join(_THINKING_TYPES)}", "thinking.type"
        )
    for key in value:
        if key not in _THINKING_FIELDS[kind]:
            raise Untranslatable(
                f"thinking.{key} is not supported with type {kind}", f"thinking.{key}"
            )
    if value.get("display") is not None and value["display"] not in _THINKING_DISPLAYS:
        raise Untranslatable(
            f"thinking.display must be one of {', '.join(_THINKING_DISPLAYS)}", "thinking.display"
        )
    if "budget_tokens" in value:
        budget, ceiling = value["budget_tokens"], req.output_ceiling
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
            raise Untranslatable(
                "thinking.budget_tokens must be a positive integer", "thinking.budget_tokens"
            )
        if ceiling is None or budget >= ceiling:
            raise Untranslatable(
                "thinking.budget_tokens must be below the output ceiling", "thinking.budget_tokens"
            )


def _check_cache_writes(req: CleanRequest) -> None:
    """Raises `Untranslatable` for a cache mark the route's catalog entry cannot price (M-51).

    The provider behind the server bills a cache write above the input price. The hold prices the
    whole prompt at the dearest input meter, so it covers a prompt written in full only where the
    entry has a cache write price; elsewhere the mark is refused before the hold.
    """
    if req.endpoint != shapes.CHAT:
        return
    if not req.cache_write_priced and (path := fields.cache_control_path(req.body)) is not None:
        raise Untranslatable(
            f"{path} needs a cache write price, and this model's catalog entry has none "
            "(cache_write_per_mtok)",
            path,
        )
    # A 1-hour write is billed at twice the input price; an entry priced for 5-minute writes
    # (1.25 times) alone would hold and book it below its bill (M-51, M-54).
    if not req.cache_write_one_hour and (path := fields.cache_control_path(req.body, "1h")):
        raise Untranslatable(f"{path} asks for a 1-hour cache write, {ONE_HOUR_PRICE}", path)


class OpenAIWire:
    """Everything of an OpenAI-shaped adapter but its URL and auth."""

    name: str  # the provider slug, set by each adapter
    _takes_thinking = True  # `thinking` on chat; Azure OpenAI does not take it
    _serves_images = True  # the Images API; Azure OpenAI image prices are not read (ADR-0065)

    def __init__(self, *, remote_ok: bool = False) -> None:
        self._remote_ok = remote_ok  # config: may image parts be remote URLs (provider fetches)

    def validate(self, req: CleanRequest) -> Refusal | None:
        try:
            self._check(req)
        except Untranslatable as refused:
            return refused.refusal
        return None

    def render(self, req: CleanRequest) -> Sent:
        return shapes.render(req)

    def _check(self, req: CleanRequest) -> None:
        """The allowlist, which `translate` checks again; raises `Untranslatable`."""
        if req.endpoint in images.ENDPOINTS and not self._serves_images:
            raise Untranslatable(f"images are not served by {self.name}", "endpoint")
        shapes.check(req.endpoint, req.body, req.files, remote_ok=self._remote_ok)
        if "thinking" in req.body and not self._takes_thinking:
            raise Untranslatable(f"thinking is not supported by {self.name}", "thinking")
        _check_thinking(req)
        _check_cache_writes(req)

    def _request(
        self, req: CleanRequest, url: str, auth: Mapping[str, str], model: str
    ) -> UpstreamRequest:
        """The rebuilt body for `model` with `auth` headers, POSTed to `url`."""
        content_type, body = shapes.encode(req, model)
        headers = {
            **auth,
            "Content-Type": content_type,
            "Accept": "text/event-stream" if req.stream else "application/json",
        }
        return UpstreamRequest("POST", url, headers, body, stream=req.stream)

    @never_raises_response
    def response(self, req: CleanRequest, resp: UpstreamResponse) -> UpstreamResponse:
        return resp  # already the client's shape

    def relay(self, req: CleanRequest, limits: SseLimits = SseLimits()) -> StreamRelay:  # noqa: B008
        """Relays events unchanged, minus the usage-only chunk when `translate` injected it."""
        injected = shapes.injected_include_usage(req.endpoint, req.body)
        hide = wire.is_usage_only_chunk if injected else None
        return SseRelay(wire.OpenAIStreamUsage(req.endpoint), limits, hide)

    @never_raises_usage
    def usage(self, req: CleanRequest, response: UpstreamResponse) -> Usage | None:
        if req.endpoint == shapes.SPEECH:  # audio bytes carry no usage: billed by input characters
            ok = HTTPStatus.OK <= response.status < HTTPStatus.MULTIPLE_CHOICES
            return shapes.speech_usage(req.body) if ok else None
        if req.endpoint in images.ENDPOINTS:  # pictures: their own usage shape (ADR-0065)
            body = load_json(response.body)
            return images.usage(body.get("usage")) if isinstance(body, Mapping) else None
        return wire.usage_of(response, req.endpoint)

    @never_raises_error
    def error(self, response: UpstreamResponse) -> UpstreamError:
        return wire.map_error(response)

    @never_raises_least
    def least(self, req: CleanRequest, deployment: Deployment, response: UpstreamResponse) -> Least:
        """An error costs what `_rejected` says; a 200 that says it failed, the hold, as does a
        transcription that does not split its tokens."""
        if response.status >= HTTPStatus.BAD_REQUEST:
            return self._rejected(req, deployment, response)
        if req.endpoint == shapes.SPEECH:  # audio bytes: nothing to read
            return Least.NOTHING
        if req.endpoint == shapes.TRANSCRIPTIONS and wire.unsplit(response):
            return Least.HOLD  # all of it is charged as audio, and at least the hold (M-40)
        return billing.answered(response)

    def _rejected(
        self, req: CleanRequest, deployment: Deployment, response: UpstreamResponse
    ) -> Least:
        """OpenAI publishes no rule for a rejected request (checked 2026-12-01: error codes, rate
        limits, pricing, the services agreement), so only a wrong key or model is free, from its
        own host, and the rest costs the input part or, where we recognise that output may exist,
        the hold."""
        own = billing.at_host(deployment.base_url, *billing.OPENAI)
        output = wire.may_have_output(response)
        ours = wire.error_code(response) in wire.FREE_CODES
        return billing.rejected(response, self.error(response), own=own, output=output, ours=ours)
