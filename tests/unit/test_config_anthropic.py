"""`anthropic` deployments: how the credential is sent, and the betas an operator may allow.

`auth: bearer_token` sends `Authorization: Bearer` for an Anthropic-compatible proxy (LiteLLM);
spendgate sends Anthropic's own API an API key in `x-api-key`, so it is refused there, and `sigv4`
is refused everywhere. A beta whose feature Anthropic bills in a way the catalog cannot price fails
the load (ADR-0062). `forward_count_tokens` is for `anthropic` only (M-53, T-PRV-06).
"""

from pathlib import Path

import pytest

from spendgate.config import load
from spendgate.config.schema import PRICED_BETAS
from tests.unit.test_config import ENV, SECRET, failure, write

CONFIG = """\
server: {{listen: 127.0.0.1:8080, key_pepper: "env:SPENDGATE_KEY_PEPPER"}}
ledger: {{currency: USD, backend: {{kind: sqlite, path: ./l.db}}}}
anthropic: {{allowed_betas: {betas}}}
models:
  anthropic/claude-sonnet-5-5:
    catalog_id: anthropic/claude-sonnet-5-5
    deployments:
      - {{provider: anthropic, base_url: "{url}", auth: {auth}, credential: "env:OPENAI_API_KEY",
         model: anthropic/claude-sonnet-5-5}}
"""
LITELLM = "https://litellm.example.test"


def config(
    tmp_path: Path, *, url: str = LITELLM, auth: str = "bearer_token", betas: str = "[]"
) -> Path:
    return write(tmp_path, CONFIG.format(url=url, auth=auth, betas=betas))


def test_bearer_token_auth_loads_for_an_anthropic_compatible_proxy(tmp_path: Path) -> None:
    settings = load(config(tmp_path), env=ENV)
    (deployment,) = settings.routes["anthropic/claude-sonnet-5-5"].deployments
    assert deployment.auth == "bearer_token"
    assert deployment.model == "anthropic/claude-sonnet-5-5"


@pytest.mark.parametrize("url", ["https://api.anthropic.com", "https://EU.API.Anthropic.com./"])
def test_bearer_token_auth_is_refused_on_anthropics_own_api(tmp_path: Path, url: str) -> None:
    message = failure(config(tmp_path, url=url))
    assert "models.anthropic/claude-sonnet-5-5.deployments.0" in message
    assert "sends api.anthropic.com an API key in x-api-key: use auth api_key" in message
    assert SECRET not in message


def test_api_key_auth_still_loads_on_anthropics_own_api(tmp_path: Path) -> None:
    load(config(tmp_path, url="https://api.anthropic.com", auth="api_key"), env=ENV)


def test_sigv4_auth_is_refused_for_anthropic(tmp_path: Path) -> None:
    message = failure(config(tmp_path, auth="sigv4"))
    assert "sigv4 is for bedrock" in message


def test_the_betas_the_cli_sends_may_be_allowed(tmp_path: Path) -> None:
    betas = "[claude-code-20250219, context-management-2025-06-27, token-counting-2024-11-01]"
    settings = load(config(tmp_path, betas=betas), env=ENV)
    assert "token-counting-2024-11-01" in settings.config.anthropic.allowed_betas


@pytest.mark.parametrize("prefix", sorted(PRICED_BETAS))
def test_a_beta_that_changes_the_price_cannot_be_allowed(tmp_path: Path, prefix: str) -> None:
    message = failure(config(tmp_path, betas=f"[{prefix}2026-01-01]"))
    assert "anthropic.allowed_betas" in message
    assert f"{prefix}2026-01-01 changes what a call costs and cannot be allowed" in message


FORWARD = ", forward_count_tokens: true"


def test_m53_forward_count_tokens_is_off_unless_set_and_a_deployment_overrides_its_provider(
    tmp_path: Path,
) -> None:
    (d,) = load(config(tmp_path), env=ENV).routes["anthropic/claude-sonnet-5-5"].deployments
    assert not d.forward_count_tokens
    path = config(tmp_path)
    model = "model: anthropic/claude-sonnet-5-5"
    text = path.read_text().replace(model + "}", model + FORWARD + "}")
    path.write_text(text)
    (d,) = load(path, env=ENV).routes["anthropic/claude-sonnet-5-5"].deployments
    assert d.forward_count_tokens
    provider = "providers:\n  anthropic: {forward_count_tokens: true}\nmodels:"
    path.write_text(config(tmp_path).read_text().replace("models:", provider, 1))
    (d,) = load(path, env=ENV).routes["anthropic/claude-sonnet-5-5"].deployments
    assert d.forward_count_tokens
    off = text.replace(FORWARD, ", forward_count_tokens: false").replace("models:", provider, 1)
    path.write_text(off)
    (d,) = load(path, env=ENV).routes["anthropic/claude-sonnet-5-5"].deployments
    assert not d.forward_count_tokens


@pytest.mark.parametrize(
    "where",
    [
        "providers:\n  openai: {forward_count_tokens: true}\nmodels:",
        "providers:\n  openai: {forward_count_tokens: false}\nmodels:",
        """models:
  gpt:
    catalog_id: openai/gpt-5.5
    deployments: [{provider: openai, base_url: "https://a.example.test",
                   credential: "env:OPENAI_API_KEY", forward_count_tokens: true}]""",
    ],
)
def test_m53_forward_count_tokens_is_refused_outside_anthropic(tmp_path: Path, where: str) -> None:
    path = config(tmp_path)
    path.write_text(path.read_text().replace("models:", where, 1))
    assert "forward_count_tokens is for the anthropic provider, not openai" in failure(path)
