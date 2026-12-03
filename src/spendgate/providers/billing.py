"""What a provider's answer may cost: the shared half of every adapter's `least`.

The rule (M-28, ADR-0044), in order, for an answer that is not a success:

* The whole hold where usage was reported, for a 408, 424, 499 or 5xx (the request may have run), a
  host that is not the provider's own, and a 429 or 529 that is charged.
* Nothing where the provider documents that a failed request is not billed, except one whose client
  went away (`free`: Anthropic and Google, on their own hosts).
* The whole hold where it speaks of an answer or of a verdict (`answer_words`), unless it is a
  documented refusal of the prompt: that is the input part.
* Nothing where it says our credential, account or deployment is wrong (a 401,
  `UpstreamError.deployment_fault`, the adapter's list). Most pages are silent on these; that
  nothing ran is our reading.
* The whole hold where we recognise that output may exist: an answer whose adapter cannot show that
  no output was made (`output`); one it cannot read is such an answer.
* Otherwise the input part of the hold: the request was rejected, so there is no output to bill,
  but reading the prompt may be. Azure charges a 400 whose request it processed.

A `free_statuses` answer does not reach this module (`core.outcomes.not_processed`).
"""

import re
from collections.abc import Iterable, Mapping
from http import HTTPStatus

from spendgate.core.hosts import url_host
from spendgate.core.outcomes import (
    ALLOWED_FREE_STATUSES,
    ANTHROPIC_FREE_STATUSES,
    DEFAULT_FREE_STATUSES,
    Least,
)
from spendgate.core.service_tiers import UNKNOWN, UNNAMED
from spendgate.providers.answer_words import speaks_of_answer
from spendgate.providers.port import Json, UpstreamError, UpstreamResponse, load_json

# The providers' own API hosts; a domain counts with its subdomains. They are as narrow as we could
# write them, so that a server a customer runs under the same parent is not taken for the API (a VM
# is `<name>.<region>.cloudapp.azure.com`); that none is inside them is our reading.
OPENAI = ("api.openai.com",)
ANTHROPIC = ("api.anthropic.com",)
ELEVENLABS = ("elevenlabs.io",)
AZURE_SPEECH = (
    "cognitiveservices.azure.com",
    "cognitiveservices.azure.us",
    "cognitiveservices.azure.cn",
    "services.ai.azure.com",
    "api.cognitive.microsoft.com",
)
AZURE_OPENAI = (
    "openai.azure.com",
    "openai.azure.us",
    "openai.azure.cn",
    "services.ai.azure.com",
    "cognitiveservices.azure.com",
    "cognitiveservices.azure.us",
    "cognitiveservices.azure.cn",
)
# amazonaws.com also holds customers' load balancers and API gateways, so the service is matched.
_BEDROCK = re.compile(
    r"(?:vpce-[a-z0-9-]+\.)?bedrock-runtime(?:-fips)?\.[a-z0-9-]+\."
    r"(?:(?:vpce\.)?amazonaws\.com(?:\.cn)?|api\.aws)"
)

# Gemini API and Vertex AI: googleapis.com holds other services too.
_GOOGLE = re.compile(
    r"(?:generativelanguage|(?:[a-z0-9-]+-)?aiplatform|aiplatform\.[a-z0-9-]+\.rep)\.googleapis\.com"
)

_USAGE_KEYS = ("usage", "usageMetadata")
# Usage sent as a header: ElevenLabs' billed characters, Bedrock's token counts.
_USAGE_HEADERS = frozenset(
    {
        "character-cost",
        "x-amzn-bedrock-input-token-count",
        "x-amzn-bedrock-output-token-count",
    }
)


def at_host(base_url: str, *domains: str) -> bool:
    """Whether `base_url` is the provider's own API (a domain or a subdomain of it).

    A documented "not billed" is the provider's promise for its own service. Behind a `base_url`
    of anyone else (LiteLLM, another cloud, a proxy) the same status can follow billed work.
    """
    host = url_host(base_url)  # as residency_region reads it (M-45)
    return any(host == d or host.endswith("." + d) for d in domains)


def named_tier(response: UpstreamResponse) -> str | None:
    """The service tier an OpenAI-shaped answer names at its top, for one without usable usage:
    its hold is then charged at that tier, as a stream's (M-46). None when it names none (no
    field, null or ""); `UNKNOWN` when it is not a string. An entry without tiers prices any at 1.
    """
    obj = load_json(response.body)
    tier = obj.get("service_tier") if isinstance(obj, Mapping) else None
    if tier is None or tier == UNNAMED:
        return None
    return tier if isinstance(tier, str) else UNKNOWN


def openai_host(base_url: str) -> bool:
    """OpenAI's own API: `api.openai.com` and its data residency and FedRAMP subdomains (M-45)."""
    return at_host(base_url, *OPENAI)


def at_bedrock(base_url: str) -> bool:
    return _BEDROCK.fullmatch(url_host(base_url)) is not None


def at_google(base_url: str) -> bool:
    return _GOOGLE.fullmatch(url_host(base_url)) is not None


def reports_usage(response: UpstreamResponse) -> bool:
    """Whether an answer carries usage, whatever its status: then the provider did the work."""
    for name, value in response.headers.items():
        if name.lower() in _USAGE_HEADERS and value.strip() not in ("", "0"):
            return True
    return any(
        _has_usage(holder)
        for data in _objects(load_json(response.body))
        for holder in (data, data.get("error"), data.get("response"))
    )


def _objects(body: Json) -> list[Mapping[str, Json]]:
    """The object a body is, or the objects of a list body (Google wraps some errors in one)."""
    return [
        item for item in (body if isinstance(body, list) else [body]) if isinstance(item, Mapping)
    ]


def _has_usage(holder: Json) -> bool:
    return isinstance(holder, Mapping) and any(holder.get(k) is not None for k in _USAGE_KEYS)


def rejected(  # noqa: PLR0913 - one answer's facts
    response: UpstreamResponse,
    err: UpstreamError,
    *,
    own: bool,
    output: bool,
    ours: bool = False,
    free: bool = False,
    refused_prompt: bool = False,
) -> Least:
    """The least an error answer may cost: the input part of the hold, unless something here says
    more or less.

    `own`: the answer came from the provider's own host. A proxy or another cloud may have paid for
    work, output included, before it answered: LiteLLM's `post_call` guardrails "Run after LLM
    call, on input & output" (docs.litellm.ai/docs/proxy/guardrails/quick_start).
    `output`: the adapter cannot show that no output was made.
    `ours`: the adapter reads the answer as one that costs nothing: it names our configuration
    without being a breaker fault, or (Azure) an input too long.
    `free`: the provider documents that a failed request is not billed (Anthropic, Google). Usage, a
    408, 424, 499 or 5xx take that back: the same pages charge a request whose client went away.
    `refused_prompt`: the adapter knows it for a documented refusal of the prompt, whose verdict
    words are not about an answer. Any other answer that speaks of one (`answer_words`) costs the
    hold, whatever its status or code would make it, unless it is `free`.
    """
    status = response.status
    late = status in _AFTER_THE_FACT or status >= HTTPStatus.INTERNAL_SERVER_ERROR
    # A 429 or 529 is here only when it is charged (`free_statuses` leaves it out, or usage).
    if late or not own or status in ALLOWED_FREE_STATUSES or reports_usage(response):
        return Least.HOLD
    if free:
        return Least.NOTHING
    if refused_prompt:
        return Least.INPUT
    if speaks_of_answer(response):
        return Least.HOLD
    if status == HTTPStatus.UNAUTHORIZED or err.deployment_fault or ours:
        return Least.NOTHING
    return Least.HOLD if output else Least.INPUT


# The request may have run: a timeout, the model's own failure (Bedrock: "an error while processing
# the model"), a client that went away (Anthropic's help center: "that request is still charged").
_AFTER_THE_FACT = frozenset({HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.FAILED_DEPENDENCY, 499})


def answered(response: UpstreamResponse) -> Least:
    """The least a 2xx may cost: the hold when its body says the call failed, else its usage.

    The word check keeps a large answer (embeddings, a long chat) from being parsed twice.
    """
    if not any(word in response.body for word in _FAILURE_WORDS):
        return Least.NOTHING
    return Least.HOLD if failed_answer(load_json(response.body)) else Least.NOTHING


_FAILURE_WORDS = (b"error", b"failed", b"cancel")


def failed_answer(body: Json) -> bool:
    """Whether a complete answer or a stream event says the call failed, in any provider's shape."""
    return any(
        bool(item.get("error"))
        or item.get("status") in _FAILED_STATUSES
        or _names_failure(item.get("type"))
        or item.get("object") == "error"
        for item in _objects(body)
    )


_FAILED_STATUSES = ("failed", "cancelled", "canceled")


def _names_failure(kind: Json) -> bool:
    """`error`, `response.failed`, `response.error` and the like, as a type or an event's name."""
    return isinstance(kind, str) and kind.rpartition(".")[2] in ("error", *_FAILED_STATUSES)


def failed_event(name: str | None, body: Json) -> bool:
    """A stream event that says the call failed: so named, whatever its data, or so shaped."""
    return _names_failure(name) or failed_answer(body)


def promised(free: frozenset[int], base_urls: Iterable[str]) -> frozenset[int]:
    """`free` without the statuses whose promise does not cover every host a call may go to.

    Only 529 is taken back: Anthropic alone writes that it is not charged. 429 stays whatever the
    host, by the maintainer's decision (ADR-0044); `free_statuses: []` charges it.
    """
    if all(at_host(url, *ANTHROPIC) for url in base_urls):
        return free
    return free - (ANTHROPIC_FREE_STATUSES - DEFAULT_FREE_STATUSES)
