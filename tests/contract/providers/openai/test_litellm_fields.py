"""Chat fields an agent app built on the LiteLLM SDK sends (ADR-0058, ADR-0061).

The app appends each answer to its history as LiteLLM returned it, marks blocks for caching, and
passes a few small knobs. Each field is accepted in its one documented shape and refused, naming
its full path, in any other; what stays refused is listed at the end. Cache marks need a route whose
catalog entry prices cache writes (M-51): `CleanRequest.cache_write_priced`, set by the pipeline.
"""

import json
from collections.abc import Mapping
from typing import Any

import pytest

from spendgate.providers import openai_shapes as shapes
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.openai_fields import MAX_ID_CHARS, REASONING_EFFORTS
from spendgate.providers.port import CleanRequest, Deployment, Json, Untranslatable
from tests.contract.providers.ceiling import ceiling_of

CHAT = shapes.CHAT
PNG = "data:image/png;base64,AAAA"
SYSTEM: dict[str, Any] = {"role": "system", "content": "You are a test agent."}
USER: dict[str, Any] = {"role": "user", "content": "hello"}
CALL: dict[str, Any] = {
    "id": "toolu_fake01",
    "type": "function",
    "function": {"name": "get_status", "arguments": '{"service": "db"}'},
}
TOOL_MSG: dict[str, Any] = {"role": "tool", "tool_call_id": "toolu_fake01", "content": "db is up"}
TOOL: dict[str, Any] = {
    "type": "function",
    "function": {"name": "get_status", "parameters": {"type": "object"}},
}
BLOCK: dict[str, Any] = {"type": "thinking", "thinking": "Let me check.", "signature": "sig-fake"}
REDACTED: dict[str, Any] = {"type": "redacted_thinking", "data": "redacted-fake"}
EPHEMERAL: Json = {"type": "ephemeral"}


def request(
    body: Mapping[str, Any], *, priced: bool = False, one_hour: bool = False
) -> CleanRequest:
    full: dict[str, Json] = {"model": "m", **body}
    return CleanRequest(
        CHAT,
        "m",
        full,
        output_ceiling=ceiling_of(full),
        cache_write_priced=priced,
        cache_write_one_hour=one_hour,
    )


def refused(
    body: Mapping[str, Any],
    *,
    priced: bool = False,
    one_hour: bool = False,
    remote_ok: bool = False,
) -> str:
    """The param of the refusal, which `translate` gives alike."""
    req = request(body, priced=priced, one_hour=one_hour)
    provider = OpenAIProvider(remote_ok=remote_ok)
    refusal = provider.validate(req)
    assert refusal is not None, body
    with pytest.raises(Untranslatable) as info:
        provider.translate(req, Deployment("openai", "https://upstream.test", "m", credential="k"))
    assert info.value.refusal == refusal
    return refusal.param or ""


def accepted(
    body: Mapping[str, Any],
    *,
    priced: bool = False,
    one_hour: bool = False,
    remote_ok: bool = False,
) -> None:
    """Accepted, and forwarded with every client field unchanged but the ceiling (M-15)."""
    req = request(body, priced=priced, one_hour=one_hour)
    provider = OpenAIProvider(remote_ok=remote_ok)
    assert provider.validate(req) is None, provider.validate(req)
    dep = Deployment("openai", "https://upstream.test", "m", credential="k")
    sent = json.loads(provider.translate(req, dep).body)
    ceilings = {"max_tokens", "max_completion_tokens", "store"}
    assert {k: v for k, v in sent.items() if k not in ceilings} == {
        k: v for k, v in req.body.items() if k not in ceilings
    }


def loop(assistant: Mapping[str, Json]) -> dict[str, Json]:
    """The second turn of a tool loop: the answer appended as LiteLLM returned it."""
    message: dict[str, Json] = {"role": "assistant", "content": None, "tool_calls": [CALL]}
    return {"messages": [SYSTEM, USER, {**message, **assistant}, TOOL_MSG], "tools": [TOOL]}


# --- 1. assistant messages in chat history -------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        {"reasoning_content": "Let me check."},
        {"reasoning_content": None},
        {"thinking_blocks": [BLOCK]},
        {"thinking_blocks": [BLOCK, REDACTED]},
        {"thinking_blocks": []},
        {
            "content": "Checking.",
            "reasoning_content": "Let me check the db.",
            "thinking_blocks": [BLOCK],
            "provider_specific_fields": {"citations": None, "thinking_blocks": [BLOCK]},
        },
        {
            "provider_specific_fields": {
                "citations": None,
                "thinking_blocks": [REDACTED],
                "refusal": None,
                "reasoning_content": "x",
            }
        },
        {"provider_specific_fields": {"refusal": "I cannot.", "reasoning_content": None}},
        {"provider_specific_fields": {}},
    ],
)
def test_litellms_fields_on_an_assistant_message_are_accepted_and_forwarded(
    fields: Mapping[str, Json],
) -> None:
    accepted(loop(fields))


def test_a_gemini_thought_signature_on_a_tool_call_is_accepted_and_forwarded() -> None:
    call = {**CALL, "provider_specific_fields": {"thought_signature": "c2lnLWZha2U="}}
    accepted(loop({"tool_calls": [call], "reasoning_content": "Checking the db."}))


@pytest.mark.parametrize("role", ["system", "developer", "user", "tool"])
@pytest.mark.parametrize(
    "field", ["reasoning_content", "thinking_blocks", "provider_specific_fields"]
)
def test_litellms_assistant_fields_are_refused_on_any_other_role(role: str, field: str) -> None:
    message: dict[str, Json] = {"role": role, "content": "x", field: None}
    assert refused({"messages": [message]}) == f"messages[0].{field}"


_PSF = "messages[2].provider_specific_fields"


@pytest.mark.parametrize(
    ("fields", "param"),
    [
        ({"reasoning_content": 1}, "messages[2].reasoning_content"),
        ({"reasoning_content": ["x"]}, "messages[2].reasoning_content"),
        ({"thinking_blocks": BLOCK}, "messages[2].thinking_blocks"),
        ({"thinking_blocks": [None]}, "messages[2].thinking_blocks[0]"),
        (
            {"thinking_blocks": [{"type": "text", "text": "x"}]},
            "messages[2].thinking_blocks[0].type",
        ),
        ({"thinking_blocks": [{"thinking": "x"}]}, "messages[2].thinking_blocks[0].type"),
        (
            {"thinking_blocks": [{"type": "thinking", "thinking": "x"}]},
            "messages[2].thinking_blocks[0].signature",
        ),
        (
            {"thinking_blocks": [{**BLOCK, "signature": None}]},
            "messages[2].thinking_blocks[0].signature",
        ),
        (
            {"thinking_blocks": [BLOCK, {**BLOCK, "cache_control": EPHEMERAL}]},
            "messages[2].thinking_blocks[1].cache_control",
        ),
        (
            {"thinking_blocks": [{**REDACTED, "thinking": "x"}]},
            "messages[2].thinking_blocks[0].thinking",
        ),
        (
            {"thinking_blocks": [{"type": "redacted_thinking"}]},
            "messages[2].thinking_blocks[0].data",
        ),
        ({"provider_specific_fields": None}, _PSF),
        ({"provider_specific_fields": {"citations": []}}, f"{_PSF}.citations"),
        ({"provider_specific_fields": {"refusal": 1}}, f"{_PSF}.refusal"),
        ({"provider_specific_fields": {"reasoning_content": {}}}, f"{_PSF}.reasoning_content"),
        (
            {"provider_specific_fields": {"thinking_blocks": [{}]}},
            f"{_PSF}.thinking_blocks[0].type",
        ),
        *(
            ({"provider_specific_fields": {"citations": None, key: None}}, f"{_PSF}.{key}")
            for key in (
                "server_tool_calls",
                "web_search_results",
                "tool_results",
                "compaction_blocks",
                "context_management",
                "container",
                "thought_signature",
            )
        ),
    ],
)
def test_litellms_assistant_fields_in_any_other_shape_are_refused_by_their_full_path(
    fields: Mapping[str, Json], param: str
) -> None:
    assert refused(loop(fields)) == param


_CALL_PSF = "messages[2].tool_calls[0].provider_specific_fields"


@pytest.mark.parametrize(
    ("value", "param"),
    [
        ("sig", _CALL_PSF),
        ({}, f"{_CALL_PSF}.thought_signature"),
        ({"thought_signature": 1}, f"{_CALL_PSF}.thought_signature"),
        ({"thought_signature": None}, f"{_CALL_PSF}.thought_signature"),
        ({"thought_signature": "s", "citations": None}, f"{_CALL_PSF}.citations"),
    ],
)
def test_a_tool_calls_provider_fields_hold_only_a_thought_signature(
    value: Json, param: str
) -> None:
    call = {**CALL, "provider_specific_fields": value}
    assert refused(loop({"tool_calls": [call]})) == param


def test_a_refused_field_inside_a_tool_calls_function_is_named_by_its_full_path() -> None:
    """It was named by its key alone, as if it were a top-level field."""
    call = {**CALL, "function": {**CALL["function"], "strict": True}}
    assert refused(loop({"tool_calls": [call]})) == "messages[2].tool_calls[0].function.strict"


# --- 2. prompt caching (M-51) --------------------------------------------------------------------


def _cache_places(mark: Json) -> list[tuple[dict[str, Any], str]]:
    """Every place a chat body may mark: a text or image part, a message, a tool message, a tool."""
    text = {"type": "text", "text": "You are a test agent.", "cache_control": mark}
    image = {"type": "image_url", "image_url": {"url": PNG}, "cache_control": mark}
    assistant = {"role": "assistant", "content": None, "tool_calls": [CALL]}
    tool_msg = {**TOOL_MSG, "cache_control": mark}
    return [
        ({"messages": [{"role": "system", "content": [text]}, USER]}, "messages[0].content[0]"),
        ({"messages": [{"role": "user", "content": [image]}]}, "messages[0].content[0]"),
        ({"messages": [SYSTEM, {**USER, "cache_control": mark}]}, "messages[1]"),
        ({"messages": [SYSTEM, USER, assistant, tool_msg], "tools": [TOOL]}, "messages[3]"),
        ({"messages": [USER], "tools": [{**TOOL, "cache_control": mark}]}, "tools[0]"),
    ]


@pytest.mark.parametrize(
    "mark", [EPHEMERAL, {"type": "ephemeral", "ttl": "5m"}, {"type": "ephemeral", "ttl": "1h"}]
)
def test_m51_a_cache_mark_is_accepted_and_forwarded_where_cache_writes_are_priced(
    mark: Json,
) -> None:
    for body, _ in _cache_places(mark):
        accepted(body, priced=True, one_hour=True)


@pytest.mark.parametrize("mark", [EPHEMERAL, {"type": "ephemeral", "ttl": "5m"}])
def test_m51_a_5_minute_cache_mark_needs_only_a_write_price(mark: Json) -> None:
    for body, _ in _cache_places(mark):
        accepted(body, priced=True, one_hour=False)


def test_m51_a_1_hour_cache_mark_is_refused_where_writes_are_priced_below_twice_the_input() -> None:
    """A 1-hour write is billed at twice the input price: an entry with the 5-minute price (1.25
    times) would hold and book it below its bill, so the mark is refused before the hold."""
    for body, where in _cache_places({"type": "ephemeral", "ttl": "1h"}):
        assert refused(body, priced=True, one_hour=False) == f"{where}.cache_control"
    req = request(_cache_places({"type": "ephemeral", "ttl": "1h"})[0][0], priced=True)
    refusal = OpenAIProvider().validate(req)
    assert refusal is not None and "1-hour" in refusal.message


def test_m51_a_cache_mark_is_refused_before_the_hold_where_cache_writes_are_not_priced() -> None:
    for body, where in _cache_places(EPHEMERAL):
        param = refused(body)
        assert param == f"{where}.cache_control"
    req = request(_cache_places(EPHEMERAL)[0][0])
    refusal = OpenAIProvider().validate(req)
    assert refusal is not None and "cache_write_per_mtok" in refusal.message


@pytest.mark.parametrize(
    ("mark", "suffix"),
    [
        ("ephemeral", ""),
        ({"type": "persistent"}, ""),
        ({"type": "ephemeral", "ttl": "2h"}, ""),
        ({"type": "ephemeral", "ttl": 300}, ""),
        ({"ttl": "5m"}, ""),
        ({"type": "ephemeral", "scope": "global"}, ".scope"),
    ],
)
def test_m51_a_cache_mark_in_another_shape_is_refused_even_where_writes_are_priced(
    mark: Json, suffix: str
) -> None:
    for body, where in _cache_places(mark):
        assert refused(body, priced=True) == f"{where}.cache_control{suffix}"


def test_m51_top_level_cache_control_stays_refused() -> None:
    assert refused({"messages": [USER], "cache_control": EPHEMERAL}, priced=True) == "cache_control"


def test_m51_a_cache_mark_inside_history_or_a_function_stays_refused() -> None:
    block = {**BLOCK, "cache_control": EPHEMERAL}
    assert refused(loop({"thinking_blocks": [block]}), priced=True).endswith(".cache_control")
    tool = {"type": "function", "function": {**TOOL["function"], "cache_control": EPHEMERAL}}
    body = {"messages": [USER], "tools": [tool]}
    assert refused(body, priced=True) == "tools[0].function.cache_control"


# --- 3. thinking display -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "thinking",
    [
        {"type": "adaptive", "display": "updates"},
        {"type": "enabled", "budget_tokens": 8, "display": "updates"},
    ],
)
def test_m48_the_beta_updates_display_is_accepted_with_enabled_and_adaptive(thinking: Json) -> None:
    accepted({"messages": [USER], "thinking": thinking})


@pytest.mark.parametrize("kind", ["disabled", "between_tools"])
def test_m48_updates_is_refused_where_the_type_takes_no_display(kind: str) -> None:
    body = {"messages": [USER], "thinking": {"type": kind, "display": "updates"}}
    assert refused(body) == "thinking.display"


# --- 4. images -----------------------------------------------------------------------------------


def _image(value: Json) -> dict[str, Json]:
    return {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": value}]}]}


def test_m14_an_image_url_given_as_a_string_takes_the_data_url_rule() -> None:
    accepted(_image(PNG))
    assert refused(_image("https://example.test/cat.png")) == "messages[0].content[0].image_url"
    accepted(_image("https://example.test/cat.png"), remote_ok=True)
    for bad in ("data:application/pdf;base64,AAAA", "data:video/mp4;base64,AAAA", ""):
        assert refused(_image(bad), remote_ok=True) == "messages[0].content[0].image_url"


@pytest.mark.parametrize("mime", ["image/png", "image/jpeg", "image/webp", "image/gif"])
def test_m14_an_image_format_that_the_hold_prices_is_accepted(mime: str) -> None:
    accepted(_image({"url": PNG, "format": mime}))


@pytest.mark.parametrize(
    "mime", ["image/svg+xml", "application/pdf", "video/mp4", "png", "", None, 1]
)
def test_m14_any_other_image_format_is_refused(mime: Json) -> None:
    assert (
        refused(_image({"url": PNG, "format": mime})) == "messages[0].content[0].image_url.format"
    )


# --- 5. small parameters -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"top_k": 1},
        {"top_k": 40},
        {"prompt_cache_key": "session-1"},
        {"prompt_cache_key": "k" * MAX_ID_CHARS},
        {"safety_identifier": "hash-of-user"},
        *({"output_config": {"effort": e}} for e in sorted(REASONING_EFFORTS)),
        *({"reasoning_effort": e} for e in sorted(REASONING_EFFORTS)),
    ],
)
def test_the_small_chat_parameters_are_accepted_and_forwarded(extra: Mapping[str, Json]) -> None:
    accepted({"messages": [USER], **extra})


@pytest.mark.parametrize(
    ("extra", "param"),
    [
        ({"top_k": 0}, "top_k"),
        ({"top_k": -1}, "top_k"),
        ({"top_k": True}, "top_k"),
        ({"top_k": 1.5}, "top_k"),
        ({"top_k": "5"}, "top_k"),
        ({"prompt_cache_key": ""}, "prompt_cache_key"),
        ({"prompt_cache_key": "k" * (MAX_ID_CHARS + 1)}, "prompt_cache_key"),
        ({"prompt_cache_key": 1}, "prompt_cache_key"),
        ({"safety_identifier": None}, "safety_identifier"),
        ({"safety_identifier": ["u"]}, "safety_identifier"),
        ({"output_config": "high"}, "output_config"),
        ({"output_config": {}}, "output_config.effort"),
        ({"output_config": {"effort": "ultra"}}, "output_config.effort"),
        ({"output_config": {"effort": "high", "format": {}}}, "output_config.format"),
        ({"reasoning_effort": {"effort": "high", "summary": "auto"}}, "reasoning_effort"),
        ({"reasoning_effort": "ultra"}, "reasoning_effort"),
        ({"reasoning_effort": "HIGH"}, "reasoning_effort"),
        ({"reasoning_effort": None}, "reasoning_effort"),
        ({"reasoning_effort": 1}, "reasoning_effort"),
    ],
)
def test_the_small_chat_parameters_in_any_other_shape_are_refused(
    extra: Mapping[str, Json], param: str
) -> None:
    assert refused({"messages": [USER], **extra}) == param


# --- 7. what stays refused -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "param"),
    [
        ({"service_tier": "priority"}, "service_tier"),
        ({"speed": "fast"}, "speed"),
        ({"prompt_cache_retention": "24h"}, "prompt_cache_retention"),
        ({"prediction": {"type": "content", "content": "x"}}, "prediction"),
        ({"web_search_options": {}}, "web_search_options"),
        ({"tools": [TOOL, {"type": "web_search_20250305", "name": "web_search"}]}, "tools[1].type"),
        ({"context_management": {"edits": []}}, "context_management"),
        ({"include_server_side_tool_invocations": True}, "include_server_side_tool_invocations"),
        ({"audio": {"voice": "alloy"}}, "audio"),
        ({"store": True}, "store"),
        ({"functions": []}, "functions"),
        ({"function_call": "auto"}, "function_call"),
        (
            {"messages": [{"role": "user", "content": [{"type": "file", "file": {}}]}]},
            "messages[0].content[0].type",
        ),
        (
            {"messages": [{"role": "user", "content": [{"type": "document", "source": {}}]}]},
            "messages[0].content[0].type",
        ),
        (
            {"messages": [{"role": "user", "content": [{"type": "input_audio"}]}]},
            "messages[0].content[0].type",
        ),
    ],
)
def test_price_changing_hosted_and_media_fields_stay_refused_with_cache_writes_priced(
    extra: Mapping[str, Json], param: str
) -> None:
    assert refused({"messages": [USER], **extra}, priced=True) == param
