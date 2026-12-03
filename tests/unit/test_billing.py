"""The shared rule for what a provider's error answer may cost (M-28, ADR-0044)."""

import json

import pytest

from spendgate.config.settings import residency_region
from spendgate.core.errors import ErrorCode
from spendgate.core.hosts import url_host
from spendgate.core.outcomes import Least
from spendgate.providers.billing import (
    AZURE_OPENAI,
    OPENAI,
    answered,
    at_bedrock,
    at_google,
    at_host,
    failed_answer,
    failed_event,
    promised,
    rejected,
    reports_usage,
)
from spendgate.providers.port import Json, UpstreamError, UpstreamResponse, load_json

NOBODY_SAYS = [400, 402, 403, 404, 405, 409, 410, 413, 415, 418, 422, 431, 451, 498]
RAN = [424, 499]  # the model's own failure, a client that went away


def answer(status: int, body: object = None, **headers: str) -> UpstreamResponse:
    named = {k.replace("_", "-"): v for k, v in headers.items()}
    return UpstreamResponse(status, named, json.dumps(body or {"error": {}}).encode())


def least(response: UpstreamResponse, *, fault: bool = False, **how: bool) -> Least:
    err = UpstreamError(ErrorCode.INVALID_REQUEST, status=response.status, deployment_fault=fault)
    return rejected(response, err, **({"own": True, "output": False} | how))


@pytest.mark.parametrize("status", NOBODY_SAYS)
def test_m28_a_plain_rejection_costs_the_input_part(status: int) -> None:
    assert least(answer(status)) is Least.INPUT


@pytest.mark.parametrize("status", [*NOBODY_SAYS, *RAN, 408, 500, 503])
def test_m28_an_answer_that_may_follow_output_costs_the_hold(status: int) -> None:
    assert least(answer(status), output=True) is Least.HOLD


@pytest.mark.parametrize("status", [*RAN, 408, 500, 502, 503, 504, 599])
def test_m28_a_status_that_comes_after_the_model_ran_costs_the_hold(status: int) -> None:
    assert least(answer(status)) is Least.HOLD


@pytest.mark.parametrize("status", [*NOBODY_SAYS, 401])
def test_m28_our_own_wrong_key_or_deployment_costs_nothing(status: int) -> None:
    assert least(answer(status), fault=True) is Least.NOTHING
    assert least(answer(status), ours=True) is Least.NOTHING
    assert least(answer(401)) is Least.NOTHING


def test_m28_what_the_provider_documents_lowers_the_charge() -> None:
    assert least(answer(400), free=True) is Least.NOTHING
    assert least(answer(400), free=True, output=True) is Least.NOTHING


@pytest.mark.parametrize("status", [408, 424, 429, 499, 500, 503, 529])
def test_m28_nothing_lowers_a_timeout_a_5xx_or_a_429_the_operator_calls_billed(
    status: int,
) -> None:
    """429 and 529 get here only without `free_statuses` on their side."""
    how = {"ours": True, "free": True}
    assert least(answer(status), fault=True, **how) is Least.HOLD
    assert least(answer(status), refused_prompt=True) is Least.HOLD
    assert least(answer(status), free=True) is Least.HOLD


@pytest.mark.parametrize(
    "response",
    [
        answer(400, {"usage": {"prompt_tokens": 10}}),
        answer(400, {"error": {"usage": {"input_tokens": 1}}}),
        answer(401, {"response": {"usage": {}}}),
        answer(404, {"usageMetadata": {"promptTokenCount": 1}}),
        answer(400, character_cost="12"),
        answer(429, [{"error": {}, "usage": {"prompt_tokens": 1}}]),
        answer(400, [{"error": {"usage": {"prompt_tokens": 1}}}, {}]),
        answer(400, **{"X-Amzn-Bedrock-Input-Token-Count": "7"}),
    ],
)
def test_m28_usage_reported_on_an_error_is_never_free(response: UpstreamResponse) -> None:
    assert reports_usage(response)
    how = {"ours": True, "free": True}
    assert least(response, fault=True, **how) is Least.HOLD


@pytest.mark.parametrize(
    "response",
    [
        answer(400),
        answer(400, {"usage": None}),
        answer(400, ["usage"]),
        answer(400, [["usage"], {"error": {}}]),
        answer(400, character_cost="0"),
        UpstreamResponse(400, {}, b"usage \xff"),
        UpstreamResponse(400, {}, b""),
    ],
)
def test_an_error_without_usage_reports_none(response: UpstreamResponse) -> None:
    assert not reports_usage(response)


@pytest.mark.parametrize(
    ("url", "own"),
    [
        ("https://api.anthropic.com", True),
        ("https://api.anthropic.com/v1", True),
        ("https://eu.api.anthropic.com", True),
        ("https://api.anthropic.com.evil.test", False),
        ("https://notapi.anthropic.com", False),
        ("https://xapi.anthropic.com", False),
        ("https://evil.test/api.anthropic.com", False),
        ("https://api.anthropic.com@evil.test", False),
        ("http://localhost:4000", False),
        ("", False),
    ],
)
def test_m28_a_documented_promise_holds_only_on_the_providers_own_host(url: str, own: bool) -> None:
    assert at_host(url, "api.anthropic.com") is own


@pytest.mark.parametrize(
    ("body", "failed"),
    [
        ({"status": "failed"}, True),
        ({"error": {"code": "server_error"}}, True),
        ({"type": "error"}, True),
        ({"type": "response.failed", "response": {}}, True),
        ({"status": "cancelled"}, True),
        ({"status": "canceled"}, True),
        ({"type": "response.canceled"}, True),
        ({"type": "response.error"}, True),
        ({"type": "response.output_text.delta"}, False),
        ({"type": 5}, False),
        ({"object": "error", "message": "x"}, True),
        ([{"error": {"code": 503}}], True),
        ([{"choices": []}], False),
        ({"status": "completed", "error": None}, False),
        ({"status": "incomplete"}, False),  # a ceiling or a content filter: its usage decides
        ({"type": "response.incomplete"}, False),
        ({"choices": []}, False),
        (None, False),
        ([], False),
    ],
)
def test_m28_an_answer_that_says_it_failed_is_recognised(body: Json, failed: bool) -> None:
    assert failed_answer(body) is failed


@pytest.mark.parametrize("status", [400, 401, 404])
def test_m28_no_reason_to_cost_less_holds_on_another_host(status: int) -> None:
    how = {"own": False, "ours": True, "free": True}
    assert least(answer(status), fault=True, **how) is Least.HOLD
    assert least(answer(status), own=False) is Least.HOLD


@pytest.mark.parametrize(
    ("url", "own"),
    [
        ("https://example.openai.azure.com", True),
        ("https://example.services.ai.azure.com", True),
        ("https://proxy.westeurope.cloudapp.azure.com", False),  # an operator's own VM
        ("https://gateway.azure-api.net", False),
    ],
)
def test_m28_only_the_azure_services_are_azures_own_host(url: str, own: bool) -> None:
    assert at_host(url, *AZURE_OPENAI) is own


@pytest.mark.parametrize(
    ("url", "own"),
    [
        ("https://bedrock-runtime.eu-west-1.amazonaws.com", True),
        ("https://bedrock-runtime-fips.us-east-1.amazonaws.com", True),
        ("https://vpce-0a1b-2c.bedrock-runtime.eu-west-1.vpce.amazonaws.com", True),
        ("https://bedrock-runtime.eu-west-1.api.aws", True),
        ("https://bedrock-runtime.cn-north-1.amazonaws.com.cn", True),
        ("https://bedrock-runtime.eu-west-1.elb.amazonaws.com", False),  # a customer's balancer
        ("https://abc.execute-api.eu-west-1.amazonaws.com", False),
        ("https://bedrock-runtime.eu-west-1.amazonaws.com.evil.test", False),
        ("https://xbedrock-runtime.eu-west-1.amazonaws.com", False),
        ("https://x.bedrock-runtime.eu-west-1.amazonaws.com", False),
        ("https://vpce-0a.x.bedrock-runtime.eu-west-1.vpce.amazonaws.com", False),
        ("https://bedrock.upstream.test", False),
    ],
)
def test_m28_a_customers_host_under_amazonaws_is_not_bedrock(url: str, own: bool) -> None:
    assert at_bedrock(url) is own


def test_m28_a_529_is_free_only_when_every_host_is_anthropics() -> None:
    home, proxy = "https://api.anthropic.com", "https://litellm.internal.example"
    both = frozenset({429, 529})
    assert promised(both, [home, home]) == both
    assert promised(both, [home, proxy]) == {429} == promised(both, [proxy])
    assert promised(frozenset(), [proxy]) == frozenset()


@pytest.mark.parametrize(
    ("name", "data"),
    [("error", '{"message": "boom"}'), ("error", "boom"), ("error", ""),
     (None, '{"object": "error"}'), (None, '[{"error": {"code": 500}}]')],
)  # fmt: skip
def test_m28_every_shape_of_an_error_event_is_recognised(name: str | None, data: str) -> None:
    assert failed_event(name, load_json(data))


@pytest.mark.parametrize("data", ["[DONE]", "", "boom", '{"choices": []}', '{"error": null}'])
def test_an_event_that_says_nothing_failed_is_not_an_error(data: str) -> None:
    assert not failed_event(None, load_json(data))
    assert not failed_event("message_delta", load_json(data))


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"status": "cancelled"}', Least.HOLD),
        (b'{"status": "canceled"}', Least.HOLD),
        (b'{"error": {"code": 1}}', Least.HOLD),
        (b'{"choices": [{"message": {"content": "an error, it failed"}}]}', Least.NOTHING),
        (b"\x00\x01 error", Least.NOTHING),
        (b"", Least.NOTHING),
    ],
)
def test_m28_a_200_is_read_for_failure(body: bytes, expected: Least) -> None:
    assert answered(UpstreamResponse(200, {}, body)) is expected


@pytest.mark.parametrize(
    ("url", "own"),
    [
        ("https://generativelanguage.googleapis.com", True),
        ("https://aiplatform.googleapis.com", True),
        ("https://europe-west4-aiplatform.googleapis.com", True),
        ("https://aiplatform.us.rep.googleapis.com", True),
        ("https://bucket.storage.googleapis.com", False),
        ("https://x.generativelanguage.googleapis.com", False),
        ("https://aiplatform.googleapis.com.evil.test", False),
        ("https://evilaiplatform.googleapis.com", False),
    ],
)
def test_m28_only_the_two_gemini_services_are_googles_own_host(url: str, own: bool) -> None:
    assert at_google(url) is own


@pytest.mark.parametrize("url", ["https://proxy.openai.com", "https://openai.com"])
def test_m28_another_host_of_openai_is_not_its_api(url: str) -> None:
    assert not at_host(url, *OPENAI)
    assert at_host("https://eu.api.openai.com", *OPENAI)


WRITTEN = [
    "https://eu.api.openai.com/v1",
    "https://eu.api.openai.com./v1",
    "https://EU.API.OpenAI.com.:443/v1/",
    "https://api.openai.com./v1",
    *(f"https://eu{d}api{d}openai{d}com/v1" for d in (chr(0x3002), chr(0xFF0E), chr(0xFF61))),
]


@pytest.mark.parametrize("url", WRITTEN)
def test_m28_m45_the_provider_host_and_its_region_are_read_the_same_way(url: str) -> None:
    """A host that has the regional price is OpenAI's own on a rejected call too, however it is
    written: the final dot of a fully qualified name, the case, IDNA's other full stops."""
    assert at_host(url, *OPENAI)
    assert url_host(url) in {"eu.api.openai.com", "api.openai.com"}
    assert residency_region("openai", url) == ("eu" if "eu" in url.lower() else None)


@pytest.mark.parametrize(
    "url",
    [
        "https://eu.api.openai.com.evil.example./v1",
        "https://api.openai.com.evil.example",
        "https://evilapi.openai.com.",
        "https://openai.com.",
        "https://[::1",
        "not a url",
    ],
)
def test_m28_m45_a_host_that_only_looks_like_openai_is_neither(url: str) -> None:
    assert not at_host(url, *OPENAI)
    assert residency_region("openai", url) is None


def test_m28_bedrock_and_google_hosts_are_read_the_same_way() -> None:
    assert at_bedrock("https://Bedrock-Runtime.us-east-1.amazonaws.com./model")
    assert at_google("https://aiplatform.googleapis.com./v1")
    assert url_host("https://user@Host.Example.:8443/p?q=a.b") == "host.example"


def test_m28_m45_a_host_with_a_percent_sign_is_lower_cased_whole() -> None:
    # `urlsplit(...).hostname` lower-cases only up to a `%`; httpx lower-cases all of it.
    url = "https://KR%.API.OPENAI.COM/v1"
    assert url_host(url) == "kr%.api.openai.com"
    assert at_host(url, *OPENAI) and residency_region("openai", url) == "kr%"
