"""AWS Bedrock adapter: OpenAI chat <-> Converse / ConverseStream, signed with SigV4.

The client speaks OpenAI chat; the model id (or region-pinned inference profile such as
`eu.` or `global.`) and the region come from the Deployment, never from the client.
botocore is imported only inside the two functions that need it, so the base install and
`import spendgate.providers.bedrock` never load it (it ships in the optional `[bedrock]` extra).

Resolving the chain and refreshing a role's credentials are blocking network calls (instance
metadata, STS), so the async `prepare` fetches a snapshot in a worker thread and `translate` signs
with it. `prepare` takes a new snapshot once the last is `SNAPSHOT_SECONDS` old. botocore hands out
role credentials with at least its mandatory refresh window (10 minutes; it starts refreshing at
15) left, so a snapshot is valid for far longer than it is used.

botocore also keeps credentials it has resolved until they near expiry, so asking the same chain
after Bedrock rejected them returns the same ones. A 401 or 403 (AWS answers 403 to an expired,
invalid or revoked session) therefore resolves the chain from nothing, in a new botocore session
(`Chain`), in the background and at most once per `refresh.PAUSE_SECONDS`; calls keep signing
with the snapshot in hand until the new one arrives, and it takes over only if it was found at the
same place of the chain (`method`), for the same account where it is known (ADR-0038). That replaces
role credentials from STS, `credential_process` and the shared files. The container and instance
metadata endpoints may hand out the same credentials until AWS rotates them, and environment keys
need a restart.
"""

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from http import HTTPStatus
from typing import TYPE_CHECKING, Final
from urllib.parse import quote

from spendgate.core.cost import Usage
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.outcomes import Least
from spendgate.core.sent import Sent
from spendgate.providers import billing
from spendgate.providers.answer_words import answer_in
from spendgate.providers.bedrock_request import JSON_FIELDS, STRUCTURED, converse_body
from spendgate.providers.bedrock_stream import (
    BedrockStream,
    as_obj,
    converse_usage,
    finish_reason,
    openai_usage,
)
from spendgate.providers.port import (
    AuthMode,
    CleanRequest,
    Deployment,
    Json,
    SseLimits,
    StreamRelay,
    Untranslatable,
    UpstreamError,
    UpstreamRequest,
    UpstreamResponse,
    held_ceiling,
    load_json,
    never_raises_error,
    never_raises_least,
    never_raises_response,
    never_raises_usage,
    retry_after_seconds,
    wire_json,
)
from spendgate.providers.refresh import Refreshes
from spendgate.providers.sse import asked_for_usage

if TYPE_CHECKING:
    from botocore.credentials import Credentials

SERVICE: Final = "bedrock"
CHAT: Final = "/v1/chat/completions"
_JSON_TYPE: Final = {"content-type": "application/json"}
SNAPSHOT_SECONDS: Final = 30  # well inside botocore's 10-minute mandatory refresh window
_SIGN_AT_MOST_SECONDS: Final = 300  # older means no `prepare` ran lately: `translate` asks inline
_REVOKED = (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
# Error types that mean our signing credentials, AWS account or configured model are wrong, so the
# breaker counts them (ADR-0033, with the sources); the caller picks neither the model nor any other
# resource. Not AccessDeniedException: Converse and ConverseStream are separate IAM actions, and
# the caller's `stream` picks one.
_DEPLOYMENT_FAULTS: Final = frozenset(
    {
        # Bedrock API reference, Common Error Types and Converse; the first and third seen live.
        "UnrecognizedClientException",
        "ExpiredTokenException",
        "IncompleteSignature",
        "IncompleteSignatureException",
        "OptInRequired",
        "ResourceNotFoundException",
        # Bedrock user guide, "Troubleshooting Amazon Bedrock API Error Codes".
        "InvalidClientTokenId",
        "FTUFormNotFilled",
        "MPAgreementBeingCreated",
        # AWS-wide signature codes (aws-sdk-cpp CoreErrors), not on a Bedrock Runtime page.
        "InvalidSignatureException",
        "MissingAuthenticationTokenException",
    }
)
# More of our own grant or signing errors, from the same troubleshooting page. They only decide the
# charge (nothing, ADR-0044): one may answer a single request, so the breaker does not count them.
_OURS: Final = frozenset({"AccessDeniedException", "NotAuthorized", "RequestExpired"})
_CHAIN: Final = "aws"  # one credential source per adapter: one lock key


class _Silence(logging.Filter):
    """Drops every record: botocore's DEBUG output includes the signed session token."""

    def filter(self, record: logging.LogRecord) -> bool:
        return False


_SILENCE = _Silence()


class CredentialsUnavailable(RuntimeError):
    """No AWS credentials were found by the standard chain (the message holds no secret)."""


@dataclass(frozen=True, slots=True)
class AwsCredentials:
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    token: str | None = field(default=None, repr=False)
    # Where botocore found them (`shared-credentials-file`, `iam-role`, ...) and the account, when
    # it knows it: a replacement must match both.
    method: str | None = None
    account: str | None = None

    def same_identity(self, other: "AwsCredentials") -> bool:
        accounts = {a for a in (self.account, other.account) if a is not None}
        return self.method == other.method and len(accounts) <= 1


type CredentialsProvider = Callable[[], AwsCredentials]


class Chain:
    """The standard chain (env, profile, task or instance role), asked from nothing at each call.

    Each call resolves it in a new botocore session: the config files are read again and the
    resolver's cache is empty, so no credentials it handed out before come back from botocore. The
    sessions share one data loader, so the STS client of a role or web identity parses botocore's
    service and endpoint data once per adapter, not once per replacement (#175). Only the loader is
    shared: a botocore session is not thread-safe, and a refresh and a replacement run on two
    threads.
    """

    def __init__(self) -> None:
        self._loader: object | None = None  # a botocore `Loader`, from the first session

    def __call__(self) -> CredentialsProvider:
        import botocore.session  # noqa: PLC0415 - optional extra, loaded only when used

        session = botocore.session.get_session()
        if self._loader is None:
            self._loader = session.get_component("data_loader")
        else:
            session.register_component("data_loader", self._loader)
        return _frozen(session.get_credentials())


def _frozen(resolved: "Credentials | None") -> CredentialsProvider:
    def get() -> AwsCredentials:
        if resolved is None:
            raise CredentialsUnavailable("no AWS credentials found by the standard chain")
        frozen = resolved.get_frozen_credentials()  # a consistent snapshot while roles refresh
        if frozen.access_key is None or frozen.secret_key is None:
            raise CredentialsUnavailable("the AWS credentials are incomplete")
        return AwsCredentials(
            frozen.access_key,
            frozen.secret_key,
            frozen.token,
            resolved.method,
            frozen.account_id,
        )

    return get


def sign(
    req: UpstreamRequest, creds: AwsCredentials, region: str, service: str = SERVICE
) -> UpstreamRequest:
    """`req` with `Authorization`, `X-Amz-Date` (and the session token) added by botocore."""
    from botocore.auth import SigV4Auth  # noqa: PLC0415 - optional extra
    from botocore.awsrequest import AWSRequest  # noqa: PLC0415
    from botocore.credentials import Credentials  # noqa: PLC0415

    logging.getLogger("botocore.auth").addFilter(_SILENCE)  # idempotent, thread-safe
    request = AWSRequest(method=req.method, url=req.url, data=req.body, headers=dict(req.headers))
    signer = SigV4Auth(
        Credentials(creds.access_key, creds.secret_key, creds.token), service, region
    )
    signer.add_auth(request)
    return UpstreamRequest(req.method, req.url, dict(request.headers.items()), req.body, req.stream)


def _message_parts(message: Mapping[str, Json]) -> tuple[str | None, list[Json]]:
    texts: list[str] = []
    calls: list[Json] = []
    content = message.get("content")
    for block in content if isinstance(content, list) else []:
        obj = as_obj(block)
        if isinstance(obj.get("text"), str):
            texts.append(str(obj["text"]))
        elif tool := as_obj(obj.get("toolUse")):
            calls.append(
                {
                    "id": tool.get("toolUseId"),
                    "type": "function",
                    "function": {
                        "name": tool.get("name"),
                        "arguments": json.dumps(tool.get("input") or {}, separators=(",", ":")),
                    },
                }
            )
    return ("".join(texts) if texts else None), calls


class Bedrock:
    """The Bedrock provider. Credentials are injected (or taken from the standard chain)."""

    name = "bedrock"

    def __init__(
        self,
        credentials: CredentialsProvider | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._given = credentials
        self._credentials = credentials  # None: resolve the standard chain on first use
        self._chain = Chain()
        self._clock = clock
        self._snapshot: tuple[AwsCredentials, float] | None = None  # set only by `_take`
        self._refreshes = Refreshes(clock)
        self._write = threading.Lock()  # a refresh and a replacement store from their own threads

    def __repr__(self) -> str:
        return "Bedrock()"  # no credential provider, no state worth printing

    def validate(self, req: CleanRequest) -> Refusal | None:
        """Chat completions only; field refusals come from `render`."""
        if req.endpoint != CHAT:
            return Refusal(
                ErrorCode.INVALID_REQUEST, "bedrock serves chat completions only", "endpoint"
            )
        return None

    def render(self, req: CleanRequest) -> Sent:
        converse = converse_body(req.body, held_ceiling(req, "max_completion_tokens"))
        return Sent(converse, partial(wire_json, converse), JSON_FIELDS, STRUCTURED)

    async def prepare(self, deployment: Deployment) -> None:
        """Fetch a credentials snapshot in a worker thread unless a fresh one is cached."""
        if deployment.auth is AuthMode.SIGV4:
            stale = lambda: self._within(SNAPSHOT_SECONDS) is None  # noqa: E731 - one-line check
            await self._refreshes.ensure(_CHAIN, stale, self._take)

    def _within(self, seconds: float) -> AwsCredentials | None:
        """The snapshot if it is younger than `seconds`; a lookup that never blocks."""
        snapshot = self._snapshot
        if snapshot is None or self._clock() - snapshot[1] >= seconds:
            return None
        return snapshot[0]

    def _fetch(self) -> AwsCredentials:
        """Credentials from the provider (blocking: the chain may call the network)."""
        if self._credentials is None:
            self._credentials = self._chain()
        return self._credentials()

    def _take(self, *, replace: bool = False) -> None:
        before = self._snapshot
        source = (self._given or self._chain()) if replace else None
        taken = source() if source is not None else self._fetch()
        with self._write:
            # A replacement landed while this refresh asked the chain it replaced.
            overtaken = self._snapshot is not before and self._within(SNAPSHOT_SECONDS) is not None
            if source is None and overtaken:
                return
            held = self._snapshot[0] if self._snapshot else taken
            if source is not None and not taken.same_identity(held):
                # A file missing while it is rewritten: the chain would go on to another identity.
                raise CredentialsUnavailable("the replacement is for another AWS identity")
            self._credentials = source or self._credentials
            self._snapshot = (taken, self._clock())

    def translate(self, req: CleanRequest, deployment: Deployment) -> UpstreamRequest:
        if deployment.auth is not AuthMode.SIGV4 or not deployment.region:
            raise ValueError("a bedrock deployment needs auth sigv4 and a region")
        if (refusal := self.validate(req)) is not None:
            raise Untranslatable(refusal.message, refusal.param)
        body = req.wire or self.render(req).wire
        verb = "converse-stream" if req.stream else "converse"
        url = f"{deployment.base_url.rstrip('/')}/model/{quote(deployment.model, safe='')}/{verb}"
        unsigned = UpstreamRequest("POST", url, _JSON_TYPE, body, stream=req.stream)
        # What `prepare` readied (it renewed it if old); a direct caller without it fetches inline.
        creds = self._within(_SIGN_AT_MOST_SECONDS) or self._fetch()
        return sign(unsigned, creds, deployment.region)

    @never_raises_response
    def response(self, req: CleanRequest, resp: UpstreamResponse) -> UpstreamResponse:
        """A Converse answer as an OpenAI `chat.completion`; id, time and model come from `req`."""
        parsed = load_json(resp.body)
        if parsed is None:
            return UpstreamResponse(502, {}, b"")
        obj = as_obj(parsed)
        text, calls = _message_parts(as_obj(as_obj(obj.get("output")).get("message")))
        message: dict[str, Json] = {"role": "assistant", "content": text}
        if calls:
            message["tool_calls"] = calls
        out: dict[str, Json] = {
            "id": req.response_id,
            "object": "chat.completion",
            "created": req.created,
            "model": req.model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": finish_reason(obj.get("stopReason")),
                }
            ],
        }
        if (usage := converse_usage(obj.get("usage"))) is not None:
            out["usage"] = openai_usage(usage)
        body = json.dumps(out, separators=(",", ":")).encode()
        return UpstreamResponse(200, {"content-type": "application/json"}, body)

    def relay(self, req: CleanRequest, limits: SseLimits = SseLimits()) -> StreamRelay:  # noqa: B008
        """Decode one ConverseStream body into OpenAI chat SSE (and read its usage)."""
        include = asked_for_usage(req.body)
        return BedrockStream(
            req.model, req.response_id, req.created, include_usage=include, limits=limits
        )

    @never_raises_usage
    def usage(self, req: CleanRequest, response: UpstreamResponse) -> Usage | None:
        return converse_usage(as_obj(load_json(response.body)).get("usage"))

    @never_raises_error
    def error(self, response: UpstreamResponse) -> UpstreamError:
        kind = _error_type(response)
        status = response.status
        # Perhaps revoked: replaced in the background, never taken away from other calls.
        if status in _REVOKED and self._snapshot is not None:
            self._refreshes.replace(_CHAIN, partial(self._take, replace=True))
        if status == HTTPStatus.TOO_MANY_REQUESTS or kind in (
            "ThrottlingException",
            "ModelNotReadyException",
        ):
            code = ErrorCode.UPSTREAM_THROTTLED
        elif kind == "ValidationException" or status == HTTPStatus.BAD_REQUEST:
            code = ErrorCode.INVALID_REQUEST
        else:
            # Our own credentials or model config (401, 403, 404, AccessDenied, ResourceNotFound),
            # ServiceUnavailable, InternalServer, ModelTimeout, ModelError and any other 5xx:
            # not the caller's fault, so upstream_unavailable (protocol.md 4.2 rule 1).
            code = ErrorCode.UPSTREAM_UNAVAILABLE
        retry = retry_after_seconds(response.headers)
        return UpstreamError(code, True, status, retry, deployment_fault=kind in _DEPLOYMENT_FAULTS)

    @never_raises_least
    def least(self, req: CleanRequest, deployment: Deployment, response: UpstreamResponse) -> Least:
        """AWS publishes no rule for a rejected request, so only our own faults are free."""
        if response.status < HTTPStatus.BAD_REQUEST:
            return billing.answered(_without_deflection(response, deployment.model))
        own, err = billing.at_bedrock(deployment.base_url), self.error(response)
        ours = _error_type(response) in _OURS
        prompt = _refused_prompt(response, deployment.model)
        output = not _rejected_input(response)
        return billing.rejected(
            response, err, own=own, output=output, ours=ours, refused_prompt=prompt
        )


# The messages AWS documents for an input that it rejects, whole, on pages we could open (Bedrock
# user guide, structured-output.html, read 2026-12-01: raised while the schema is validated or
# compiled). Anything else costs the hold: a deny list would fail open on the next wording. That
# Converse sends them as written there is our reading.
_INPUT_MESSAGES: Final = frozenset({"Invalid regex in pattern field", "Schema is too complex"})
# Nova alone (docs.aws.amazon.com/nova/latest/userguide/text-error-handing.html): a refused input
# is an exception with one of these messages; a refused output, a success with an `error` field.
_NOVA_INPUT: Final = re.compile(
    r"This request has been blocked by our content filters\. Please adjust your "
    r"(text prompt|input image|input video) to submit a new request\."
)
_NOVA_DEFLECTED: Final = "The generated text has been blocked by our content filters."


def _message(response: UpstreamResponse) -> str:
    text = as_obj(load_json(response.body)).get("message")
    return text.strip() if isinstance(text, str) else ""


def _nova(model: str) -> bool:
    return re.fullmatch(r"(?:[a-z-]+\.)?amazon\.nova-[a-z0-9.:-]+", model) is not None


def _invalid(response: UpstreamResponse) -> bool:
    """A `ValidationException`: "The input fails to satisfy the constraints specified by Amazon
    Bedrock"."""
    return _error_type(response) in ("ValidationException", "ValidationError")


def _rejected_input(response: UpstreamResponse) -> bool:
    """With a message AWS documents for an input, whatever the status."""
    return _invalid(response) and _message(response).removesuffix(".") in _INPUT_MESSAGES


def _refused_prompt(response: UpstreamResponse, model: str) -> bool:
    """One of Nova's documented refusals of an input, from a Nova model."""
    if not (_invalid(response) and _nova(model)) or answer_in(load_json(response.body)):
        return False
    return _NOVA_INPUT.fullmatch(_message(response)) is not None


def _without_deflection(response: UpstreamResponse, model: str) -> UpstreamResponse:
    """A Nova answer whose output was filtered ended normally: with usage, its usage decides."""
    body = as_obj(load_json(response.body)) if _nova(model) else {}
    if body.get("error") != _NOVA_DEFLECTED or converse_usage(body.get("usage")) is None:
        return response
    rest = {key: value for key, value in body.items() if key != "error"}
    return UpstreamResponse(response.status, response.headers, json.dumps(rest).encode())


def _error_type(response: UpstreamResponse) -> str:
    # `x-amzn-ErrorType: ThrottlingException:http://internal.amazon.com/...`
    for name, value in response.headers.items():
        if name.lower() == "x-amzn-errortype":
            return value.split(":", 1)[0]
    kind = as_obj(load_json(response.body)).get("__type")
    return kind.rsplit("#", 1)[-1] if isinstance(kind, str) else ""
