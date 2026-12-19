"""Azure OpenAI adapter: the OpenAI wire shapes over Azure URLs, auth and deployment names.

Bodies, allowlists, forced fields, the relay, usage and error mapping come from `OpenAIWire`
(`openai_wire`, over the shared `openai_*` modules), so Azure cannot drift from OpenAI. What
differs is here:

* URL. The config `base_url` is the resource (`https://<name>.openai.azure.com`) and the path is
  fixed. `api_version` set means the classic API
  (`/openai/deployments/<deployment>/...?api-version=`, Responses at `/openai/responses`);
  absent means the v1 API (`/openai/v1/...`, no query). The deployment name is
  `Deployment.model`; the client's alias never reaches the URL (SSRF, naming).
* Auth. `api-key` header for API keys; `Authorization: Bearer` for Entra ID (config
  `credential: entra`, `Deployment.ambient`), from an injected or default credential (see
  `azure_openai_auth`), or a static token when the config gives a secret reference instead. A
  401 replaces the Entra tokens in the background; none is taken away (ADR-0038).
* Errors. Azure sends `retry-after-ms`; a 400 `content_filter` is a client error (not retried),
  which Azure may bill (`_rejected`); Azure's own code for a missing deployment is a deployment
  fault.
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from http import HTTPStatus
from urllib.parse import quote

from spendgate.core.errors import ErrorCode
from spendgate.core.outcomes import Least
from spendgate.providers import billing
from spendgate.providers import openai_shapes as shapes
from spendgate.providers import openai_usage as wire
from spendgate.providers.answer_words import answer_in
from spendgate.providers.azure_openai_auth import (
    CLASSIC_SCOPE,
    V1_SCOPE,
    EntraTokens,
    TokenCredential,
)
from spendgate.providers.openai_wire import OpenAIWire
from spendgate.providers.port import (
    AuthMode,
    CleanRequest,
    Deployment,
    Json,
    UpstreamError,
    UpstreamRequest,
    UpstreamResponse,
    load_json,
    never_raises_error,
    retry_after_ms_seconds,
)

# Classic path tail per endpoint; the deployment goes in the URL for all but Responses.
_CLASSIC_TAIL: Mapping[str, str] = {
    shapes.CHAT: "chat/completions",
    shapes.EMBEDDINGS: "embeddings",
    shapes.TRANSCRIPTIONS: "audio/transcriptions",
    shapes.SPEECH: "audio/speech",
}
# Azure's `error.code` for a deployment that does not exist: our configuration, whatever was sent,
# so the breaker counts it (ADR-0033, with the sources), but only on a path that names the
# deployment (`_NAMED`). On the classic Responses path and every v1 path the name is in the body
# and the caller picks the endpoint, so the code may be about that endpoint: it is not counted
# there. OpenAI's codes are not taken to be Azure's. A wrong key, an Entra identity without a role
# and key auth turned off are documented as 401s, which count by their status.
_DEPLOYMENT_FAULTS = frozenset({"DeploymentNotFound"})
_NAMED = "/openai/deployments/"
# Free by our reading (ADR-0044), as before, but not counted by the breaker: no Microsoft page shows
# them, and a role can grant one data action (chat, Responses) and not the other, which the caller
# picks with the endpoint.
_FREE_CODES = (
    wire.FREE_CODES | _DEPLOYMENT_FAULTS | {"PermissionDenied", "AuthenticationTypeDisabled"}
)


def resource_root(base_url: str) -> str:
    """The resource URL, tolerating a base that already ends in /openai or /openai/v1."""
    root = base_url.rstrip("/")
    for suffix in ("/v1", "/openai"):
        root = root.removesuffix(suffix)
    return root


def endpoint_url(deployment: Deployment, endpoint: str) -> str:
    root = resource_root(deployment.base_url)
    version = deployment.api_version
    if not version:
        return f"{root}/openai{endpoint}"  # /openai/v1/<endpoint tail>; the model is in the body
    query = f"?api-version={quote(version, safe='')}"
    if endpoint == shapes.RESPONSES:
        return f"{root}/openai/responses{query}"
    name = quote(deployment.model, safe="")
    return f"{root}/openai/deployments/{name}/{_CLASSIC_TAIL[endpoint]}{query}"


def _scope(deployment: Deployment) -> str:
    return CLASSIC_SCOPE if deployment.api_version else V1_SCOPE


def _entra(deployment: Deployment) -> bool:
    """Bearer auth from the host's Entra ID identity: `credential: entra` in config, or (library
    callers building a `Deployment` by hand) no stored token at all."""
    return deployment.auth is AuthMode.BEARER_TOKEN and (
        deployment.ambient or not deployment.credential
    )


class AzureOpenAIProvider(OpenAIWire):
    name = "azure_openai"
    _takes_thinking = False  # not an Azure OpenAI field: refused before the hold (ADR-0058)
    _makes_images = False  # no Azure OpenAI image model is in the catalog (ADR-0065)

    def __init__(
        self,
        *,
        remote_ok: bool = False,
        credential: TokenCredential | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(remote_ok=remote_ok)
        self._tokens = EntraTokens(credential, clock=clock)

    def __repr__(self) -> str:
        return "AzureOpenAIProvider()"

    async def prepare(self, deployment: Deployment) -> None:
        """Fetch the Entra token in a worker thread when the cache has none fresh."""
        if not _entra(deployment):
            return  # an API key or a configured static token: nothing to refresh
        await self._tokens.prepare(_scope(deployment))

    def translate(self, req: CleanRequest, deployment: Deployment) -> UpstreamRequest:
        """Raises `Untranslatable` for a request that cannot be carried."""
        self._check(req)
        auth = self._auth_headers(deployment)  # after the checks: a refusal needs no token
        # The body model is the deployment name: the v1 path routes on it, classic ignores it.
        return self._request(req, endpoint_url(deployment, req.endpoint), auth, deployment.model)

    def _auth_headers(self, deployment: Deployment) -> dict[str, str]:
        if deployment.auth is AuthMode.API_KEY:
            if not deployment.credential:
                raise ValueError("the deployment has no API key")  # misconfiguration, fail closed
            return {"api-key": deployment.credential}
        if deployment.auth is AuthMode.BEARER_TOKEN:
            # Entra ID: what `prepare` fetched off the loop; without one ready, this raises and
            # nothing is sent. Otherwise the configured credential is a ready-made token.
            entra = _entra(deployment)
            token = self._tokens.ready(_scope(deployment)) if entra else deployment.credential
            return {"Authorization": f"Bearer {token}"}
        raise ValueError(f"azure_openai does not support auth mode {deployment.auth.value}")

    @never_raises_error
    def error(self, response: UpstreamResponse) -> UpstreamError:
        """OpenAI mapping, plus Azure's millisecond `retry-after-ms` on throttling; a 401
        (perhaps a revoked token) has the Entra tokens replaced, a 403 (this request, denied) not.

        A 400 with code `content_filter` already maps to `invalid_request` (a client error, never
        retried); it is not an upstream fault. It is not free (`_rejected`).
        """
        if response.status == HTTPStatus.UNAUTHORIZED:
            self._tokens.rejected()
        named = _NAMED in response.path  # a base_url may add a prefix; unknown (empty) is not
        mapped = wire.map_error(response, _DEPLOYMENT_FAULTS if named else frozenset())
        if mapped.code is not ErrorCode.UPSTREAM_THROTTLED:
            return mapped
        millis = retry_after_ms_seconds(response.headers)
        if millis is None:
            return mapped
        return replace(mapped, retry_after_seconds=millis)

    def _rejected(
        self, req: CleanRequest, deployment: Deployment, response: UpstreamResponse
    ) -> Least:
        """Microsoft charges an error by the work done, not by its status; whether refusing a prompt
        is such work it does not say outright, so the prompt is charged (M-28).

        Azure OpenAI FAQ (learn.microsoft.com/azure/foundry-classic/openai/faq, 2026-11-17): "If
        the service performs processing, you'll be charged even if the status code isn't
        successful (not 200). Common examples of this are, a 400 error due to a content filter, or
        a 408 error due to a time-out." and "If the service doesn't perform processing, you won't
        be charged. For example, a 401 error due to authentication or a 429 error due to exceeding
        the Rate Limit."
        """
        code = wire.error_object(response).get("code")
        # Quotas (learn.microsoft.com/azure/foundry/openai/how-to/quota, 2026-08-13): "Requests
        # rejected due to input length limits (HTTP 400) might still count toward rate limiting
        # but won't appear in billed token metrics." That this is the code is our reading.
        too_long = response.status == HTTPStatus.BAD_REQUEST and code == "context_length_exceeded"
        output = wire.may_have_output(response)
        prompt = _filtered_prompt(req, response)
        own = billing.at_host(deployment.base_url, *billing.AZURE_OPENAI)
        return billing.rejected(
            response,
            self.error(response),
            own=own,
            output=output,
            ours=too_long or wire.error_code(response) in _FREE_CODES,
            refused_prompt=prompt,
        )


# How the messages of a refused prompt begin: the content-filter page's, the Responses page's.
_FILTERED = "The response was filtered"
_BLOCKED_PROMPT = "The response was filtered due to the prompt triggering "


def _another_source(value: Json) -> bool:
    """A filter result, anywhere in the body, whose source is not the prompt."""
    if isinstance(value, list):
        return any(_another_source(item) for item in value)
    if not isinstance(value, Mapping):
        return False
    if "source_type" in value and value["source_type"] != "prompt":
        return True
    return any(_another_source(item) for item in value.values())


def _filtered_prompt(req: CleanRequest, response: UpstreamResponse) -> bool:
    """Azure's content filter refused the prompt, so nothing was written.

    Chat: the content-filter page (learn.microsoft.com/azure/foundry-classic/foundry-models/
    concepts/content-filter, 2026-10-19) returns a 400 with `param` "prompt" for the prompt and a
    200 for a completion. Responses: the page (learn.microsoft.com/azure/foundry/openai/how-to/
    responses, 2026-08-18) says "When guardrails block the input, the API returns HTTP 400 with the
    code content_filter" and shows the message below, without a `param`. It does not say what a
    blocked output returns, so the message must begin as documented and nothing in the body may
    speak of an answer. Elsewhere (a transcript) the filter may have acted on the output.
    """
    error = wire.error_object(response)
    if response.status != HTTPStatus.BAD_REQUEST or error.get("code") != "content_filter":
        return False
    body = load_json(response.body)
    message = error.get("message")
    if not isinstance(message, str) or answer_in(body) or _another_source(body):
        return False
    bare = req.endpoint == shapes.RESPONSES and error.get("param") is None
    named = req.endpoint in (shapes.CHAT, shapes.RESPONSES) and error.get("param") == "prompt"
    return message.startswith(_BLOCKED_PROMPT if bare else _FILTERED) and (bare or named)
