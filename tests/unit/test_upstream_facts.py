"""Upstream headers: the LiteLLM cache-hit rule, stated cost and relaying (M-52, T-PRV-05)."""

from pathlib import Path

import pytest

from spendgate.config import ConfigError, load
from spendgate.core.upstream_facts import (
    NO_FACTS,
    UpstreamFacts,
    clean,
    facts,
    litellm_facts,
    relay,
    relay_name_issue,
    stated_cost_nano,
)
from tests.unit.test_config import ENV

KEY = "a1b2" * 16  # a cache key shaped like LiteLLM's sha256; not a real one


@pytest.mark.parametrize(
    ("text", "nano"),
    [
        ("0.0", 0),
        ("0", 0),
        ("0E-7", 0),
        ("0.0096", 9_600_000),
        ("1.5e-05", 15_000),
        ("0.0000000001", 1),
        ("1.000000000000000000000000000001", 1_000_000_001),
        ("9223372036.854775807", 2**63 - 1),
    ],
)
def test_m52_a_stated_cost_is_read_exactly_and_rounded_up(text: str, nano: int) -> None:
    assert stated_cost_nano(text) == nano


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        " 0",
        "-0",
        "-0.0096",
        "+0",
        "nan",
        "NaN",
        "inf",
        "Infinity",
        "0x0",
        "1e999",
        "9223372036.854775808",
        "0.0, 0.0",
        "1_0",
        "0" * 31,
        "0." + "0" * 31,
        "1e1000",
        "\u0660",  # a digit zero that is not ASCII
    ],
)
def test_m52_a_cost_that_is_no_plain_decimal_or_does_not_fit_is_unread(text: str | None) -> None:
    assert stated_cost_nano(text) is None


def test_m52_a_hit_needs_the_cache_key_and_a_zero_cost_on_an_answer() -> None:
    hit = {"X-LiteLLM-Cache-Key": KEY, "x-litellm-response-cost": "0.0", "x-litellm-model-id": "m"}
    assert litellm_facts(hit, answered=True) == UpstreamFacts(True, "m", 0)
    assert not litellm_facts(hit, answered=False).cache_hit  # a 4xx or 5xx is never a hit
    no_key = {"x-litellm-response-cost": "0.0"}
    assert litellm_facts(no_key, answered=True) == UpstreamFacts(False, None, 0)
    no_cost = {"x-litellm-cache-key": KEY}
    assert litellm_facts(no_cost, answered=True) == UpstreamFacts(False, None, None)
    dear = {"x-litellm-cache-key": KEY, "x-litellm-response-cost": "0.01"}
    assert litellm_facts(dear, answered=True) == UpstreamFacts(False, None, 10_000_000)


def test_m52_a_direct_upstream_headers_are_never_read() -> None:
    hit = {"x-litellm-cache-key": KEY, "x-litellm-response-cost": "0.0"}
    assert facts("direct", hit, answered=True) is NO_FACTS
    assert facts("litellm", hit, answered=True).cache_hit


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("abc", "abc"),
        ("", None),
        ("x" * 200, "x" * 200),
        ("x" * 201, None),
        ("a\tb", None),
        ("é", None),
        ("a\x7f", None),
        (None, None),
    ],
)
def test_a_header_value_is_kept_only_as_short_printable_ascii(
    value: str | None, kept: str | None
) -> None:
    assert clean(value) == kept


@pytest.mark.parametrize(
    "name",
    [
        "x-api-key",
        "x-litellm-cache-key",
        "x-auth",
        "x-session-id",
        "x-my-token",
        "x-cookie",
        "x-secret",
        "x-credential",
        "x-signature",
        "x-password",
        "x-spendgate-cost",
        "X-Model",
        "litellm-model-id",
        "x-",
        "x-" + "a" * 61,
        "x-a_b",
    ],
)
def test_a_header_that_may_carry_a_secret_or_is_spendgates_own_is_never_relayed(
    name: str,
) -> None:
    assert relay_name_issue(name) is not None


def test_relay_copies_only_named_clean_headers_by_their_configured_name() -> None:
    upstream = {"X-LiteLLM-Model-Id": "dep-1", "x-litellm-response-cost": "\x01", "x-other": "o"}
    names = ("x-litellm-model-id", "x-litellm-response-cost", "x-missing")
    assert relay(upstream, names) == {"x-litellm-model-id": "dep-1"}
    assert relay_name_issue("x-litellm-model-id") is None


CONFIG = """\
server: {{listen: 127.0.0.1:8080, key_pepper: "env:SPENDGATE_KEY_PEPPER"}}
ledger: {{currency: USD, backend: {{kind: sqlite, path: ./l.db}}}}
providers:
  openai: {{base_url: "https://litellm.example.test", credential: "env:OPENAI_API_KEY"{provider}}}
models:
  gpt:
    catalog_id: openai/gpt-5.5
    deployments: [{{provider: openai{deployment}}}]
"""


def write(tmp_path: Path, provider: str = "", deployment: str = "") -> Path:
    path = tmp_path / "spendgate.yaml"
    path.write_text(CONFIG.format(provider=provider, deployment=deployment), encoding="utf-8")
    return path


def test_a_deployment_takes_its_providers_upstream_and_may_override_it(tmp_path: Path) -> None:
    relayed = ", relay_upstream_headers: [x-litellm-model-id]"
    settings = load(write(tmp_path, ", upstream: litellm" + relayed), env=ENV)
    (d,) = settings.routes["gpt"].deployments
    assert (d.upstream, d.relay_headers) == ("litellm", ("x-litellm-model-id",))
    own = ", upstream: direct, relay_upstream_headers: []"
    settings = load(write(tmp_path, ", upstream: litellm" + relayed, own), env=ENV)
    (d,) = settings.routes["gpt"].deployments
    assert (d.upstream, d.relay_headers) == ("direct", ())
    (d,) = load(write(tmp_path), env=ENV).routes["gpt"].deployments
    assert (d.upstream, d.relay_headers) == ("direct", ())


@pytest.mark.parametrize(
    "extra",
    [
        "bedrock: {auth: sigv4, upstream: litellm}",
        "google: {credential: env:OPENAI_API_KEY, upstream: litellm}",
    ],
)
def test_upstream_litellm_is_refused_for_a_provider_other_than_openai_or_anthropic(
    tmp_path: Path, extra: str
) -> None:
    path = write(tmp_path)
    path.write_text(path.read_text().replace("providers:\n", f"providers:\n  {extra}\n"))
    with pytest.raises(ConfigError, match="upstream: litellm is for the openai and anthropic"):
        load(path, env=ENV)


def test_upstream_litellm_is_refused_on_a_deployment_of_another_provider(tmp_path: Path) -> None:
    path = write(tmp_path)
    route = """  gem:
    catalog_id: google/gemini-3-flash
    deployments: [{provider: google, base_url: "https://g.example.test", upstream: litellm}]
"""
    path.write_text(path.read_text() + route)
    with pytest.raises(ConfigError, match="upstream: litellm is for the openai and anthropic"):
        load(path, env=ENV)


@pytest.mark.parametrize(
    "names",
    [
        "[x-api-key]",
        "[X-Litellm-Model-Id]",
        "[x-spendgate-cost]",
        "[x-a, x-a]",
        "[" + ", ".join(f"x-h{n}" for n in range(17)) + "]",
    ],
)
def test_a_relayed_header_list_that_could_leak_or_is_too_long_is_refused(
    tmp_path: Path, names: str
) -> None:
    with pytest.raises(ConfigError, match="relay_upstream_headers"):
        load(write(tmp_path, f", relay_upstream_headers: {names}"), env=ENV)
    with pytest.raises(ConfigError, match="relay_upstream_headers"):
        load(write(tmp_path, deployment=f", relay_upstream_headers: {names}"), env=ENV)
