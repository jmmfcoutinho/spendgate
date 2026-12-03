"""Every adapter's 401 says `by_code_only` exactly when its provider is listed as answering 401
about one request too (T-PRV-01, ADR-0048): the breaker reads the list where no code was read, and
the flag where one was, so one cannot change without the other."""

import json

import pytest

from spendgate.core.catalog import PROVIDERS
from spendgate.providers.anthropic import AnthropicProvider
from spendgate.providers.azure_openai import AzureOpenAIProvider
from spendgate.providers.azure_speech import AzureSpeech
from spendgate.providers.bedrock import Bedrock
from spendgate.providers.elevenlabs import ElevenLabs
from spendgate.providers.google import GoogleProvider
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import UNAUTHORIZED_BY_CODE_ONLY, Provider, UpstreamResponse

ADAPTERS: dict[str, Provider] = {
    "openai": OpenAIProvider(),
    "azure_openai": AzureOpenAIProvider(),
    "anthropic": AnthropicProvider(),
    "bedrock": Bedrock(),
    "google": GoogleProvider(),
    "azure_speech": AzureSpeech(),
    "elevenlabs": ElevenLabs(),
}
BODIES: list[object] = [
    None,
    {},
    {"error": {"code": "invalid_api_key", "message": "x"}},
    {"error": {"code": "something_else", "message": "x"}},
    {"detail": {"code": "invalid_api_key", "status": "invalid_api_key"}},
    {"detail": {"code": "voice_not_found", "status": "voice_not_found"}},
]


def test_every_provider_has_an_adapter_here() -> None:
    assert set(ADAPTERS) == set(PROVIDERS)
    assert set(PROVIDERS) >= UNAUTHORIZED_BY_CODE_ONLY


@pytest.mark.parametrize("name", sorted(ADAPTERS))
@pytest.mark.parametrize("body", BODIES)
def test_t_prv_01_a_401_says_by_code_only_exactly_for_the_listed_providers(
    name: str, body: object
) -> None:
    raw = b"" if body is None else json.dumps(body).encode()
    err = ADAPTERS[name].error(UpstreamResponse(401, {"content-type": "application/json"}, raw))
    assert err.by_code_only is (name in UNAUTHORIZED_BY_CODE_ONLY)
