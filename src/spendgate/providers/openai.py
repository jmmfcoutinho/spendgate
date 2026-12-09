"""OpenAI adapter: five endpoints over a bearer key to a config-supplied base URL.

The URL is the configured base plus a fixed path, never anything from the client (SSRF). The body
is rebuilt from the allowlist in `openai_shapes` (through `openai_wire`, shared with Azure); the
pipeline validates the same allowlist before routing (`validate`) and `translate` checks again,
so no path forwards an unchecked body.

On OpenAI's own hosts a chat or Responses request names the standard tier (ADR-0053): a project
whose default is Fast would otherwise run it, and bill it, above the price the hold was sized at.
"""

from dataclasses import replace

from spendgate.core.service_tiers import STANDARD
from spendgate.providers import billing
from spendgate.providers import openai_shapes as shapes
from spendgate.providers.openai_wire import OpenAIWire
from spendgate.providers.port import (
    CleanRequest,
    Deployment,
    Untranslatable,
    UpstreamRequest,
    with_field,
)

_TIERED = frozenset({shapes.CHAT, shapes.RESPONSES})


def endpoint_url(base_url: str, endpoint: str) -> str:
    """Config base plus the protocol path; a base that already ends in /v1 is not doubled."""
    return base_url.rstrip("/").removesuffix("/v1") + endpoint


class OpenAIProvider(OpenAIWire):
    """Bodies, relay, usage and errors come from `OpenAIWire`; the URL and bearer key are here."""

    name = "openai"

    async def prepare(self, deployment: Deployment) -> None:
        """A static API key: nothing to refresh."""

    def translate(self, req: CleanRequest, deployment: Deployment) -> UpstreamRequest:
        """Raises `Untranslatable` for a request that cannot be carried."""
        if not deployment.credential:
            raise ValueError("the deployment has no credential")  # misconfiguration, fail closed
        self._check(req)
        if "thinking" in req.body and billing.openai_host(deployment.base_url):
            # Not an OpenAI field: OpenAI would refuse it, and bill the input (ADR-0058, M-28).
            raise Untranslatable("thinking is not supported on OpenAI's own hosts", "thinking")
        auth = {"Authorization": f"Bearer {deployment.credential}"}
        url = endpoint_url(deployment.base_url, req.endpoint)
        sent = self._request(req, url, auth, deployment.model)
        if req.endpoint in _TIERED and billing.openai_host(deployment.base_url):
            # A client may not name a tier (`openai_shapes`), so the body has none yet.
            sent = replace(sent, body=with_field(sent.body, "service_tier", STANDARD))
        return sent
