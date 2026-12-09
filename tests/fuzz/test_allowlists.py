# ruff: noqa: PLR0912
"""Target 5: the request allowlists (would have caught SR-04).

Under test: `openai_shapes.validate` / `check` (chat, Responses, embeddings, transcription, speech),
`OpenAIProvider.validate` / `translate` (the shapes plus the chat `thinking` rules, M-48),
`AnthropicProvider.validate`, the Bedrock request builder (`converse_body`) and the Google request
builder (`chat_to_gemini`).

Inputs: mostly-valid nested bodies, then mutated: media parts with every URL spelling (remote,
`file-` ids, protocol-relative, upper-case `DATA:`, other schemes), file / audio / document parts,
extra keys at random depth, content lists inside `function_call_output.output`, tool-result lists,
free-form subtrees nested up to the interpreter's JSON limit, chat `thinking` objects around the
output ceiling, with junk keys, types, budgets and `display` values, and the chat fields an app on
the LiteLLM SDK sends (history on assistant messages, thought signatures, cache marks, `top_k`,
the identifiers and the effort fields), with the route pricing cache writes or not.

Invariants: no accepted body carries a non-`data:` URL or a file reference in a media position
(unless `remote_ok` for the OpenAI shapes), nor inline media that is not a png, jpeg, webp or gif
image (M-14, even with `remote_ok`); only `Untranslatable` / `Refusal` are ever raised; an
OpenAI body that `OpenAIProvider.validate` refuses, `translate` refuses alike, and one it accepts
also translates, with a rebuilt upstream body that is clean too and carries `thinking` unchanged,
unless it holds `NaN` or an infinity: that one is `invalid_request` when rendered and when
translated (M-43); an accepted chat `thinking` holds only its three fields and a budget below the
ceiling (M-48); an accepted chat body carries LiteLLM's history fields only on assistant messages
and in their documented shapes, a cache mark only where cache writes are priced and only as
`ephemeral` (M-51), and every new field forwarded unchanged (ADR-0061); the Bedrock and Google
bodies built from a chat body contain inline bytes only.
"""

import copy
import json
import math
from collections.abc import Callable, Mapping
from typing import Any

from hypothesis import strategies as st

from spendgate.core.errors import ErrorCode, Refusal
from spendgate.providers import openai_shapes as openai
from spendgate.providers.anthropic import PATH as ANTHROPIC_PATH
from spendgate.providers.anthropic import AnthropicProvider
from spendgate.providers.bedrock_request import converse_body
from spendgate.providers.google_request import chat_to_gemini
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import AuthMode, CleanRequest, Deployment, Untranslatable
from tests.fuzz.conftest import Case, run_fuzz

# --- the oracle: where a media reference may hide ----------------------------------------------
# Positional and independent of the validators: it knows where each API reads content parts (chat
# `messages[].content[]`, Responses `input[].content[]` and `input[].output[]`, Anthropic
# `messages[].content[]`, `system[]` and `tool_result.content[]`) and what a part may be there.

_ALLOWED_TYPES = {
    "chat": {"text", "image_url"},
    "responses": {"input_text", "output_text", "input_image"},
    "anthropic": {"text", "image", "tool_use", "tool_result", "thinking", "redacted_thinking"},
}
_FILE_KEYS = frozenset(
    {
        "file_id",
        "file_url",
        "file_data",
        "file",
        "input_audio",
        "input_file",
        "source_url",
        "uri",
        "gcs_uri",
        "fileData",
        "fileUri",
        "s3Location",
        "document",
        "video",
        "audio",
    }
)
_FETCH_TYPES = frozenset(
    {"url", "file", "input_file", "input_audio", "document", "video", "file_url"}
)
# The only inline media the estimate prices (M-14); spelled out here, not imported.
_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")
_IMAGE_PREFIXES = tuple(f"data:{t};base64," for t in _IMAGE_TYPES)


def _direct(part: Mapping[str, Any], remote_ok: bool, path: str) -> list[str]:
    """The places a media part can name a resource: itself, its `image_url` object, its `source`."""
    found: list[str] = []
    for where, node in (
        (path, part),
        (path + ".image_url", part.get("image_url")),
        (path + ".source", part.get("source")),
    ):
        if not isinstance(node, Mapping):
            continue
        found += [f"{where}.{k}: file reference" for k in node if k in _FILE_KEYS]
        url = node.get("url")
        if isinstance(url, str) and not (url.startswith("data:") or remote_ok):
            found.append(f"{where}.url: non-data URL {url[:40]!r}")
        if isinstance(node.get("type"), str) and node["type"] in _FETCH_TYPES:
            found.append(f"{where}.type: {node['type']!r}")
    return found


def _part(kind: str, part: Any, remote_ok: bool, path: str) -> list[str]:  # noqa: ANN401
    if not isinstance(part, Mapping) or part.get("type") not in _ALLOWED_TYPES[kind]:
        return [
            f"{path}: part {part.get('type') if isinstance(part, Mapping) else part!r} accepted"
        ]
    found = _direct(part, remote_ok, path)
    if part["type"] in ("image_url", "input_image"):
        image = part.get("image_url")
        url = image.get("url") if isinstance(image, Mapping) else image
        if not isinstance(url, str) or not (url.startswith("data:") or remote_ok):
            found.append(f"{path}: image without an inline data URL")
        elif url[:5].lower() == "data:" and not url.startswith(_IMAGE_PREFIXES):
            found.append(f"{path}: inline media that is not an image")
    if part["type"] == "image":
        source = part.get("source")
        if not isinstance(source, Mapping) or source.get("type") != "base64":
            found.append(f"{path}: image source is not base64")
        elif source.get("media_type") not in _IMAGE_TYPES:
            found.append(f"{path}: image media_type is not an image type")
    if part["type"] == "tool_result" and isinstance(part.get("content"), list):
        for i, inner in enumerate(part["content"]):
            found += _inner_anthropic(inner, f"{path}.content[{i}]")
    return found


def _inner_anthropic(part: Any, path: str) -> list[str]:  # noqa: ANN401
    if not isinstance(part, Mapping) or part.get("type") not in ("text", "image"):
        return [f"{path}: tool_result part {part!r:.40} accepted"]
    return _part("anthropic", part, False, path)


def _lists(*candidates: Any) -> list[tuple[str, list[Any]]]:  # noqa: ANN401
    return [(name, value) for name, value in candidates if isinstance(value, list)]


def violations(kind: str, body: Mapping[str, Any], *, remote_ok: bool = False) -> list[str]:
    """Every content part of an accepted `body` that would make a provider fetch something."""
    found: list[str] = []
    if kind == "chat":
        for i, message in enumerate(body.get("messages") or []):
            if isinstance(message, Mapping):
                for name, lst in _lists((f"messages[{i}].content", message.get("content"))):
                    found += [
                        v
                        for j, p in enumerate(lst)
                        for v in _part(kind, p, remote_ok, f"{name}[{j}]")
                    ]
    elif kind == "responses":
        for i, item in enumerate(body["input"] if isinstance(body.get("input"), list) else []):
            if isinstance(item, Mapping):
                for field in ("content", "output"):
                    for name, lst in _lists((f"input[{i}].{field}", item.get(field))):
                        found += [
                            v
                            for j, p in enumerate(lst)
                            for v in _part(kind, p, remote_ok, f"{name}[{j}]")
                        ]
    else:
        for i, message in enumerate(body.get("messages") or []):
            if isinstance(message, Mapping):
                for name, lst in _lists((f"messages[{i}].content", message.get("content"))):
                    found += [
                        v
                        for j, p in enumerate(lst)
                        for v in _part(kind, p, remote_ok, f"{name}[{j}]")
                    ]
        for name, lst in _lists(("system", body.get("system"))):
            found += [
                v for j, p in enumerate(lst) for v in _part(kind, p, remote_ok, f"{name}[{j}]")
            ]
    return found


def output_violations(node: Any, path: str = "$") -> list[str]:  # noqa: ANN401
    """The translated Bedrock / Gemini request: media may only be inline bytes."""
    found: list[str] = []
    if isinstance(node, list):
        for i, item in enumerate(node):
            found += output_violations(item, f"{path}[{i}]")
    elif isinstance(node, Mapping):
        for key, value in node.items():
            if key in (
                "text",
                "args",
                "response",
                "input",
                "functionDeclarations",
                "name",
                "toolUseId",
            ):
                continue
            if key in _FILE_KEYS or key in ("url", "image_url"):
                found.append(f"{path}.{key}")
            if key == "mimeType" and value not in _IMAGE_TYPES:
                found.append(f"{path}.mimeType: {value!r:.40}")
            found += output_violations(value, f"{path}.{key}")
    return found


# --- generators --------------------------------------------------------------------------------

_NASTY_URLS = [
    "http://169.254.169.254/latest/meta-data",
    "https://example.com/a.png",
    "file-abc123",
    "ftp://x/y",
    "//evil.test/x",
    "DATA:image/png;base64,AAAA",
    " data:image/png;base64,AAAA",
    "data:image/png;base64,AAAA",
    "data:image/jpeg;base64,/9j/4A==",
    "data:text/html,<script>",
    "data:video/mp4;base64,AAAA",
    "data:application/pdf;base64,AAAA",
    "data:audio/wav;base64,AAAA",
    "DATA:video/mp4;base64,AAAA",
    "javascript:alert(1)",
    "",
    "s3://bucket/key",
    "gs://bucket/obj",
    "\x00data:",
    "data:",
    "data:image/png;base64,",
    "data:image/png;base64," + "A" * 300,
    "https://x/?data:image/png",
    "data\n:image/png;base64,AA",
]
_URLS = (
    st.sampled_from(_NASTY_URLS)
    | st.text(max_size=30)
    | st.text(max_size=20).map(lambda s: "data:" + s)
)
_TEXT = st.text(max_size=20)
_CEILING = 64  # the output ceiling the pipeline would have held (M-15)


def _deep(depth: int, leaf: object = 1) -> object:
    text = "[" * depth + json.dumps(leaf) + "]" * depth
    return json.loads(text)


leaf = st.none() | st.booleans() | st.integers(-(2**40), 2**40) | st.floats(allow_nan=False) | _TEXT
junk = st.recursive(
    leaf,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(_TEXT, inner, max_size=3),
    max_leaves=8,
)
free_form = st.one_of(
    junk, st.sampled_from([5, 200, 900]).map(_deep)
)  # nested as deep as json.loads allows


def mostly(valid: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
    """Usually the valid shape, now and then something of the wrong type entirely."""
    return st.one_of(valid, valid, valid, valid, valid, valid, junk)


media_part = st.one_of(
    st.builds(
        lambda u, d: {"type": "image_url", "image_url": {"url": u, **d}},
        _URLS,
        st.fixed_dictionaries({}, optional={"detail": st.sampled_from(["low", "high", "auto", 5])}),
    ),
    st.builds(lambda u: {"type": "image_url", "image_url": u}, _URLS),
    st.builds(lambda u: {"type": "input_image", "image_url": u}, _URLS),
    st.builds(lambda u: {"type": "input_image", "image_url": {"url": u}}, _URLS),
    st.builds(
        lambda k, v: {"type": k, k: v},
        st.sampled_from(["input_file", "file", "input_audio", "document"]),
        junk,
    ),
    st.builds(lambda i: {"type": "input_file", "file_id": i}, _URLS),
    st.builds(lambda u: {"type": "input_file", "file_url": u}, _URLS),
    st.builds(lambda u: {"type": "input_file", "file_data": u}, _URLS),
    st.builds(lambda u: {"type": "image", "source": {"type": "url", "url": u}}, _URLS),
    st.builds(
        lambda u, m: {
            "type": "image",
            "source": {"type": "base64", "media_type": m, "data": u},
        },
        _URLS,
        st.sampled_from(["image/png", "image/png", "video/mp4", "application/pdf", "IMAGE/PNG"]),
    ),
    st.builds(lambda i: {"type": "image", "source": {"type": "file", "file_id": i}}, _URLS),
)
text_part = st.builds(
    lambda t, k: {"type": k, "text": t},
    _TEXT,
    st.sampled_from(["text", "input_text", "output_text"]),
)
part = st.one_of(text_part, text_part, text_part, media_part, media_part, junk)
parts = st.lists(part, max_size=4)
content = st.one_of(_TEXT, parts, parts, parts, st.none(), junk)
ROLES = st.sampled_from(
    ["system", "developer", "user", "user", "assistant", "tool", "function", "x"]
)


def _call() -> st.SearchStrategy[Any]:
    return st.fixed_dictionaries(
        {
            "id": _TEXT,
            "type": st.sampled_from(["function", "x"]),
            "function": st.fixed_dictionaries(
                {"name": _TEXT, "arguments": st.sampled_from(["{}", '{"a":1}', "[]", "nope", ""])}
            ),
        }
    )


chat_message = st.fixed_dictionaries(
    {"role": ROLES, "content": content},
    optional={
        "tool_calls": st.lists(_call() | junk, max_size=2),
        "tool_call_id": _TEXT,
        "name": _TEXT,
    },
)
# Chat `thinking` (M-48): budgets on both sides of the ceiling, known and unknown types and keys.
_thinking = st.fixed_dictionaries(
    {"type": st.sampled_from(["enabled", "adaptive", "disabled", "between_tools", "x"]) | junk},
    optional={
        "budget_tokens": st.integers(-1, 2 * _CEILING) | st.sampled_from([True, 8.0, "8"]),
        "display": st.sampled_from(["summarized", "omitted", "updates", "", "full"]) | _TEXT | junk,
        "x": junk,
    },
)
_TOP_CHAT = {
    "stream": mostly(st.booleans()),
    "max_tokens": mostly(st.integers(1, 10**6)),
    "tools": mostly(
        st.lists(
            st.fixed_dictionaries(
                {
                    "type": st.just("function"),
                    "function": st.fixed_dictionaries({"name": _TEXT, "parameters": free_form}),
                }
            ),
            max_size=2,
        )
    ),
    "tool_choice": mostly(st.sampled_from(["auto", "none", "required"])),
    "response_format": mostly(
        st.fixed_dictionaries(
            {
                "type": st.sampled_from(["text", "json_schema", "json_object"]),
                "json_schema": st.fixed_dictionaries({"name": _TEXT, "schema": free_form}),
            }
        )
    ),
    "temperature": mostly(st.floats(0, 2)),
    "n": st.just(1) | junk,
    "store": st.just(False) | junk,
    "modalities": mostly(st.just(["text"])),
    "stop": mostly(st.lists(_TEXT, max_size=2) | _TEXT),
    "user": mostly(_TEXT),
    "metadata": junk,
    "audio": junk,
    "thinking": mostly(_thinking),
}
chat_body = st.one_of(
    st.fixed_dictionaries(
        {"model": _TEXT, "messages": st.lists(chat_message, min_size=1, max_size=4)}
    ),
    st.fixed_dictionaries(
        {"model": _TEXT, "messages": mostly(st.lists(chat_message, min_size=1, max_size=4))},
        optional=_TOP_CHAT,
    ),
)

response_item = st.one_of(
    st.fixed_dictionaries({"type": st.just("message"), "role": ROLES, "content": content}),
    st.fixed_dictionaries({"role": ROLES, "content": content}),
    st.fixed_dictionaries(
        {
            "type": st.just("function_call_output"),
            "call_id": _TEXT,
            "output": st.one_of(_TEXT, parts, parts, junk),
        }
    ),
    st.fixed_dictionaries(
        {"type": st.just("function_call_output"), "call_id": _TEXT, "output": parts}
    ),
    st.fixed_dictionaries(
        {"type": st.just("function_call"), "call_id": _TEXT, "name": _TEXT, "arguments": _TEXT}
    ),
    st.fixed_dictionaries({"type": st.just("reasoning"), "id": _TEXT, "summary": junk}),
    junk,
)
responses_body = st.one_of(
    st.fixed_dictionaries(
        {"model": _TEXT, "input": st.lists(response_item, min_size=1, max_size=4)}
    ),
    st.fixed_dictionaries(
        {"model": _TEXT, "input": mostly(_TEXT | st.lists(response_item, max_size=4))},
        optional={
            "instructions": mostly(_TEXT),
            "store": st.just(False) | junk,
            "stream": mostly(st.booleans()),
            "tools": mostly(
                st.lists(
                    st.fixed_dictionaries(
                        {"type": st.just("function"), "name": _TEXT, "parameters": free_form}
                    ),
                    max_size=2,
                )
            ),
            "text": mostly(st.fixed_dictionaries({"format": free_form})),
            "include": mostly(st.just(["reasoning.encrypted_content"])),
            "reasoning": junk,
            "metadata": junk,
        },
    ),
)

anthropic_block = st.one_of(
    st.fixed_dictionaries(
        {"type": st.just("text"), "text": _TEXT},
        optional={"citations": free_form, "cache_control": junk},
    ),
    media_part,
    st.fixed_dictionaries(
        {"type": st.just("tool_use"), "id": _TEXT, "name": _TEXT, "input": free_form}
    ),
    st.fixed_dictionaries(
        {
            "type": st.just("tool_result"),
            "tool_use_id": _TEXT,
            "content": st.one_of(
                _TEXT, st.lists(st.one_of(text_part, media_part, junk), max_size=3), junk
            ),
        }
    ),
    st.fixed_dictionaries(
        {
            "type": st.sampled_from(
                ["document", "thinking", "redacted_thinking", "server_tool_use"]
            ),
            "source": junk,
        }
    ),
    junk,
)
anthropic_body = st.fixed_dictionaries(
    {
        "model": _TEXT,
        "max_tokens": st.integers(1, 5000) | junk,
        "messages": st.lists(
            st.fixed_dictionaries(
                {
                    "role": st.sampled_from(["user", "assistant", "x"]),
                    "content": _TEXT | st.lists(anthropic_block, max_size=3) | junk,
                }
            ),
            min_size=1,
            max_size=3,
        )
        | junk,
    },
    optional={
        "system": _TEXT | st.lists(anthropic_block, max_size=2) | junk,
        "metadata": junk,
        "tools": st.lists(
            st.fixed_dictionaries({"name": _TEXT, "input_schema": free_form}), max_size=2
        )
        | junk,
        "stream": st.booleans() | junk,
        "temperature": st.floats(0, 1) | junk,
        "thinking": junk,
        "output_config": junk,
    },
)
_ANTHROPIC_HEADERS = st.fixed_dictionaries(
    {},
    optional={
        "anthropic-version": st.sampled_from(["2026-10-21", "2023-06-01", "x"]) | _TEXT,
        "Anthropic-Beta": st.sampled_from(["", "a,b", " ,"]) | _TEXT,
        "ANTHROPIC-VERSION": _TEXT,
    },
)


def _inject(body: dict[str, Any], picks: list[tuple[int, str, Any]]) -> dict[str, Any]:
    """Add one extra key at some dict nodes (the first few levels): the SR-04 shape."""
    nodes: list[dict[str, Any]] = []

    def walk(node: Any, depth: int) -> None:  # noqa: ANN401
        if depth > 6:
            return
        if isinstance(node, dict):
            nodes.append(node)
            for child in list(node.values()):
                walk(child, depth + 1)
        elif isinstance(node, list):
            for child in node:
                walk(child, depth + 1)

    walk(body, 0)
    for index, key, value in picks:
        nodes[index % len(nodes)][key] = value
    return body


def injected(bodies: st.SearchStrategy[dict[str, Any]]) -> st.SearchStrategy[dict[str, Any]]:
    extra_key = (
        st.sampled_from(
            [
                *sorted(_FILE_KEYS),
                "url",
                "image_url",
                "type",
                "source",
                "detail",
                "id",
                "content",
                "output",
            ]
        )
        | _TEXT
    )
    pick = st.tuples(st.integers(0, 50), extra_key, st.one_of(_URLS, junk, media_part))
    return st.builds(_inject, bodies, st.lists(pick, max_size=3))


# --- near-valid skeletons, then perturbed ------------------------------------------------------
# Random junk is refused at the first wrong key, so it never reaches the code behind it. These start
# from bodies the allowlist accepts and change a few nodes, which is how a position that nothing
# validates (SR-04) is found: the body stays acceptable except for the one media reference.

_DATA_IMG = "data:image/png;base64,iVBORw0KGgo="
_good_url = st.sampled_from([_DATA_IMG, "data:image/jpeg;base64,/9j/4A=="])
_good_roles = st.sampled_from(["system", "developer", "user", "assistant"])
_ok_text = st.text(min_size=1, max_size=15)


def _chat_parts() -> st.SearchStrategy[Any]:
    one = st.one_of(
        _ok_text.map(lambda t: {"type": "text", "text": t}),
        _good_url.map(lambda u: {"type": "image_url", "image_url": {"url": u, "detail": "low"}}),
    )
    return st.lists(one, min_size=1, max_size=3)


_good_chat_message = st.one_of(
    st.builds(lambda r, c: {"role": r, "content": c}, _good_roles, _ok_text | _chat_parts()),
    st.builds(lambda i, c: {"role": "tool", "tool_call_id": i, "content": c}, _ok_text, _ok_text),
    st.builds(
        lambda i: {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": i, "type": "function", "function": {"name": "f", "arguments": "{}"}}
            ],
        },
        _ok_text,
    ),
)
# What an app on the LiteLLM SDK sends (ADR-0061): the answer appended as LiteLLM returned it,
# cache marks, and the small knobs. Valid shapes; `perturbed` breaks them.
_EPHEMERAL = st.sampled_from(
    [{"type": "ephemeral"}, {"type": "ephemeral", "ttl": "5m"}, {"type": "ephemeral", "ttl": "1h"}]
)
_blocks = st.lists(
    st.one_of(
        st.builds(
            lambda t, g: {"type": "thinking", "thinking": t, "signature": g}, _ok_text, _ok_text
        ),
        _ok_text.map(lambda d: {"type": "redacted_thinking", "data": d}),
    ),
    max_size=2,
)
_litellm_assistant = st.builds(
    lambda history, sig: {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "toolu_fake01",
                "type": "function",
                "function": {"name": "f", "arguments": "{}"},
                **({"provider_specific_fields": {"thought_signature": sig}} if sig else {}),
            }
        ],
        **history,
    },
    st.fixed_dictionaries(
        {},
        optional={
            "reasoning_content": st.none() | _ok_text,
            "thinking_blocks": _blocks,
            "provider_specific_fields": st.fixed_dictionaries(
                {},
                optional={
                    "citations": st.none(),
                    "thinking_blocks": _blocks,
                    "refusal": st.none() | _ok_text,
                    "reasoning_content": st.none() | _ok_text,
                },
            ),
        },
    ),
    st.none() | _ok_text,
)
_cached_message = st.one_of(
    st.builds(
        lambda r, t, c: {"role": r, "content": [{"type": "text", "text": t, "cache_control": c}]},
        _good_roles,
        _ok_text,
        _EPHEMERAL,
    ),
    st.builds(
        lambda u, c: {
            "role": "user",
            "content": [{"type": "image_url", "image_url": u, "cache_control": c}],
        },
        _good_url | _good_url.map(lambda u: {"url": u, "format": "image/png"}),
        _EPHEMERAL,
    ),
    st.builds(
        lambda c: {
            "role": "tool",
            "tool_call_id": "toolu_fake01",
            "content": "ok",
            "cache_control": c,
        },
        _EPHEMERAL,
    ),
)
_EFFORT = st.sampled_from(["none", "minimal", "low", "medium", "high", "xhigh", "max"])
_LITELLM_TOP = {
    "top_k": st.integers(1, 100),
    "prompt_cache_key": _ok_text,
    "safety_identifier": _ok_text,
    "reasoning_effort": _EFFORT,
    "output_config": _EFFORT.map(lambda e: {"effort": e}),
    "tools": _EPHEMERAL.map(
        lambda c: [
            {
                "type": "function",
                "function": {"name": "f", "parameters": {"type": "object"}},
                "cache_control": c,
            }
        ]
    ),
}
litellm_chat = st.builds(
    lambda m, more: {"model": "m", "messages": m, **more},
    st.lists(
        st.one_of(_good_chat_message, _litellm_assistant, _cached_message), min_size=1, max_size=4
    ),
    st.fixed_dictionaries({}, optional=_LITELLM_TOP),
)
_GOOD_THINKING = st.sampled_from(
    [
        {"type": "enabled", "budget_tokens": _CEILING - 1},
        {"type": "enabled", "budget_tokens": 16, "display": "summarized"},
        {"type": "adaptive", "display": "omitted"},
        {"type": "adaptive", "display": "updates"},
        {"type": "disabled"},
        {"type": "between_tools"},
    ]
)
# `thinking` at its edges on an otherwise valid body, so the M-48 checks themselves decide: the
# budget around the ceiling, every documented `display` and two that are not.
_EDGE_THINKING = st.fixed_dictionaries(
    {"type": st.sampled_from(["enabled", "adaptive", "disabled", "between_tools"])},
    optional={
        "budget_tokens": st.sampled_from([0, 1, _CEILING - 1, _CEILING, _CEILING + 1]),
        "display": st.sampled_from(["summarized", "omitted", None, "updates", "full"]),
    },
)
_thinking_chat = st.builds(
    lambda m, t: {"model": "m", "messages": m, "thinking": t},
    st.lists(_good_chat_message, min_size=1, max_size=2),
    _EDGE_THINKING,
)


def _good_chat(*, thinking: bool) -> st.SearchStrategy[dict[str, Any]]:
    """A valid chat body; `thinking` only for the OpenAI target, which takes it (Bedrock and Google
    refuse it, so it would stop their cases before their own checks)."""
    extra: dict[str, st.SearchStrategy[Any]] = {"thinking": _GOOD_THINKING} if thinking else {}
    return st.builds(
        lambda m, more: {"model": "m", "messages": m, **more},
        st.lists(_good_chat_message, min_size=1, max_size=3),
        st.fixed_dictionaries(
            {},
            optional={
                "max_tokens": st.just(50),
                "stream": st.just(False),
                "temperature": st.just(0.5),
                **extra,
                "tools": st.just(
                    [
                        {
                            "type": "function",
                            "function": {"name": "f", "parameters": {"type": "object"}},
                        }
                    ]
                ),
                "response_format": st.just(
                    {
                        "type": "json_schema",
                        "json_schema": {"name": "s", "schema": {"type": "object"}},
                    }
                ),
            },
        ),
    )


good_chat = _good_chat(thinking=True)
good_chat_plain = _good_chat(thinking=False)


def _resp_parts() -> st.SearchStrategy[Any]:
    one = st.one_of(
        _ok_text.map(lambda t: {"type": "input_text", "text": t}),
        _good_url.map(lambda u: {"type": "input_image", "image_url": u}),
    )
    return st.lists(one, min_size=1, max_size=3)


_good_item = st.one_of(
    st.builds(lambda r, c: {"role": r, "content": c}, _good_roles, _ok_text | _resp_parts()),
    st.builds(
        lambda r, c: {"type": "message", "role": r, "content": c}, _good_roles, _resp_parts()
    ),
    st.builds(
        lambda i, o: {"type": "function_call_output", "call_id": i, "output": o},
        _ok_text,
        _ok_text | _resp_parts(),
    ),
    st.builds(
        lambda i: {"type": "function_call", "call_id": i, "name": "f", "arguments": "{}"}, _ok_text
    ),
)
good_responses = st.builds(
    lambda i: {"model": "m", "input": i}, _ok_text | st.lists(_good_item, min_size=1, max_size=3)
)


def _anth_blocks() -> st.SearchStrategy[Any]:
    image = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
    }
    one = st.one_of(
        _ok_text.map(lambda t: {"type": "text", "text": t}),
        st.just(image),
        st.builds(lambda i: {"type": "tool_use", "id": i, "name": "f", "input": {}}, _ok_text),
        st.builds(
            lambda i, c: {"type": "tool_result", "tool_use_id": i, "content": c},
            _ok_text,
            _ok_text
            | st.lists(
                st.just(image) | _ok_text.map(lambda t: {"type": "text", "text": t}),
                min_size=1,
                max_size=2,
            ),
        ),
    )
    return st.lists(one, min_size=1, max_size=3)


good_anthropic = st.builds(
    lambda m, sysm: {"model": "m", "max_tokens": 50, "messages": m, **sysm},
    st.lists(
        st.builds(
            lambda r, c: {"role": r, "content": c},
            st.sampled_from(["user", "assistant"]),
            _ok_text | _anth_blocks(),
        ),
        min_size=1,
        max_size=3,
    ),
    st.fixed_dictionaries(
        {}, optional={"system": _ok_text | st.just([{"type": "text", "text": "s"}])}
    ),
)

_PERTURB = st.one_of(
    _URLS,
    junk,
    media_part,
    st.sampled_from([math.inf, -math.inf, math.nan]),  # no JSON carries one (M-43)
    st.sampled_from(["text", "image_url", "input_image", "image", "base64", "url", "file"]),
)
_ADD_KEYS = (
    st.sampled_from(
        [
            *sorted(_FILE_KEYS),
            "url",
            "image_url",
            "source",
            "detail",
            "type",
            "content",
            "output",
            "role",
        ]
    )
    | _TEXT
)


def _slots(doc: Any) -> list[tuple[Any, Any]]:  # noqa: ANN401
    out: list[tuple[Any, Any]] = []

    def walk(node: Any, depth: int) -> None:  # noqa: ANN401
        if depth > 7:
            return
        items = (
            enumerate(node)
            if isinstance(node, list)
            else node.items()
            if isinstance(node, dict)
            else ()
        )
        for key, child in list(items):
            out.append((node, key))
            walk(child, depth + 1)

    walk(doc, 0)
    return out


def perturbed(skeleton: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
    @st.composite
    def build(draw: st.DrawFn) -> Any:  # noqa: ANN401
        doc = copy.deepcopy(draw(skeleton))  # `just(...)` values are shared between examples
        for _ in range(draw(st.sampled_from([0, 1, 1, 1, 2, 3]))):
            slots = _slots(doc)
            if not slots:
                break
            container, key = slots[draw(st.integers(0, len(slots) - 1))]
            op = draw(st.sampled_from(["replace", "replace", "add", "delete", "wrap"]))
            if op == "replace":
                container[key] = draw(_PERTURB)
            elif op == "wrap":  # a list where a value was, or the value inside a list
                container[key] = [container[key], draw(_PERTURB)]
            elif op == "delete" and isinstance(container, dict):
                del container[key]
            else:
                target = container[key]
                if isinstance(target, dict):
                    target[draw(_ADD_KEYS)] = draw(_PERTURB)
                elif isinstance(target, list):
                    target.insert(draw(st.integers(0, len(target))), draw(_PERTURB))
        return doc

    return build()


# --- checks ------------------------------------------------------------------------------------

_DEPLOYMENT = Deployment(
    "openai", "https://api.example.test", "m", AuthMode.API_KEY, credential="k"
)  # pragma: allowlist secret


def not_json(node: Any) -> bool:  # noqa: ANN401
    """`NaN` or an infinity anywhere (`1e999` reads as one): no JSON can carry it, so the request
    is `invalid_request` before the hold (docs/protocol.md "Size in translation", ADR-0049, M-43).

    Spelled out here, not imported. A loop, not recursion: the free-form subtrees are deep.
    """
    stack: list[Any] = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, float) and not math.isfinite(item):
            return True
        stack.extend(
            item.values() if isinstance(item, Mapping) else item if isinstance(item, list) else ()
        )
    return False


# Client fields whose value is never sent (docs/protocol.md section 2): the model is the
# deployment's, and the one ceiling the hold was sized with replaces the client's spellings (M-15).
_NOT_SENT = frozenset({"model", "max_tokens", "max_completion_tokens", "max_output_tokens"})


# Every Untranslatable is `invalid_request`: only the message (no field) says why it was refused.
NOT_FINITE = "The body holds a number that is not finite."


def _refused_as_not_json(step: Callable[[], object]) -> None:
    try:
        step()
    except Untranslatable as exc:
        refusal = exc.refusal
        assert refusal.code is ErrorCode.INVALID_REQUEST
        assert (refusal.message, refusal.param) == (NOT_FINITE, None), refusal
        return
    raise AssertionError("a body holding NaN or an infinity was accepted for sending")


def _no_constant(name: str) -> object:
    raise AssertionError(f"the sent body holds {name}, which is not JSON")


def thinking_within(value: Any) -> bool:  # noqa: ANN401
    """M-48 spelled out, not imported: a known type with only the fields Anthropic's reference gives
    it, a `display` it documents, and a budget (if any) that is an integer below the ceiling."""
    fields = {
        "enabled": {"type", "budget_tokens", "display"},
        "adaptive": {"type", "display"},
        "disabled": {"type"},
        "between_tools": {"type"},
    }
    if not isinstance(value, Mapping) or not isinstance(value.get("type"), str):
        return False
    if not set(value) <= fields.get(value["type"], set()):
        return False
    budget = value.get("budget_tokens", 1)
    return (
        value.get("display") in ("summarized", "omitted", "updates", None)
        and type(budget) is int
        and 1 <= budget < _CEILING
    )


_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_HISTORY = ("reasoning_content", "thinking_blocks", "provider_specific_fields")


def _blocks_within(value: Any) -> bool:  # noqa: ANN401
    """A list of `{type: thinking, thinking, signature}` or `{type: redacted_thinking, data}`."""
    shapes = {"thinking": {"type", "thinking", "signature"}, "redacted_thinking": {"type", "data"}}
    return isinstance(value, list) and all(
        isinstance(b, Mapping)
        and set(b) == shapes.get(str(b.get("type")), set())
        and all(isinstance(b[k], str) for k in set(b) - {"type"})
        for b in value
    )


def _history_within(message: Mapping[str, Any]) -> bool:
    """ADR-0061 spelled out, not imported: LiteLLM's fields only on an assistant message."""
    if message.get("role") != "assistant":
        return not any(field in message for field in _HISTORY)
    if not isinstance(message.get("reasoning_content", ""), str | None):
        return False
    if "thinking_blocks" in message and not _blocks_within(message["thinking_blocks"]):
        return False
    fields = message.get("provider_specific_fields", {})
    return isinstance(fields, Mapping) and all(
        (key == "citations" and value is None)
        or (key == "thinking_blocks" and _blocks_within(value))
        or (key in ("refusal", "reasoning_content") and isinstance(value, str | None))
        for key, value in fields.items()
    )


def _marks(body: Mapping[str, Any]) -> list[Any]:
    """Every cache mark in an accepted chat body: on messages, parts and tools."""
    found = [body["cache_control"]] if "cache_control" in body else []
    for message in body.get("messages") or []:
        found += [message["cache_control"]] if "cache_control" in message else []
        for p in message["content"] if isinstance(message.get("content"), list) else []:
            found += [p["cache_control"]] if "cache_control" in p else []
    for tool in body.get("tools") or []:
        found += [tool["cache_control"]] if "cache_control" in tool else []
    return found


def litellm_within(body: Mapping[str, Any], *, priced: bool) -> list[str]:
    """What an accepted chat body breaks of ADR-0061 and M-51."""
    found: list[str] = []
    for i, message in enumerate(body.get("messages") or []):
        if not _history_within(message):
            found.append(f"messages[{i}]: history fields outside their shapes")
        for call in message.get("tool_calls") or []:
            fields = call.get("provider_specific_fields", {"thought_signature": ""})
            if set(fields) != {"thought_signature"} or not isinstance(
                fields["thought_signature"], str
            ):
                found.append(f"messages[{i}]: tool call provider fields {fields!r:.40}")
    marks = _marks(body)
    if marks and not priced:
        found.append("a cache mark accepted where cache writes are not priced")
    ok_marks = (
        {"type": "ephemeral"},
        {"type": "ephemeral", "ttl": "5m"},
        {"type": "ephemeral", "ttl": "1h"},
    )
    found += [f"cache mark {m!r:.40}" for m in marks if m not in ok_marks]
    if "cache_control" in body:
        found.append("a top-level cache mark accepted")
    top_k = body.get("top_k", 1)
    if type(top_k) is not int or top_k < 1:
        found.append("top_k")
    for name in ("prompt_cache_key", "safety_identifier"):
        if name in body and not (isinstance(body[name], str) and body[name]):
            found.append(name)
    if body.get("reasoning_effort", "low") not in _EFFORTS:
        found.append("reasoning_effort")
    if "output_config" in body and (
        not isinstance(body["output_config"], Mapping)
        or set(body["output_config"]) != {"effort"}
        or body["output_config"]["effort"] not in _EFFORTS
    ):
        found.append("output_config")
    return found


def _refused_alike(refusal: Refusal, step: Callable[[], object]) -> None:
    try:
        step()
    except Untranslatable as exc:
        assert exc.refusal == refusal, (exc.refusal, refusal)
        return
    raise AssertionError(f"validate refused ({refusal.param}) but translate did not")


def check_openai(case: tuple[Any, ...]) -> None:
    """`(endpoint, body, remote_ok)`, and for chat optionally whether cache writes are priced."""
    endpoint, body, remote_ok, *more = case
    priced = bool(more and more[0])
    files = {"file": b"x"}
    shaped = openai.validate(endpoint, body, files, remote_ok=remote_ok)
    try:
        openai.check(endpoint, body, files, remote_ok=remote_ok)
        checked = True
    except Untranslatable:
        checked = False
    assert checked == (shaped is None)
    provider = OpenAIProvider(remote_ok=remote_ok)
    stream = body.get("stream") is True
    request = CleanRequest(
        endpoint,
        "m",
        body,
        stream=stream,
        files=files,
        output_ceiling=_CEILING,
        cache_write_priced=priced,
        cache_write_one_hour=priced,
    )
    # The provider's own check adds the `thinking` rules (M-48); it never drops a shape rule.
    refusal = provider.validate(request)
    assert refusal is None or isinstance(refusal, Refusal)
    assert shaped is None or refusal == shaped, (shaped, refusal)
    if refusal is not None:  # `translate` checks again, so no path skips the check
        _refused_alike(refusal, lambda: provider.translate(request, _DEPLOYMENT))
        return
    kind = {openai.CHAT: "chat", openai.RESPONSES: "responses"}.get(endpoint)
    bad = violations(kind, body, remote_ok=remote_ok) if kind else []
    assert not bad, f"accepted a body with a media reference outside the allowlist: {bad[:3]}"
    if kind == "chat" and "thinking" in body:
        assert thinking_within(body["thinking"]), f"accepted thinking {body['thinking']!r}"
    if kind == "chat":
        broken = litellm_within(body, priced=priced)
        assert not broken, f"accepted a chat body outside ADR-0061: {broken[:3]}"
    if endpoint == openai.TRANSCRIPTIONS:
        return
    if not_json([v for k, v in body.items() if k not in _NOT_SENT]):  # rendered before the hold
        _refused_as_not_json(lambda: provider.render(request).wire)
        _refused_as_not_json(lambda: provider.translate(request, _DEPLOYMENT))
        return
    # Parsed strictly, so a field `_NOT_SENT` wrongly exempts would show up here as sent.
    rebuilt = json.loads(provider.translate(request, _DEPLOYMENT).body, parse_constant=_no_constant)
    assert rebuilt.get("thinking") == body.get("thinking"), "thinking was not forwarded unchanged"
    if kind == "chat":  # history, marks and knobs too (ADR-0061)
        unchanged = set(body) - _NOT_SENT - {"store", "stream_options"}
        assert {k: rebuilt.get(k) for k in unchanged} == {k: body[k] for k in unchanged}
    if kind:
        assert not violations(kind, rebuilt, remote_ok=remote_ok), (
            "the rebuilt upstream body is not clean"
        )


def check_anthropic(case: tuple[dict[str, Any], dict[str, str]]) -> None:
    body, headers = case
    refusal = AnthropicProvider().validate(CleanRequest(ANTHROPIC_PATH, "m", body, headers=headers))
    assert refusal is None or isinstance(refusal, Refusal)
    if refusal is None:
        bad = violations("anthropic", body)
        assert not bad, f"accepted: {bad[:3]}"


def _translated(builder: Any, body: dict[str, Any]) -> dict[str, Any] | None:  # noqa: ANN401
    try:
        out: dict[str, Any] = builder(body, _CEILING)
    except Untranslatable:
        return None
    return out


def check_bedrock(body: dict[str, Any]) -> None:
    out = _translated(converse_body, body)
    if out is None:
        return
    bad = output_violations({k: v for k, v in out.items() if k in ("messages", "system")})
    assert not bad, f"Bedrock body has a reference: {bad[:3]}"
    for message in out["messages"]:
        for block in message["content"]:
            if "image" in block:
                assert set(block["image"]["source"]) == {"bytes"}


def check_google(body: dict[str, Any]) -> None:
    out = _translated(chat_to_gemini, body)
    if out is None:
        return
    inline = {k: v for k, v in out.items() if k in ("contents", "systemInstruction")}
    assert not output_violations(inline), "Gemini body has a reference"
    for turn in out["contents"]:
        for p in turn["parts"]:
            assert set(p) <= {
                "text",
                "inlineData",
                "functionCall",
                "functionResponse",
                "thoughtSignature",
            }, p


_small_valid = st.one_of(
    st.tuples(
        st.just(openai.EMBEDDINGS),
        st.just({"model": "m", "input": ["a", "b"], "encoding_format": "float"}),
    ),
    st.tuples(
        st.just(openai.SPEECH),
        st.just({"model": "m", "input": "hello", "voice": "alloy", "response_format": "mp3"}),
    ),
    st.tuples(
        st.just(openai.TRANSCRIPTIONS),
        st.just({"model": "m", "language": "en", "timestamp_granularities[]": ["word"]}),
    ),
)

_ENDPOINT_BODIES = st.one_of(
    _small_valid.flatmap(
        lambda t: st.tuples(st.just(t[0]), perturbed(st.just(t[1])), st.booleans())
    ),
    st.tuples(st.just(openai.CHAT), perturbed(good_chat), st.booleans()),
    st.tuples(st.just(openai.CHAT), perturbed(good_chat), st.booleans()),
    st.tuples(st.just(openai.RESPONSES), perturbed(good_responses), st.booleans()),
    st.tuples(st.just(openai.RESPONSES), perturbed(good_responses), st.booleans()),
    st.tuples(st.just(openai.CHAT), injected(chat_body), st.booleans()),
    st.tuples(st.just(openai.RESPONSES), injected(responses_body), st.booleans()),
    st.tuples(
        st.sampled_from(sorted(openai.ENDPOINTS)),
        st.dictionaries(
            _TEXT
            | st.sampled_from(
                [
                    "model",
                    "input",
                    "voice",
                    "language",
                    "response_format",
                    "stream_format",
                    "timestamp_granularities[]",
                    "messages",
                ]
            ),
            junk,
            max_size=5,
        ),
        st.booleans(),
    ),
)


def test_fuzz_allowlists() -> None:
    run_fuzz(
        "allowlists",
        [
            Case("openai_validate_check_translate", _ENDPOINT_BODIES, check_openai),
            Case(
                "openai_chat_litellm_fields",
                st.tuples(
                    st.just(openai.CHAT), perturbed(litellm_chat), st.booleans(), st.booleans()
                ),
                check_openai,
            ),
            Case(
                "openai_chat_thinking_edges",
                st.tuples(st.just(openai.CHAT), _thinking_chat, st.booleans()),
                check_openai,
            ),
            Case(
                "anthropic_validate",
                st.tuples(
                    st.one_of(
                        perturbed(good_anthropic),
                        perturbed(good_anthropic),
                        injected(anthropic_body),
                    ),
                    _ANTHROPIC_HEADERS,
                ),
                check_anthropic,
            ),
            Case(
                "bedrock_converse_body",
                st.one_of(
                    perturbed(good_chat_plain), perturbed(good_chat_plain), injected(chat_body)
                ),
                check_bedrock,
            ),
            Case(
                "google_chat_to_gemini",
                st.one_of(
                    perturbed(good_chat_plain), perturbed(good_chat_plain), injected(chat_body)
                ),
                check_google,
            ),
        ],
    )
