"""Provider answers seen live on 2026-12-04, read for the shared circuit breaker (ADR-0033, #147).

Each was drawn by a request that costs nothing: a key that does not exist, a model name that does
not exist, or a model sent to an endpoint it is not served on. The bodies are as the providers sent
them, except that request ids, the echoed key and a signature hash are replaced with placeholders.
Only the headers the adapters read are kept. Answers built from a documented shape, for codes no
free request can draw, are in each provider's `test_responses.py`.
"""

import json
from collections.abc import Callable

import pytest

from spendgate.providers.anthropic import AnthropicProvider
from spendgate.providers.bedrock import Bedrock
from spendgate.providers.elevenlabs import ElevenLabs
from spendgate.providers.google import GoogleProvider
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import Provider, UpstreamResponse

JSON = {"content-type": "application/json"}


def openai(message: str, code: str | None, param: str | None = None) -> bytes:
    error = {"message": message, "type": "invalid_request_error", "param": param, "code": code}
    return json.dumps({"error": error}).encode()


def aws(kind: str) -> dict[str, str]:
    return JSON | {
        "x-amzn-errortype": f"{kind}:http://internal.amazon.com/coral/com.amazon.coral.service/"
    }


def eleven(detail: dict[str, str]) -> bytes:
    return json.dumps({"detail": detail}).encode()


GOOGLE_BAD_KEY = {
    "error": {
        "code": 400,
        "message": "API key not valid. Please pass a valid API key.",
        "status": "INVALID_ARGUMENT",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "API_KEY_INVALID",
                "domain": "googleapis.com",
                "metadata": {"service": "generativelanguage.googleapis.com"},
            },
            {
                "@type": "type.googleapis.com/google.rpc.LocalizedMessage",
                "locale": "en-US",
                "message": "API key not valid. Please pass a valid API key.",
            },
        ],
    }
}


def google_missing(model: str) -> bytes:
    message = (
        f"models/{model} is not found for API version v1beta, or is not supported for "
        "generateContent. Call ModelService.ListModels to see the list of available models and "
        "their supported methods."
    )
    return json.dumps({"error": {"code": 404, "message": message, "status": "NOT_FOUND"}}).encode()


NO_REQUEST_ID = "0" * 32

# (adapter, what was sent, status, headers, body, counts towards the breaker)
RECORDED: list[tuple[Callable[[], Provider], str, int, dict[str, str], bytes, bool]] = [
    # POST /v1/chat/completions
    (OpenAIProvider, "a key that does not exist", 401, {"content-type": "text/plain"},
     openai("Incorrect API key provided: sk-proj-********0000. You can find your API key at "
            "https://platform.openai.com/account/api-keys.", "invalid_api_key"), True),
    (OpenAIProvider, "a model name that does not exist", 404, JSON,
     openai("The model `spendgate-no-such-model` does not exist or you do not have access "
            "to it.", "model_not_found"), True),
    (OpenAIProvider, "a retired model (o1-pro)", 404, JSON,
     openai("The model `o1-pro` has been deprecated, learn more here: "
            "https://platform.openai.com/docs/deprecations", "model_not_found"), True),
    # A model sent to an endpoint it is not served on: no code, so one caller's request.
    (OpenAIProvider, "gpt-5-pro, served only on Responses, on chat", 404, JSON,
     openai("This model is only supported in v1/responses and not in v1/chat/completions.",
            None, "model"), False),
    (OpenAIProvider, "text-embedding-3-small on chat", 403, JSON,
     openai("You are not allowed to sample from this model", None), False),
    (OpenAIProvider, "gpt-4o-mini on /v1/embeddings", 403, JSON,
     openai("You are not allowed to generate embeddings from this model", None), False),
    # POST /v1/messages
    (AnthropicProvider, "a key that does not exist", 401, JSON,
     b'{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"},'
     b'"request_id":"req_REDACTED"}', True),
    (AnthropicProvider, "a model name that does not exist", 404, JSON,
     b'{"type":"error","error":{"type":"not_found_error","message":"model: '
     b'claude-spendgate-no-such-model"},"request_id":"req_REDACTED"}', True),
    # POST /v1beta/models/{model}:generateContent
    (GoogleProvider, "a key that does not exist", 400, JSON,
     json.dumps(GOOGLE_BAD_KEY).encode(), True),
    (GoogleProvider, "a model name that does not exist", 404, JSON,
     google_missing("spendgate-no-such-model"), True),
    # The same answer for an embedding model on generateContent: a mode the gateway refuses to
    # send (ADR-0033), so only our configuration can draw it.
    (GoogleProvider, "gemini-embedding-001 on generateContent", 404, JSON,
     google_missing("gemini-embedding-001"), True),
    # POST bedrock-runtime /model/amazon.nova-micro-v1:0/converse, us-east-1
    (Bedrock, "an access key id that does not exist", 403, aws("UnrecognizedClientException"),
     b'{"message":"The security token included in the request is invalid."}', True),
    (Bedrock, "an Authorization header without Signature=", 403,
     aws("IncompleteSignatureException"),
     b"{\"message\":\"Authorization header requires 'Signature' parameter. (Hashed with SHA-256 "
     b'and encoded with Base64) Authorization=REDACTED"}', True),
    # The adapter always signs, but this is also the IAM denial that a role allowed one of
    # Converse and ConverseStream draws on the other: the caller's `stream` picks it.
    (Bedrock, "no Authorization header", 403, aws("AccessDeniedException"),
     b'{"Message":"Authorization header is missing"}', False),
    # POST /v1/text-to-speech/{premade voice}
    (ElevenLabs, "a key that does not exist", 401, JSON,
     eleven({"type": "authentication_error", "code": "unauthorized", "message": "Invalid API key",
             "status": "invalid_api_key", "request_id": NO_REQUEST_ID}), True),
    (ElevenLabs, "no key", 401, JSON,
     eleven({"type": "authentication_error", "code": "unauthorized",
             "message": "Neither authorization header nor xi-api-key received, please provide one.",
             "status": "needs_authorization", "request_id": NO_REQUEST_ID}), False),
    (ElevenLabs, "a voice that does not exist", 404, JSON,
     eleven({"type": "not_found", "code": "voice_not_found",
             "message": "A voice with voice_id 'SpendgateNoSuchVoice00' was not found.",
             "status": "voice_not_found", "request_id": NO_REQUEST_ID}), False),
    # A configured model: ours, but not counted (ADR-0048).
    (ElevenLabs, "a model id that does not exist", 400, JSON,
     eleven({"status": "model_not_found",
             "message": "A model with model ID spendgate_no_such_model does not exist ..."}),
     False),
]  # fmt: skip


@pytest.mark.parametrize(
    "seen", RECORDED, ids=[f"{getattr(case[0], '__name__', '?')}: {case[1]}" for case in RECORDED]
)
def test_a_live_answer_counts_towards_the_breaker_only_when_it_fails_for_every_caller(
    seen: tuple[Callable[[], Provider], str, int, dict[str, str], bytes, bool],
) -> None:
    make, _, status, headers, body, fault = seen
    assert make().error(UpstreamResponse(status, headers, body)).deployment_fault is fault
