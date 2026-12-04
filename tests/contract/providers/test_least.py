"""What each provider's answers may cost: the table of ADR-0044, one case per answer (M-28).

An answer is free only when the provider's own page says so, or when it is about our credential or
deployment. The pages and their quotes are in ADR-0044 and beside each rule in the adapters.
"""

import json
from collections.abc import Callable

import pytest

from spendgate.core.outcomes import Least
from spendgate.providers.answer_words import ABOUT_AN_ANSWER, speaks_of_answer
from spendgate.providers.anthropic import AnthropicProvider
from spendgate.providers.azure_openai import AzureOpenAIProvider
from spendgate.providers.azure_speech import AzureSpeech
from spendgate.providers.bedrock import Bedrock
from spendgate.providers.elevenlabs import ElevenLabs
from spendgate.providers.google import GoogleProvider
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import (
    AuthMode,
    CleanRequest,
    Deployment,
    Json,
    Provider,
    StreamBroken,
    UpstreamResponse,
    never_raises_least,
)
from tests.fakes.frames import eventstream_frame

CHAT, RESPONSES, MESSAGES = "/v1/chat/completions", "/v1/responses", "/v1/messages"
EMBEDDINGS, SPEECH = "/v1/embeddings", "/v1/audio/speech"
TRANSCRIPTIONS = "/v1/audio/transcriptions"
MAKE: dict[str, Callable[[], Provider]] = {
    "openai": OpenAIProvider,
    "azure_openai": AzureOpenAIProvider,
    "anthropic": AnthropicProvider,
    "google": GoogleProvider,
    "bedrock": Bedrock,
    "elevenlabs": ElevenLabs,
    "azure_speech": AzureSpeech,
}
HOME = {
    "openai": "https://api.openai.com",
    "azure_openai": "https://example.openai.azure.com",
    "anthropic": "https://api.anthropic.com",
    "google": "https://generativelanguage.googleapis.com",
    "bedrock": "https://bedrock-runtime.eu-west-1.amazonaws.com",
    "elevenlabs": "https://api.elevenlabs.io",
    "azure_speech": "https://example.cognitiveservices.azure.com",
}
ENDPOINT = {"anthropic": MESSAGES, "elevenlabs": SPEECH, "azure_speech": TRANSCRIPTIONS}
NOTHING, INPUT, HOLD = Least.NOTHING, Least.INPUT, Least.HOLD


def least_of(
    slug: str, response: UpstreamResponse, *, endpoint: str = "", base_url: str = ""
) -> Least:
    req = CleanRequest(endpoint or ENDPOINT.get(slug, CHAT), "m", {"model": "m", "input": "hi"})
    target = Deployment(slug, base_url or HOME[slug], "m", AuthMode.API_KEY)
    return MAKE[slug]().least(req, target, response)


def error(http: int, key: str = "error", **fields: Json) -> UpstreamResponse:
    return UpstreamResponse(http, {}, json.dumps({key: fields}).encode())


def aws(status: int, kind: str, message: str | None = "x") -> UpstreamResponse:
    body = {} if message is None else {"message": message}
    headers = {"x-amzn-ErrorType": f"{kind}:http://x/"}
    return UpstreamResponse(status, headers, json.dumps(body).encode())


INVALID = "ValidationException"
NOVA = "This request has been blocked by our content filters."
# A 400 that OpenAI and Azure send after the model wrote: no code, no param.
ON_DEMAND = "Invocation of model ID x.y-v1:0 with on-demand throughput isn't supported."
BEDROCK_INPUT = (
    "Schema is too complex.",
    "Invalid regex in pattern field",
    " Schema is too complex ",
)
NOVA_REFUSED = "This request has been blocked by our content filters. Please adjust your"
# How AWS words a denial (IAM user guide, troubleshoot_access-denied.html): no verdict.
IAM_DENIALS = (
    "User: x is not authorized to perform: bedrock:InvokeModel because no identity-based policy"
    " allows the bedrock:InvokeModel action",
    "with an explicit deny in a service control policy",
    "throughput",
    "outputConfig is not enabled",
)
# Anything AWS does not document as an input's message, however it is worded.
BEDROCK_HELD = (
    "",
    "Output blocked by content filtering policy",
    "The model returned the following errors: Could not finish the message because max_tokens was"
    " reached. Please try again with higher max_tokens.",
    "The model's response violated the safety guidelines.",
    "The response was moderated.",
    "Guardrail intervened on the answer.",
    "The answer was truncated: token limit reached while writing.",
    "The model returned invalid tool arguments.",
    "The model produced an invalid sequence as part of ToolUse.",
    "Salida bloqueada",
    "The generated text has been blocked by our content filters.",
    "messages.0.role: Input should be 'user'",
    "The model returned the following errors: Input is too long for requested model.",
    "Schema is too complex. The answer was lost.",
    "x Schema is too complex.",
    "Schema is too complex..",
    "The provided model identifier is invalid.",  # known from pages we could not open
    ON_DEMAND,
    "Malformed input request: x, please reformat your input and try again.",
    "Malformed input request: the answer went, please reformat your input and try again.",
    "Operation not allowed",
    f"{NOVA_REFUSED} text prompt to submit a new request.",  # documented of Nova alone
)
# A safety system's verdict or a word about an answer, in each place an error can say it.
VERDICT_WORDS = (
    *("incomplete", "classifier", "stopped", "refused", "cut short", "now cut", "reached"),
    *("policy", "safety", "safeguard", "filter", "moderation", "moderated", "blocked", "flagged"),
    *(
        "invalid_prompt",
        "violates",
        "output",
        "generation",
        "truncated",
        "unfinished",
        "interrupted",
    ),
)
VERDICTS: list[dict[str, Json]] = [
    {"code": "invalid_prompt"},
    {"code": "invalid_value", "message": "Flagged by our biology safeguards."},
    {"innererror": {"code": "ResponsibleAIPolicyViolation"}},
    {"code": "cyber_policy", "message": "x", "type": None},
]
for _word in VERDICT_WORDS:
    VERDICTS.append({"message": f"It was {_word}."})
    VERDICTS.append({"code": _word.upper()})
    VERDICTS.append({"type": f"a_{_word}_error"})
CUT_OFF = "Could not finish the message because max_tokens or model output limit was reached."
CUT_SHORT = "Could not finish the message because max_tokens was reached."


def plain(http: int, **fields: Json) -> UpstreamResponse:
    """An error that can be read and speaks of no answer, with `fields` in it."""
    body: dict[str, Json] = {"type": "invalid_request_error", "message": "Bad request."}
    return error(http, "error", **(body | fields))


# A verdict beside the error object of an answer that is otherwise a plain rejection.
BESIDE = UpstreamResponse(
    400, {}, b'{"error": {"code": "invalid_value", "message": "Bad."}, "reason": "a policy"}'
)
NAMES_THE_INPUT = (
    *("unsupported_parameter", "unsupported_value", "unknown_parameter", "invalid_type"),
    *("missing_required_parameter", "invalid_value", "string_above_max_length"),
)
OTHER_4XX = (402, 404, 405, 409, 413, 415, 422, 451)
# OpenAI and Azure answer in one shape: it must name what it rejects and speak of no answer.
WIRE: list[tuple[UpstreamResponse, Least]] = [
    *[(plain(400, code=code, param=None), INPUT) for code in NAMES_THE_INPUT],
    (plain(400, code=None, param="messages.[0].content"), INPUT),
    (plain(400, code="400", param="messages"), INPUT),
    (plain(400, code="invalid_value", param="max_output_tokens"), INPUT),  # a name is no verdict
    (BESIDE, HOLD),
    (plain(413, code="context_length_exceeded"), INPUT),
    *[(plain(st, code=None), INPUT) for st in (*OTHER_4XX, 403)],
    *[(plain(st, code=str(st)), INPUT) for st in OTHER_4XX],
    *[(plain(st, code="new_code"), HOLD) for st in (*OTHER_4XX, 403)],
    *[(plain(403, code=code), HOLD) for code in ("403", "AccessDenied")],
    *[(plain(400, code=None, param=p), HOLD) for p in (None, " ", 7)],
    (plain(400, code="new_code", param="messages"), HOLD),
    (plain(400, code="invalid_value", type="new_error"), HOLD),
    (plain(404, code=None, type="server_error"), HOLD),
    *[(error(st), HOLD) for st in OTHER_4XX],
    *[
        (plain(400, code=code, param=p, message=message), HOLD)
        for code in (None, "invalid_value")
        for p in (None, "max_tokens", "max_completion_tokens")
        for message in (CUT_OFF, CUT_SHORT)
    ],
    *[
        (plain(st, **{"param": "input", "code": None} | verdict), HOLD)
        for st in (400, 403, 404, 409, 422)
        for verdict in VERDICTS
    ],
    *[(plain(st, code=None, param="x"), HOLD) for st in (408, 424, 499)],
    (error(401, code="invalid_api_key"), NOTHING),
    (error(401, code=None), NOTHING),
    (error(404, code="model_not_found"), NOTHING),
    (error(403, code="unsupported_country_region_territory"), NOTHING),
]
# (provider, answer, what it may cost). Grouped as in ADR-0044's table.
ANSWERS: list[tuple[str, UpstreamResponse, Least]] = [
    *[(slug, answer, cost) for slug in ("openai", "azure_openai") for answer, cost in WIRE],
    ("openai", plain(400, code="context_length_exceeded"), INPUT),
    ("openai", plain(400, code="content_filter", param="prompt"), HOLD),
    ("azure_openai", error(400, code="context_length_exceeded"), NOTHING),
    (
        "azure_openai",
        error(400, code="content_filter", param="prompt", message="The response was filtered"),
        INPUT,
    ),
    ("azure_openai", error(400, code="content_filter", param=None), HOLD),
    ("azure_openai", error(400, code="content_filter", param="completion"), HOLD),
    ("azure_openai", error(403, code="content_filter", param="prompt"), HOLD),
    ("azure_openai", error(400, code="invalid_prompt", param="prompt"), HOLD),
    ("azure_openai", error(404, code="DeploymentNotFound"), NOTHING),
    ("azure_openai", error(403, code="PermissionDenied"), NOTHING),
    ("azure_openai", error(403, code="AuthenticationTypeDisabled"), NOTHING),
    # Anthropic: "Failed requests aren't charged." Google: no 4xx is billed.
    *[("anthropic", error(s, type="x"), NOTHING) for s in (400, 401, 402, 403, 404, 413)],
    *[("anthropic", error(s, type="x"), HOLD) for s in (408, 424, 499, 500)],
    *[("google", error(s, status="X"), NOTHING) for s in (400, 401, 403, 404, 413)],
    *[("google", error(s, status="X"), HOLD) for s in (408, 424, 499, 500)],
    # Bedrock publishes no rule; the model's own errors follow work.
    ("bedrock", aws(424, "ModelErrorException", "boom"), HOLD),
    ("bedrock", aws(400, "ModelErrorException", "boom"), HOLD),
    ("bedrock", aws(409, "ModelTimeoutException", "slow"), HOLD),
    *[("bedrock", aws(st, INVALID, m), INPUT) for m in BEDROCK_INPUT for st in (400, 422)],
    *[("bedrock", aws(400, "ValidationError", m), INPUT) for m in BEDROCK_INPUT[:1]],
    *[
        ("bedrock", aws(400, kind, BEDROCK_INPUT[0]), HOLD)
        for kind in ("ThrottlingException", "ServiceQuotaExceededException", "BrandNewException")
    ],
    *[("bedrock", aws(st, INVALID, m), HOLD) for m in BEDROCK_HELD for st in (400, 403, 409, 422)],
    *[("bedrock", aws(st, "BrandNewException", "x"), HOLD) for st in (400, 403, 404, 409, 422)],
    *[("bedrock", aws(403, "AccessDeniedException", m), NOTHING) for m in IAM_DENIALS],
    ("bedrock", aws(404, "ResourceNotFoundException", "x"), NOTHING),
    ("bedrock", aws(403, "ExpiredTokenException", "x"), NOTHING),
    ("bedrock", aws(403, "InvalidClientTokenId", "x"), NOTHING),
    ("bedrock", aws(404, "FTUFormNotFilled", "x"), NOTHING),
    ("bedrock", aws(403, "OptInRequired", "x"), NOTHING),  # a breaker fault since #147
    ("bedrock", aws(400, "RequestExpired", "x"), NOTHING),
    ("bedrock", aws(400, INVALID, None), HOLD),
    # ElevenLabs and Azure Speech publish no rule. Their meters (characters, audio seconds) have no
    # output side, so the hold is the input part (`test_input_part`).
    ("elevenlabs", error(400, key="detail", status="max_character_limit_exceeded"), HOLD),
    ("elevenlabs", error(400, key="detail", code="invalid_voice_settings"), HOLD),
    ("elevenlabs", error(403, key="detail", code="voice_access_denied"), HOLD),
    ("elevenlabs", error(404, key="detail", status="voice_not_found"), HOLD),
    ("elevenlabs", error(422, key="detail", code="x"), HOLD),
    ("elevenlabs", error(401, key="detail", status="invalid_api_key"), NOTHING),
    # A wrong key as the live API words it: the generic code, the reason in the legacy status. A
    # breaker fault since #147, so free on any status, as the counted codes are (ADR-0048).
    *[
        ("elevenlabs", error(403, key="detail", code="unauthorized", status=s), NOTHING)
        for s in ("invalid_api_key", "missing_permissions")
    ],
    ("elevenlabs", error(403, key="detail", code="unauthorized", status="x"), HOLD),
    ("elevenlabs", error(401, key="detail", status="quota_exceeded"), NOTHING),
    *[
        ("elevenlabs", error(401, key="detail", code=c), HOLD)
        for c in (
            "invalid_voice_id",
            "text_too_long",
            "text_too_short",
            "empty_text",
            "invalid_text",
        )
    ],
    # Nothing known of it: a wrong key in a shape we cannot read must not charge every caller. The
    # voices are the gateway account's, the help page gives the character limit for accounts that
    # are not signed in, access to a voice may depend on our plan, and no page names the next two.
    *[
        ("elevenlabs", error(401, key="detail", code=c), NOTHING)
        for c in (
            "voice_not_found",
            "max_character_limit_exceeded",
            "voice_access_denied",
            "invalid_uid",
            "voice_not_fine_tuned",
            "a_new_code",
            "unauthorized",
            "sign_in_required",
            "subscription_required",
            "forbidden",
            "insufficient_permissions",
            "insufficient_credits",
            None,
            "",
        )
    ],
    ("elevenlabs", error(401, key="detail"), NOTHING),
    ("elevenlabs", UpstreamResponse(401, {}, b"<html>no</html>"), NOTHING),
    ("elevenlabs", UpstreamResponse(401, {}, b""), NOTHING),
    ("elevenlabs", error(402, key="detail", code="insufficient_credits"), NOTHING),
    ("elevenlabs", error(403, key="detail", code="insufficient_permissions"), NOTHING),
    ("azure_speech", error(400, code="InvalidRequest"), HOLD),
    ("azure_speech", error(404, code="NotFound"), HOLD),
    ("azure_speech", error(413), HOLD),
    ("azure_speech", error(422), HOLD),
    ("azure_speech", error(401), NOTHING),
    ("azure_speech", error(403), NOTHING),
]


def _name(case: tuple[str, UpstreamResponse, Least]) -> str:
    slug, response, expected = case
    kind = response.headers.get("x-amzn-ErrorType", "").split(":")[0]
    return f"{slug}-{response.status}-{kind or response.body.decode()}-{expected}"


@pytest.mark.parametrize(("slug", "response", "expected"), ANSWERS, ids=map(_name, ANSWERS))
def test_m28_every_answer_costs_what_its_provider_documents(
    slug: str, response: UpstreamResponse, expected: Least
) -> None:
    assert least_of(slug, response) is expected


@pytest.mark.parametrize("slug", MAKE)
@pytest.mark.parametrize("status", range(400, 600))
def test_m28_a_code_nobody_knows_is_free_only_where_every_4xx_is(slug: str, status: int) -> None:
    """A code a provider invents tomorrow cannot show that no output was made: the hold."""
    response = UpstreamResponse(status, {}, b'{"error": {"code": "new", "type": "new"}}')
    ours = {"anthropic": range(400, 500), "google": range(400, 500), "azure_speech": (401, 403)}
    if status >= 500 or status in (408, 424, 429, 499):
        expected = HOLD
    elif status in ours.get(slug, (401,)):
        expected = NOTHING
    else:
        expected = HOLD
    assert least_of(slug, response) is expected


BLOCKED = "The response was filtered due to the prompt triggering content management policy."
SAYS_COMPLETION: list[dict[str, Json]] = [
    {"content_filters": [{"source_type": "completion", "blocked": True}]},
    {"content_filters": [{"source_type": "prompt"}, {"source_type": "response"}]},
    {"content_filters": {"source_type": "other"}},
    {"content_filters": [{"source_type": None}]},
    {"innererror": {"content_filter_result": {"source_type": "answer"}}},
    {"innererror": {"code": "OutputFiltered"}},
    {"innererror": {"content_filter_completion": {}}},
    {"detail": "the generated Completion was cut"},
]


@pytest.mark.parametrize("extra", [{}, *SAYS_COMPLETION], ids=json.dumps)
@pytest.mark.parametrize("top", [False, True])
@pytest.mark.parametrize("endpoint", [CHAT, RESPONSES])
def test_m28_a_filtered_prompt_is_the_input_part_unless_the_body_speaks_of_an_output(
    extra: dict[str, Json], top: bool, endpoint: str
) -> None:
    """The bodies Microsoft documents (chat names `param`, Responses does not), and the same with a
    sign of a completion in the error, beside it or inside it."""
    inner: dict[str, Json] = {"code": "content_filter", "message": BLOCKED}
    if endpoint == CHAT:
        inner["param"] = "prompt"
    body: dict[str, Json] = {"error": inner if top else inner | extra} | (extra if top else {})
    answer = UpstreamResponse(400, {}, json.dumps(body).encode())
    assert least_of("azure_openai", answer, endpoint=endpoint) is (HOLD if extra else INPUT)


@pytest.mark.parametrize(
    "message",
    ["", "x", "It was filtered", f"No. {BLOCKED}", "The response was filtered", None, 7, [BLOCKED]],
)
def test_m28_a_bare_responses_refusal_needs_the_documented_message(message: Json) -> None:
    bare = error(400, code="content_filter", message=message)
    assert least_of("azure_openai", bare, endpoint=RESPONSES) is HOLD
    named = error(400, code="content_filter", message=BLOCKED)
    assert least_of("azure_openai", named, endpoint=RESPONSES) is INPUT
    assert least_of("azure_openai", named, endpoint=CHAT) is HOLD  # chat's names its `param`
    other = error(400, code="content_filter", message=BLOCKED, param="completion")
    assert least_of("azure_openai", other, endpoint=RESPONSES) is HOLD


UNREADABLE_BODIES = [
    b"", b"<html>", b"\xff", b"[]", b"null", b"{}", b'{"error": null}', b'{"error": "text"}',
    b'{"error": {}}', b'{"error": {"code": 7}}', b'[{"error": {"code": "cyber_policy"}}]',
    b'{"code": "cyber_policy", "message": "x"}',
]  # fmt: skip


@pytest.mark.parametrize("slug", ["openai", "azure_openai", "bedrock"])
@pytest.mark.parametrize("status", [400, 402, 403, 404, 405, 409, 413, 415, 422, 451])
@pytest.mark.parametrize("body", UNREADABLE_BODIES)
def test_m28_an_error_nobody_can_read_is_never_cheaper_than_one_we_can(
    slug: str, status: int, body: bytes
) -> None:
    assert least_of(slug, UpstreamResponse(status, {}, body)) is HOLD


# Every answer that costs nothing by our reading: its status, its code or its length.
FREE_ANSWERS: list[tuple[str, int, dict[str, Json]]] = [
    ("openai", 401, {"code": "invalid_api_key"}), ("openai", 401, {}),
    ("openai", 404, {"code": "model_not_found"}),
    ("openai", 403, {"code": "unsupported_country_region_territory"}),
    ("azure_openai", 400, {"code": "context_length_exceeded"}), ("azure_openai", 401, {}),
    ("azure_openai", 404, {"code": "DeploymentNotFound"}),
    ("azure_openai", 403, {"code": "PermissionDenied"}),
    ("azure_speech", 401, {}), ("azure_speech", 403, {}),
    ("elevenlabs", 401, {}),
]  # fmt: skip


@pytest.mark.parametrize("word", VERDICT_WORDS)
@pytest.mark.parametrize(("slug", "status", "fields"), FREE_ANSWERS)
def test_m28_no_answer_that_speaks_of_an_answer_is_free(
    slug: str, status: int, fields: dict[str, Json], word: str
) -> None:
    """Whatever makes it free by our reading: a 401, a fault code, an input too long."""
    quiet = UpstreamResponse(
        status, {}, json.dumps({"error": fields | {"message": "Bad."}}).encode()
    )
    assert least_of(slug, quiet) is NOTHING
    said = {"error": fields | {"message": f"It was {word}."}}
    assert least_of(slug, UpstreamResponse(status, {}, json.dumps(said).encode())) is HOLD
    page = f"<html>It was {word}.</html>".encode()
    assert least_of(slug, UpstreamResponse(status, {}, page)) is HOLD


@pytest.mark.parametrize("word", VERDICT_WORDS)
@pytest.mark.parametrize(
    ("status", "kind"),
    [(401, "x"), (403, "AccessDeniedException"), (404, "ResourceNotFoundException"),
     (403, "InvalidClientTokenId"), (400, "RequestExpired"), (404, "FTUFormNotFilled")],
)  # fmt: skip
def test_m28_no_bedrock_fault_that_speaks_of_an_answer_is_free(
    status: int, kind: str, word: str
) -> None:
    assert least_of("bedrock", aws(status, kind, "Bad.")) is NOTHING
    assert least_of("bedrock", aws(status, kind, f"It was {word}.")) is HOLD


@pytest.mark.parametrize("code", ["quota_exceeded", "invalid_api_key", "insufficient_permissions"])
@pytest.mark.parametrize("word", VERDICT_WORDS)
def test_m28_no_elevenlabs_code_that_speaks_of_an_answer_is_free(code: str, word: str) -> None:
    assert least_of("elevenlabs", error(403, key="detail", status=code, message="Bad.")) is NOTHING
    said = error(403, key="detail", status=code, message=f"The audio was {word}.")
    assert least_of("elevenlabs", said) is HOLD


@pytest.mark.parametrize(
    "answer",
    ["The generated text was filtered", "The response was filtered. The answer was cut off",
     f"{BLOCKED} The text was truncated.", "x The response was filtered", ""],
)  # fmt: skip
def test_m28_a_refused_chat_prompt_is_worded_as_documented(answer: str) -> None:
    said = error(400, code="content_filter", param="prompt", message=answer)
    assert least_of("azure_openai", said, endpoint=CHAT) is HOLD


@pytest.mark.parametrize(
    "message", ["The response was filtered", "The response was filtered.", BLOCKED]
)
def test_m28_the_documented_refusals_of_a_chat_prompt_are_the_input_part(message: str) -> None:
    said = error(400, code="content_filter", param="prompt", message=message)
    assert least_of("azure_openai", said, endpoint=CHAT) is INPUT


HONEST = [
    (
        "unsupported_parameter",
        "max_tokens",
        "'max_tokens' is not supported. Use 'max_completion_tokens'.",
    ),
    ("invalid_value", "max_output_tokens", "Invalid 'max_output_tokens': expected a value >= 16."),
    ("invalid_value", "input", "Supported values are: 'output_text' and 'refusal'."),
    ("invalid_value", "input", "Invalid value: 'function_call_output'."),
    (None, "input", "No tool output found for function call call_abc."),
    (None, "messages", "'tool_calls' must be followed by tool messages."),
]


@pytest.mark.parametrize(("code", "param", "message"), HONEST)
def test_m28_the_name_of_a_field_is_no_word_about_an_answer(
    code: Json, param: str, message: str
) -> None:
    for slug in ("openai", "azure_openai"):
        assert least_of(slug, plain(400, code=code, param=param, message=message)) is INPUT
        lost = f"{message} The answer was truncated."
        assert least_of(slug, plain(400, code=code, param=param, message=lost)) is HOLD


GEMINI, VERTEX = HOME["google"], "https://europe-west4-aiplatform.googleapis.com"
# Common errors that speak of an output or a policy, from a provider that bills no failed request.
DOCUMENTED_FREE: list[tuple[str, str, int, str, str]] = [
    (
        "anthropic",
        HOME["anthropic"],
        400,
        "invalid_request_error",
        "max_tokens: 200000 > 128000, which is the maximum allowed number of output tokens",
    ),
    (
        "anthropic",
        HOME["anthropic"],
        400,
        "invalid_request_error",
        "Output blocked by content filtering policy",
    ),
    ("anthropic", HOME["anthropic"], 401, "authentication_error", "blocked by policy"),
    ("anthropic", HOME["anthropic"], 403, "permission_error", "blocked by an organization policy"),
    ("anthropic", HOME["anthropic"], 404, "not_found_error", "the output model is gone"),
    ("anthropic", HOME["anthropic"], 413, "request_too_large", "cut the request"),
    *[
        ("google", host, status, name, message)
        for host in (GEMINI, VERTEX)
        for status, name, message in (
            (400, "INVALID_ARGUMENT", "The output token limit must be at most 65536."),
            (400, "FAILED_PRECONDITION", "Blocked by your organization's policy."),
            (401, "UNAUTHENTICATED", "The request was refused."),
            (403, "PERMISSION_DENIED", "Blocked by a policy."),
            (404, "NOT_FOUND", "The model does not generate text."),
        )
    ],
]


@pytest.mark.parametrize(("slug", "host", "status", "kind", "message"), DOCUMENTED_FREE)
def test_m28_what_a_provider_documents_as_never_billed_stays_free_whatever_it_says(
    slug: str, host: str, status: int, kind: str, message: str
) -> None:
    """Anthropic: "Failed requests aren't charged." Google: 4xx "Not billed"; "charged only for
    requests that return a 200". The words matter only where free is our own reading."""
    inner: dict[str, Json] = {"type": kind, "status": kind, "message": message}

    def said(http: int, **beside: Json) -> UpstreamResponse:
        return UpstreamResponse(http, {}, json.dumps({"error": inner, **beside}).encode())

    assert speaks_of_answer(said(status))  # it would cost the hold anywhere else
    assert least_of(slug, said(status), base_url=host) is NOTHING
    assert least_of(slug, said(status), base_url="https://litellm.internal.example") is HOLD
    assert least_of(slug, said(status, usage={"input_tokens": 1}), base_url=host) is HOLD
    assert least_of(slug, said(status, usageMetadata={}), base_url=host) is HOLD
    for late in (408, 424, 499, 500, 503):
        assert least_of(slug, said(late), base_url=host) is HOLD


TWO_PART = (
    "This model's maximum context length is 128000 tokens. However, you requested 130000 tokens"
    " (125000 in the messages, 5000 in the completion). Please reduce the length of the messages"
    " or completion."
)
TOO_LARGE = (
    "max_tokens is too large: 5000. This model supports at most 4096 completion tokens, whereas"
    " you provided 5000."
)
WHO = (
    "User: arn:aws:sts::123456789012:assumed-role/content-moderation-prod/filter is not authorized"
)
WHAT = "to perform: bedrock:InvokeModel on resource: arn:aws:bedrock:eu-west-1::foundation-model/x"
KINDS = ("identity-based", "resource-based", "session", "service control", "resource control",
         "VPC endpoint", "role trust")  # fmt: skip
SCP = "arn:aws:organizations::123456789012:policy/o-x/service_control_policy/p-x"
# Common errors of honest callers and operators, and what each costs. The wordings are general
# knowledge but for AWS's denials (IAM user guide, troubleshoot_access-denied.html).
COMMON: list[tuple[str, UpstreamResponse, Least]] = [
    ("openai", plain(400, code="context_length_exceeded", message=TWO_PART), INPUT),
    ("azure_openai", plain(400, code="context_length_exceeded", message=TWO_PART), NOTHING),
    *[(slug, plain(400, code="invalid_value", param="max_tokens", message=TOO_LARGE), INPUT)
      for slug in ("openai", "azure_openai")],
    *[(slug, plain(400, code=code, param="temperature", message="Out of range."), HOLD)
      for slug in ("openai", "azure_openai")
      for code in ("decimal_above_max_value", "integer_below_min_value", "invalid_json_schema")],
    *[("bedrock", aws(403, "AccessDeniedException", f"{WHO} {WHAT} {why}"), NOTHING)
      for kind in KINDS
      for why in (f"because no {kind} policy allows the bedrock:InvokeModel action",
                  f"with an explicit deny in a {kind} policy",
                  f"with an explicit deny in an {kind} policy: {SCP}",
                  f"with an explicit deny in the {kind} policy")],
    ("bedrock", aws(403, "AccessDeniedException",
        f"{WHO} {WHAT} because no permissions boundary allows the action"), NOTHING),
    ("bedrock", aws(403, "AccessDeniedException",
        f"{WHO} {WHAT} with an explicit deny in a permissions boundary: {SCP}"), NOTHING),
    ("bedrock", aws(403, "AccessDeniedException",
        "Your AWS Marketplace subscription for this model cannot be completed at this time."),
     NOTHING),
    ("bedrock", aws(404, "ResourceNotFoundException", f"No such model: {SCP}"), NOTHING),
    ("bedrock", aws(403, "AccessDeniedException", f"{WHO} {WHAT}. The output was lost."), HOLD),
    ("bedrock", aws(403, "AccessDeniedException", "blocked by a usage policy"), HOLD),
]  # fmt: skip
CUT_OFFS = [
    "max_completion_tokens was reached.", "max_output_tokens was reached before an answer.",
    "Could not complete the message.", "We cannot complete the response.", "It is incomplete.",
    "Failed to complete the answer.", "The completion was cut short.", "The completion ended.",
    "All completion tokens were spent on reasoning.", "The completion hit its limit.",
    "Only part of the completion is there.", "We were unable to complete your request.",
    "The request completed partially.", "An error occurred in the completion.",
    "The completion failed.", "completion_tokens exceeded", "It ended its completion early.",
    "4096 completion tokens were used.", "The response cannot be completed at this time.",
    "It failed after 900 in the completion.", "Reduce the completion.",
    "The model ended early (900 in the completion).",
    "Decoding was aborted: you requested 130000 tokens (125000 in the messages, 5000 in the"
    " completion).",
    "This model supports at most 4096 completion tokens and all of them were used.",
    "Reasoning used everything. Please reduce the length of the messages or completion.",
    f"Decoding was aborted. {TWO_PART}", f"{TWO_PART} It ended early.",
    f"Reasoning used everything. {TOO_LARGE}",
    "Decoding ended. Your AWS Marketplace subscription for this model cannot be completed at this"
    " time.",
    "The token limit was reached.", "You have reached your token limit.", "The limit was reached.",
    "You have reached your limit.", "Your account has reached its token limit.",
    "Your account has reached its maximum context length.", "The answer reached its limit.",
    "max_tokens was reached.", "The model reached the usage limit.",
    "Your answer has reached its limit.",
    "You have reached your usage limit after 4096 tokens.",
    "Decoding was aborted. You have reached your quota.",
    "You have reached your quota. The model ended early.",
]  # fmt: skip


@pytest.mark.parametrize(("slug", "response", "cost"), COMMON)
def test_m28_common_errors_cost_what_the_rule_says(
    slug: str, response: UpstreamResponse, cost: Least
) -> None:
    assert least_of(slug, response) is cost


@pytest.mark.parametrize(
    "message", ["You have reached your quota.", "Your account has reached its limit."]
)
@pytest.mark.parametrize(
    ("slug", "status", "body", "cost"),
    [
        ("openai", 401, {"error": {"code": "x"}}, NOTHING),
        ("openai", 404, {"error": {"code": "model_not_found"}}, NOTHING),
        ("azure_openai", 401, {"error": {"code": "401"}}, NOTHING),
        ("azure_speech", 401, {"error": {"code": "401"}}, NOTHING),
        ("elevenlabs", 401, {"detail": {"status": "quota_exceeded"}}, NOTHING),
        ("bedrock", 403, {}, NOTHING),
        ("anthropic", 400, {"error": {}}, NOTHING),
        ("google", 403, {"error": {}}, NOTHING),
        ("openai", 403, {"error": {"type": "invalid_request_error"}}, INPUT),
        ("openai", 400, {"error": {"code": "invalid_value", "param": "x"}}, INPUT),
        ("openai", 400, {"error": {}}, HOLD),
    ],
)
def test_m28_an_account_limit_costs_what_the_same_error_costs_without_its_text(
    slug: str, status: int, body: dict[str, dict[str, str]], cost: Least, message: str
) -> None:
    kind = {"x-amzn-ErrorType": "AccessDeniedException"} if slug == "bedrock" else {}
    for said, want in ((message, cost), ("Bad.", cost), ("max_tokens was reached.", HOLD)):
        full: dict[str, object] = {k: v | {"message": said} for k, v in body.items()}
        full = full or {"message": said}
        answered = UpstreamResponse(status, kind, json.dumps(full).encode())
        free = slug in ("anthropic", "google")
        assert least_of(slug, answered) is (NOTHING if free else want)


@pytest.mark.parametrize("message", CUT_OFFS)
@pytest.mark.parametrize("slug", ["openai", "azure_openai"])
@pytest.mark.parametrize("code", ["invalid_value", "context_length_exceeded"])
def test_m28_an_answer_that_was_cut_off_is_caught(slug: str, message: str, code: str) -> None:
    said = plain(400, code=code, param="max_completion_tokens", message=message)
    assert least_of(slug, said) is HOLD
    assert least_of("bedrock", aws(403, "AccessDeniedException", message)) is HOLD


NOVA_MODELS = ["amazon.nova-pro-v1:0", "eu.amazon.nova-lite-v1:0"]
OTHERS = ["anthropic.claude-haiku-5-5", "eu.anthropic.claude-x", "xamazon.nova-pro", "m",
          "arn:aws:bedrock:eu-west-1:1:application-inference-profile/amazon.nova-pro"]  # fmt: skip


def bedrock_least(model: str, response: UpstreamResponse) -> Least:
    target = Deployment("bedrock", HOME["bedrock"], model, AuthMode.SIGV4)
    return Bedrock().least(CleanRequest(CHAT, "m", {}), target, response)


@pytest.mark.parametrize("what", ["text prompt", "input image", "input video", "answer"])
def test_m28_novas_documented_refusals_count_for_nova_alone(what: str) -> None:
    refused = aws(400, INVALID, f"{NOVA_REFUSED} {what} to submit a new request.")
    for model in NOVA_MODELS:
        assert bedrock_least(model, refused) is (HOLD if what == "answer" else INPUT)
        assert bedrock_least(model, aws(400, INVALID, NOVA_REFUSED)) is HOLD
        longer = f"{NOVA_REFUSED} {what} to submit a new request. The answer was cut."
        assert bedrock_least(model, aws(400, INVALID, longer)) is HOLD
    assert {bedrock_least(model, refused) for model in OTHERS} == {HOLD}
    if what != "answer":
        for status in (408, 424, 499, 500, 429):
            late = aws(status, INVALID, f"{NOVA_REFUSED} {what} to submit a new request.")
            assert {bedrock_least(model, late) for model in NOVA_MODELS} == {HOLD}
    for kind in ("ThrottlingException", "BrandNewException"):
        other = aws(400, kind, f"{NOVA_REFUSED} {what} to submit a new request.")
        assert {bedrock_least(model, other) for model in NOVA_MODELS} == {HOLD}


@pytest.mark.parametrize("word", ABOUT_AN_ANSWER)
def test_m28_a_nova_refusal_that_speaks_of_an_answer_elsewhere_is_the_hold(word: str) -> None:
    said = f"{NOVA_REFUSED} text prompt to submit a new request."
    for beside in ({"detail": f"it {word}x"}, {"x": [{"y": f"it {word}x"}]}, {f"a{word}": 1}):
        body = json.dumps({"message": said} | beside).encode()
        headers = {"x-amzn-ErrorType": INVALID}
        assert bedrock_least(NOVA_MODELS[0], UpstreamResponse(400, headers, body)) is HOLD
    quiet = json.dumps({"message": said, "detail": "blocked by policy"}).encode()
    headers = {"x-amzn-ErrorType": INVALID}
    assert bedrock_least(NOVA_MODELS[0], UpstreamResponse(400, headers, quiet)) is INPUT


def test_m28_a_nova_answer_whose_output_was_filtered_is_charged_its_usage() -> None:
    """AWS: "a successful response is returned, and its structure contains an error field"."""
    said = "The generated text has been blocked by our content filters."
    usage: Json = {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}

    def filtered(error: Json, usage: Json) -> UpstreamResponse:
        return UpstreamResponse(200, {}, json.dumps({"error": error, "usage": usage}).encode())

    for model in NOVA_MODELS:
        assert bedrock_least(model, filtered(said, usage)) is NOTHING
        assert bedrock_least(model, filtered(said, None)) is HOLD
        assert bedrock_least(model, filtered(said, {"inputTokens": 10})) is HOLD
        assert bedrock_least(model, filtered("Something else failed.", usage)) is HOLD
    assert {bedrock_least(model, filtered(said, usage)) for model in OTHERS} == {HOLD}


@pytest.mark.parametrize(
    "base_url", ["https://litellm.internal.example", "https://x.upstream.test"]
)
@pytest.mark.parametrize(("slug", "response", "expected"), ANSWERS, ids=map(_name, ANSWERS))
def test_m28_no_promise_covers_another_host(
    slug: str, response: UpstreamResponse, expected: Least, base_url: str
) -> None:
    """A proxy or another cloud behind `base_url` may have paid for work before it answered: every
    row of the table, the 401s, the deployment codes and Azure's filtered prompt included."""
    assert least_of(slug, response, base_url=base_url) is HOLD, expected


@pytest.mark.parametrize(
    "base_url",
    ["https://aiplatform.googleapis.com", "https://europe-west4-aiplatform.googleapis.com",
     "https://aiplatform.us.rep.googleapis.com"],
)  # fmt: skip
def test_m28_vertex_hosts_are_googles_own(base_url: str) -> None:
    assert least_of("google", error(400, status="INVALID_ARGUMENT"), base_url=base_url) is NOTHING


@pytest.mark.parametrize("slug", MAKE)
def test_m28_usage_on_an_error_is_the_hold_at_every_provider(slug: str) -> None:
    body = {"error": {"type": "authentication_error", "code": "invalid_api_key"}, "usage": {}}
    assert least_of(slug, UpstreamResponse(401, {}, json.dumps(body).encode())) is HOLD


@pytest.mark.parametrize("endpoint", [CHAT, RESPONSES, EMBEDDINGS, SPEECH, TRANSCRIPTIONS])
def test_m28_a_filtered_prompt_is_the_input_only_where_the_filter_reads_a_prompt(
    endpoint: str,
) -> None:
    """A transcription's filter may act on the transcript, which Azure has then generated."""
    said = "The response was filtered"
    filtered = error(400, code="content_filter", param="prompt", message=said)
    expected = INPUT if endpoint in (CHAT, RESPONSES) else HOLD
    assert least_of("azure_openai", filtered, endpoint=endpoint) is expected


@pytest.mark.parametrize("slug", MAKE)
@pytest.mark.parametrize("body", [b"", b"\xff", b"[]", b"null", b'{"error": "text"}', b"[" * 9999])
def test_m28_an_unreadable_error_body_lowers_nothing(slug: str, body: bytes) -> None:
    expected = NOTHING if slug in ("anthropic", "google") else HOLD  # free by status alone
    assert least_of(slug, UpstreamResponse(400, {}, body)) is expected


# --- answers that start as a success ---------------------------------------------------------


@pytest.mark.parametrize("slug", MAKE)
def test_m28_a_success_is_left_to_its_usage(slug: str) -> None:
    assert least_of(slug, UpstreamResponse(200, {}, b'{"usage": {}, "error": null}')) is NOTHING


@pytest.mark.parametrize("slug", ["openai", "azure_openai"])
@pytest.mark.parametrize("endpoint", [CHAT, RESPONSES, EMBEDDINGS, TRANSCRIPTIONS])
@pytest.mark.parametrize(
    "body",
    [{"status": "failed"}, {"status": "cancelled"}, {"error": {"code": "x"}}, {"object": "error"}],
)
def test_m28_a_200_that_says_it_failed_is_at_least_the_hold(
    slug: str, body: dict[str, Json], endpoint: str
) -> None:
    usage: Json = {"input_tokens": 0, "output_tokens": 0}
    response = UpstreamResponse(200, {}, json.dumps(body | {"usage": usage}).encode())
    assert least_of(slug, response, endpoint=endpoint) is HOLD


@pytest.mark.parametrize("slug", ["anthropic", "google", "bedrock", "azure_speech"])
def test_m28_a_200_with_an_error_object_is_at_least_the_hold(slug: str) -> None:
    assert least_of(slug, UpstreamResponse(200, {}, b'{"error": {"code": 503}}')) is HOLD


@pytest.mark.parametrize("slug", ["openai", "azure_openai", "elevenlabs"])
def test_audio_bytes_that_spell_error_are_still_a_success(slug: str) -> None:
    """A speech answer is audio: it has no body to say that it failed."""
    audio = UpstreamResponse(200, {}, b'{"error": {"code": 503}}')
    assert least_of(slug, audio, endpoint=SPEECH) is NOTHING


def sse(payload: object, event: str | None = None) -> bytes:
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(payload)}\n\n".encode()


_CHAT_USAGE = sse({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
_FILTERED = sse({"choices": [{"index": 0, "delta": {}, "finish_reason": "content_filter"}]})
_RESPONSE = {"status": "failed", "usage": {"input_tokens": 1, "output_tokens": 0}}
_INCOMPLETE = {"status": "incomplete", "usage": {"input_tokens": 1, "output_tokens": 0}}
_DELTA = {"type": "message_delta", "delta": {"stop_reason": "refusal"},
          "usage": {"input_tokens": 10, "output_tokens": 0}}  # fmt: skip
_OVERLOADED = {"type": "error", "error": {"type": "overloaded_error", "message": "x"}}
_GEMINI = {"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": "SAFETY"}],
           "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 1}}  # fmt: skip
_ANTHROPIC_START = sse({"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
                       "message_start")  # fmt: skip
_BEDROCK_USAGE = eventstream_frame(
    "metadata", {"usage": {"inputTokens": 10, "outputTokens": 1, "totalTokens": 11}}
)
# (provider, endpoint, stream, may cost). Error events come before and after the usage.
STREAMS: dict[str, tuple[str, str, bytes, Least]] = {
    "chat_filtered": ("azure_openai", CHAT, _FILTERED + _CHAT_USAGE, NOTHING),
    "chat_error_last": ("openai", CHAT, _CHAT_USAGE + sse({"error": {"code": "x"}}), HOLD),
    "chat_error_first": ("azure_openai", CHAT, sse({"error": {"code": "x"}}) + _CHAT_USAGE, HOLD),
    "responses_failed": (
        "openai", RESPONSES, sse({"type": "response.failed", "response": _RESPONSE}), HOLD,
    ),
    "responses_filtered": (
        "openai", RESPONSES, sse({"type": "response.incomplete", "response": _INCOMPLETE}), NOTHING,
    ),
    "responses_error": (
        "azure_openai", RESPONSES,
        sse({"type": "error", "error": {"type": "user_error", "code": "x"}}, "error"), HOLD,
    ),
    "anthropic_refusal": ("anthropic", MESSAGES, sse(_DELTA, "message_delta"), NOTHING),
    "anthropic_error": (
        "anthropic", MESSAGES, sse(_DELTA, "message_delta") + sse(_OVERLOADED, "error"), HOLD,
    ),
    "chat_named_error": ("openai", CHAT, _CHAT_USAGE + sse({"message": "boom"}, "error"), HOLD),
    "chat_text_error": (
        "azure_openai", CHAT, _CHAT_USAGE + b"event: error\ndata: boom\n\n", HOLD,
    ),
    "chat_object_error": ("openai", CHAT, _CHAT_USAGE + sse({"object": "error"}), HOLD),
    "chat_list_error": ("openai", CHAT, _CHAT_USAGE + sse([{"error": {"code": 500}}]), HOLD),
    "anthropic_error_first": (
        "anthropic", MESSAGES, sse(_OVERLOADED, "error") + _ANTHROPIC_START
        + sse(_DELTA, "message_delta"), HOLD,
    ),
    "anthropic_unnamed_error": (
        "anthropic", MESSAGES, sse(_DELTA, "message_delta") + sse(_OVERLOADED), HOLD,
    ),
    "gemini_error_first": ("google", CHAT, sse({"error": {"code": 503}}) + sse(_GEMINI), HOLD),
    "gemini_error_then_noise": (
        "google", CHAT, sse({"error": {"code": 503}}) + b"data: [DONE]\n\n" + sse(_GEMINI), HOLD,
    ),
    "anthropic_error_then_noise": (
        "anthropic", MESSAGES, sse(_OVERLOADED, "error") + b"data: x\n\n"
        + sse(_DELTA, "message_delta"), HOLD,
    ),
    "gemini_named_object": ("google", CHAT, sse(_GEMINI) + sse({"message": "x"}, "error"), HOLD),
    "gemini_list_error": ("google", CHAT, sse(_GEMINI) + sse([{"error": {"code": 503}}]), HOLD),
    "gemini_named_error": (
        "google", CHAT, sse(_GEMINI) + b"event: error\ndata: boom\n\n", HOLD,
    ),
    "gemini_safety": ("google", CHAT, sse(_GEMINI), NOTHING),
    "gemini_error": ("google", CHAT, sse(_GEMINI) + sse({"error": {"code": 503}}), HOLD),
    **{
        f"gemini_{name}": ("google", CHAT, sse(_GEMINI) + sse(body), HOLD)
        for name, body in {
            "object": {"object": "error"},
            "type": {"type": "error"},
            "status": {"status": "failed"},
        }.items()
    },
    "anthropic_misnamed": (
        "anthropic", MESSAGES, sse(_DELTA, "message_delta") + sse(_OVERLOADED, "ping"), HOLD,
    ),
    **{
        f"anthropic_{name}": (
            "anthropic", MESSAGES,
            sse(_DELTA, "message_delta") + sse(body, event), HOLD,
        )
        for name, event, body in (
            ("failed", "failed", {"m": 1}), ("dotted", "response.failed", {"m": 1}),
            ("cancelled", "cancelled", {"m": 1}), ("ping_type", "ping", {"type": "failed"}),
            ("ping_status", "ping", {"status": "failed"}),
        )
    },
    "anthropic_mentions_it": (
        "anthropic", MESSAGES,
        sse({"delta": {"text": 'an "error" it said'}}, "content_block_delta")
        + sse(_DELTA, "message_delta"), NOTHING,
    ),
    "chat_dotted_name": ("openai", CHAT, _CHAT_USAGE + sse({"m": 1}, "response.error"), HOLD),
    "responses_cancelled": (
        "openai", RESPONSES, sse({"type": "response.cancelled", "response": _RESPONSE}), HOLD,
    ),
    "bedrock_ok": ("bedrock", CHAT, _BEDROCK_USAGE, NOTHING),
    "bedrock_error": (
        "bedrock", CHAT,
        _BEDROCK_USAGE + eventstream_frame("modelStreamErrorException", {}, kind="exception"), HOLD,
    ),
}  # fmt: skip


@pytest.mark.parametrize("case", STREAMS)
def test_m28_a_stream_with_an_error_event_is_at_least_the_hold(case: str) -> None:
    slug, endpoint, wire, expected = STREAMS[case]
    relay = MAKE[slug]().relay(CleanRequest(endpoint, "m", {"stream": True}, stream=True))
    relay.feed(wire)
    assert relay.least() is expected


def test_m28_an_adapter_that_cannot_read_an_answer_says_the_hold() -> None:
    class Choking(OpenAIProvider):
        @never_raises_least
        def least(
            self, req: CleanRequest, deployment: Deployment, response: UpstreamResponse
        ) -> Least:
            raise RecursionError("hostile nesting")

    target = Deployment("openai", HOME["openai"], "m")
    assert Choking().least(CleanRequest(CHAT, "m", {}), target, error(401)) is HOLD


def test_m28_a_bedrock_error_frame_after_the_usage_is_at_least_the_hold() -> None:
    """`:message-type: error` is neither an event nor an exception: the stream breaks there."""
    relay = Bedrock().relay(CleanRequest(CHAT, "m", {"stream": True}, stream=True))
    relay.feed(_BEDROCK_USAGE)
    assert relay.least() is NOTHING
    with pytest.raises(StreamBroken):
        relay.feed(eventstream_frame("InternalError", {}, kind="error"))
    assert relay.usage() is not None and relay.least() is HOLD


def test_m28_framing_that_breaks_without_an_error_frame_leaves_the_usage() -> None:
    relay = Bedrock().relay(CleanRequest(CHAT, "m", {"stream": True}, stream=True))
    relay.feed(_BEDROCK_USAGE)
    with pytest.raises(StreamBroken):
        relay.feed(eventstream_frame("x", {}, kind="unheard-of"))
    assert relay.least() is NOTHING
