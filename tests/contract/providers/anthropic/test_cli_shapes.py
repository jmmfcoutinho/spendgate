"""What Anthropic's coding agent (the `claude` CLI) and the Claude Agent SDK send (ADR-0062).

Observed 2026-12-11 with CLI 2.1.341 and claude-agent-sdk 0.2.192 (which bundles CLI 2.1.345)
against a local recorder. `fixtures/cli_first_turn_20261211.json` is a recorded first turn with
every text replaced and the tool descriptions shortened: the keys, block types, cache marks and
tool schemas are as sent. A refusal costs the client six degraded retries, so each of these shapes
must pass on the first try; what could change the bill unpriced is refused by name (M-53).
"""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest

from spendgate.core.errors import Refusal
from spendgate.providers.anthropic import COUNT_PATH, PATH, AnthropicConfig, AnthropicProvider
from spendgate.providers.port import AuthMode, CleanRequest, Deployment, Json
from tests.contract.providers.ceiling import ceiling_of

FIXTURE = Path(__file__).parent / "fixtures" / "cli_first_turn_20261211.json"
FIRST_TURN = cast("dict[str, Json]", json.loads(FIXTURE.read_text(encoding="utf-8")))
# The union of the anthropic-beta values the recorded sessions sent.
CLI_BETAS = frozenset(
    {
        "claude-code-20250219",
        "interleaved-thinking-2025-05-14",
        "context-management-2025-06-27",
        "per-turn-control-2026-07-01",
        "mid-conversation-tool-changes-2026-07-01",
        "thinking-token-count-2026-05-13",
        "advanced-tool-use-2025-11-20",
        "effort-2025-11-24",
        "thinking-display-updates-2026-08-18",
        "structured-outputs-2025-12-15",
        "redact-thinking-2026-02-12",
        "token-counting-2024-11-01",
        "dangerous-tool-use-2026-09-03",
        "afk-mode-2026-01-31",
    }
)
MAIN_BETAS = (
    "claude-code-20250219,interleaved-thinking-2025-05-14,context-management-2025-06-27,"
    "per-turn-control-2026-07-01,mid-conversation-tool-changes-2026-07-01,"
    "thinking-token-count-2026-05-13,advanced-tool-use-2025-11-20,effort-2025-11-24"
)
COUNT_BETAS = (
    "claude-code-20250219,interleaved-thinking-2025-05-14,context-management-2025-06-27,"
    "token-counting-2024-11-01"
)
# What the CLI sends besides the version and betas: none of it may reach the provider.
CLI_HEADERS = {
    "anthropic-version": "2023-06-01",
    "x-app": "cli",
    "X-Claude-Code-Session-Id": "00000000-0000-4000-8000-000000000000",
    "anthropic-dangerous-direct-browser-access": "true",
    "X-Stainless-Lang": "js",
    "X-Stainless-Retry-Count": "0",
}
PROVIDER = AnthropicProvider(AnthropicConfig(allowed_betas=CLI_BETAS))
TOKEN = "sk-litellm-test-not-real"  # noqa: S105  # pragma: allowlist secret
LITELLM = Deployment(
    "anthropic",
    "https://litellm.example.test",
    "anthropic/claude-sonnet-5-5",
    AuthMode.BEARER_TOKEN,
    credential=TOKEN,
)
TITLE_SCHEMA: Json = {
    "type": "object",
    "properties": {"title": {"type": "string"}},
    "required": ["title"],
    "additionalProperties": False,
}


def request(
    body: Mapping[str, Json], endpoint: str = PATH, betas: str = MAIN_BETAS
) -> CleanRequest:
    headers = CLI_HEADERS | {"anthropic-beta": betas}
    ceiling = ceiling_of(body) if endpoint == PATH else None
    return CleanRequest(
        endpoint,
        str(body["model"]),
        body,
        body.get("stream") is True,
        headers,
        output_ceiling=ceiling,
        cache_write_priced=True,
        cache_write_one_hour=True,
    )


def refused(body: Mapping[str, Json], endpoint: str = PATH) -> Refusal:
    refusal = PROVIDER.validate(request(body, endpoint))
    assert refusal is not None
    return refusal


def sent(body: Mapping[str, Json], endpoint: str = PATH) -> dict[str, Json]:
    req = request(body, endpoint)
    assert PROVIDER.validate(req) is None
    upstream = PROVIDER.translate(req, LITELLM)
    return cast("dict[str, Json]", json.loads(upstream.body))


def with_message(message: Json) -> dict[str, Json]:
    return FIRST_TURN | {"messages": [*cast("list[Json]", FIRST_TURN["messages"]), message]}


def test_the_recorded_first_turn_is_accepted_and_sent_as_written() -> None:
    body = sent(FIRST_TURN)
    assert body == FIRST_TURN | {"model": "anthropic/claude-sonnet-5-5"}


def test_the_upstream_request_carries_the_bearer_token_version_and_betas_only() -> None:
    upstream = PROVIDER.translate(request(FIRST_TURN), LITELLM)
    assert upstream.url == "https://litellm.example.test/v1/messages"
    assert upstream.headers == {
        "content-type": "application/json",
        "authorization": f"Bearer {TOKEN}",
        "anthropic-version": "2023-06-01",
        "anthropic-beta": MAIN_BETAS,
    }


def test_a_title_side_request_with_a_json_schema_format_is_accepted() -> None:
    side: dict[str, Json] = {
        key: FIRST_TURN[key] for key in ("model", "system", "tools", "metadata", "stream")
    }
    side["messages"] = [{"role": "user", "content": [{"type": "text", "text": "Name this."}]}]
    side["max_tokens"] = 32000
    side["output_config"] = {
        "effort": "high",
        "format": {"type": "json_schema", "schema": TITLE_SCHEMA},
    }
    assert sent(side)["output_config"] == side["output_config"]


def test_a_tool_loop_turn_with_thinking_and_a_cached_tool_result_is_accepted() -> None:
    assistant: Json = {
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"},
            {"type": "tool_use", "id": "toolu_01", "name": "Read", "input": {"file_path": "a"}},
        ],
    }
    result: Json = {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_01",
                "content": "file text",
                "cache_control": {"type": "ephemeral"},
            }
        ],
    }
    system: Json = {"role": "system", "content": "A reminder.", "output_config": {"effort": "low"}}
    body = with_message(assistant) | {}
    body["messages"] = [*cast("list[Json]", body["messages"]), system, result]
    assert sent(body)["messages"] == body["messages"]


@pytest.mark.parametrize(
    "thinking", [{"type": "adaptive"}, {"type": "adaptive", "display": "updates"}]
)
def test_adaptive_thinking_as_the_cli_and_the_sdk_send_it_is_accepted(thinking: Json) -> None:
    assert sent(FIRST_TURN | {"thinking": thinking})["thinking"] == thinking


def test_a_system_message_may_be_empty_when_it_only_sets_the_effort() -> None:
    effort: Json = {"role": "system", "content": [], "output_config": {"effort": "medium"}}
    assert PROVIDER.validate(request(with_message(effort))) is None
    empty: Json = {"role": "system", "content": []}
    assert refused(with_message(empty)).param == f"messages[{len(FIRST_TURN['messages'])}].content"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("message", "param"),
    [
        (
            {"role": "system", "content": "x", "output_config": {"format": {}}},
            "output_config.format",
        ),
        ({"role": "user", "content": "x", "output_config": {"effort": "low"}}, "output_config"),
        ({"role": "system", "content": [{"type": "image", "source": {}}]}, "content[0].type"),
        ({"role": "tool", "content": "x"}, "role"),
    ],
)
def test_a_message_keeps_to_its_role(message: Json, param: str) -> None:
    index = len(cast("list[Json]", FIRST_TURN["messages"]))
    assert refused(with_message(message)).param == f"messages[{index}].{param}"


@pytest.mark.parametrize("user_id", [7, "x" * 1025])
def test_metadata_user_id_is_a_string_of_bounded_length(user_id: Json) -> None:
    assert refused(FIRST_TURN | {"metadata": {"user_id": user_id}}).param == "metadata.user_id"


def test_safeguards_are_refused_by_name() -> None:
    """Auto mode's server-side classifier review: Anthropic does not say what it bills."""
    safeguards: Json = [{"type": "dangerous_tool_use", "classifier_context": {"v": 1}}]
    refusal = refused(FIRST_TURN | {"safeguards": safeguards})
    assert refusal.param == "safeguards"
    assert "cannot price" in refusal.message


def test_m53_only_context_edits_that_clear_input_are_accepted() -> None:
    clear_tools: Json = {
        "type": "clear_tool_uses_20250919",
        "trigger": {"type": "input_tokens", "value": 100_000},
        "keep": {"type": "tool_uses", "value": 3},
        "clear_at_least": {"type": "input_tokens", "value": 5_000},
        "exclude_tools": ["Read"],
        "clear_tool_inputs": True,
    }
    thinking_turns: Json = {
        "type": "clear_thinking_20251015",
        "keep": {"type": "thinking_turns", "value": 2},
    }
    every: list[list[Json]] = [[clear_tools], [thinking_turns], [clear_tools, thinking_turns]]
    for edits in every:
        managed: Json = {"edits": edits}
        assert sent(FIRST_TURN | {"context_management": managed})["context_management"] == managed


@pytest.mark.parametrize(
    ("edit", "param"),
    [
        ({"type": "compact_20260112"}, "type"),
        (
            {"type": "clear_tool_uses_20250919", "trigger": {"type": "turns", "value": 1}},
            "trigger.type",
        ),
        (
            {"type": "clear_tool_uses_20250919", "keep": {"type": "tool_uses", "value": -1}},
            "keep.value",
        ),
        ({"type": "clear_thinking_20251015", "keep": "some"}, "keep"),
        (
            {"type": "clear_thinking_20251015", "pause_after_compaction": True},
            "pause_after_compaction",
        ),
        ({"type": "clear_tool_uses_20250919", "exclude_tools": "Read"}, "exclude_tools"),
    ],
)
def test_m53_compaction_and_any_other_context_edit_are_refused(edit: Json, param: str) -> None:
    refusal = refused(FIRST_TURN | {"context_management": {"edits": [edit]}})
    assert refusal.param == f"context_management.edits[0].{param}"


def test_m53_compaction_is_refused_with_the_reason() -> None:
    refusal = refused(
        FIRST_TURN | {"context_management": {"edits": [{"type": "compact_20260112"}]}}
    )
    assert "usage.iterations" in refusal.message


def test_a_document_block_is_refused_with_the_reason() -> None:
    pdf: Json = {
        "type": "document",
        "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="},
    }
    refusal = refused(with_message({"role": "user", "content": [pdf]}))
    assert "billed per page" in refusal.message


def test_an_unlisted_beta_is_named_with_the_setting_that_allows_it() -> None:
    req = request(FIRST_TURN, betas=MAIN_BETAS + ",new-feature-2027-01-01")
    refusal = AnthropicProvider(AnthropicConfig(allowed_betas=CLI_BETAS)).validate(req)
    assert refusal is not None and refusal.param == "anthropic-beta"
    assert "'new-feature-2027-01-01' is not allowed" in refusal.message
    assert "anthropic.allowed_betas" in refusal.message


# --- count_tokens ------------------------------------------------------------------------------

COUNT: dict[str, Json] = {
    "model": "claude-sonnet-5-5",
    "messages": [{"role": "user", "content": "foo"}],
    "tools": FIRST_TURN["tools"],
}


def test_m53_a_token_count_is_sent_to_the_count_path_without_an_output_ceiling() -> None:
    req = request(COUNT, COUNT_PATH, COUNT_BETAS)
    assert PROVIDER.validate(req) is None
    upstream = PROVIDER.translate(req, LITELLM)
    assert upstream.url == "https://litellm.example.test/v1/messages/count_tokens"
    assert upstream.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(upstream.body) == COUNT | {"model": "anthropic/claude-sonnet-5-5"}


@pytest.mark.parametrize("key", ["max_tokens", "stream", "metadata", "temperature"])
def test_a_token_count_takes_no_output_or_sampling_option(key: str) -> None:
    values: dict[str, Json] = {"max_tokens": 10, "stream": True, "metadata": {}, "temperature": 1}
    value = values[key]
    assert refused(COUNT | {key: value}, COUNT_PATH).param == key


def test_an_api_key_deployment_still_sends_x_api_key_only() -> None:
    own = Deployment(
        "anthropic", "https://api.anthropic.com", "claude-sonnet-5-5", credential=TOKEN
    )
    headers = PROVIDER.translate(request(FIRST_TURN), own).headers
    assert headers["x-api-key"] == TOKEN
    assert "authorization" not in headers


def test_a_sigv4_deployment_is_never_sent() -> None:
    sigv4 = Deployment(
        "anthropic", "https://litellm.example.test", "m", AuthMode.SIGV4, credential=TOKEN
    )
    with pytest.raises(ValueError, match="api_key or bearer_token"):
        PROVIDER.translate(request(FIRST_TURN), sigv4)
