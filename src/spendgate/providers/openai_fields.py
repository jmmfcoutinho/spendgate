"""Chat fields that `openai_shapes` delegates: what an agent app sends through LiteLLM.

An app built on the LiteLLM SDK appends the model's answer to its history as it came back, so an
assistant message carries LiteLLM's own fields: the thinking text and its signed blocks, and on a
tool call Gemini's thought signature. All of it is sent and billed as input: the estimate counts
those fields at the larger of their bytes and the heuristic (M-42). Each is checked here to its one
documented shape; anything else is refused with its full path (ADR-0061). Here and not in
`openai_shapes`, which is near its size limit; it imports only `core` and the port.
"""

from collections.abc import Collection, Mapping
from typing import NoReturn

from spendgate.core.media import IMAGE_MIME_TYPES, IMAGE_URL_RULE, inline_image, is_remote
from spendgate.providers.port import Json, Untranslatable

# `reasoning_effort` and `output_config.effort`: the values the OpenAI reference and Anthropic's
# effort parameter document between them. An unknown value or an object is refused (fail closed).
REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
# Image detail levels the OpenAI vision guide documents; an unknown one could bill more (M-14).
DETAIL = frozenset({"auto", "low", "high", "original"})
# Our own bound for the two identifiers, not a provider's: they are labels, never content.
MAX_ID_CHARS = 256
# Fields LiteLLM sets on an assistant message it returns; accepted on assistant messages only.
ASSISTANT_KEYS = frozenset({"reasoning_content", "thinking_blocks", "provider_specific_fields"})
_BLOCK_KEYS: Mapping[str, frozenset[str]] = {
    "thinking": frozenset({"type", "thinking", "signature"}),
    "redacted_thinking": frozenset({"type", "data"}),
}
_NULLABLE_STRINGS = frozenset({"refusal", "reasoning_content"})


def _refuse(param: str, why: str) -> NoReturn:
    # Names the field, never its value: values may be user content.
    raise Untranslatable(f"{param} {why}", param)


def _obj(value: Json, param: str) -> Mapping[str, Json]:
    if not isinstance(value, Mapping):
        _refuse(param, "must be an object")
    return value


def _only(obj: Mapping[str, Json], allowed: Collection[str], param: str) -> None:
    for key in obj:
        if key not in allowed:
            _refuse(f"{param}.{key}", "is not supported")


def one_of(value: Json, allowed: Collection[str], param: str) -> None:
    """Refuses `param` unless `value` is one of the strings in `allowed`."""
    if not isinstance(value, str) or value not in allowed:
        _refuse(param, f"must be one of {', '.join(sorted(allowed))}")


def _string_or_null(value: Json, param: str) -> None:
    if value is not None and not isinstance(value, str):
        _refuse(param, "must be a string or null")


def data_url(value: Json, param: str, *, remote_ok: bool) -> None:
    """An image URL: inline base64 of a priced type, or with `remote_ok` an http(s) URL."""
    # Remote media would make the provider fetch a client-chosen URL (SSRF). Inline media must be
    # an image even with `remote_ok`: only images are priced (M-14), video or PDF bills far more.
    if remote_ok and isinstance(value, str) and is_remote(value):
        return
    if inline_image(value) is None:
        _refuse(param, IMAGE_URL_RULE)


def image_url(value: Json, param: str, *, remote_ok: bool) -> None:
    """A chat image part's `image_url`: the URL as a string, or an object holding it."""
    if isinstance(value, str):
        return data_url(value, param, remote_ok=remote_ok)
    image = _obj(value, param)
    _only(image, {"url", "detail", "format"}, param)
    data_url(image.get("url"), f"{param}.url", remote_ok=remote_ok)
    if "detail" in image:
        one_of(image["detail"], DETAIL, f"{param}.detail")
    if "format" in image:  # a MIME type the hold prices as one image (M-14)
        one_of(image["format"], IMAGE_MIME_TYPES, f"{param}.format")
    return None


def _thinking_blocks(value: Json, param: str) -> None:
    if not isinstance(value, list):
        _refuse(param, "must be a list")
    for j, raw in enumerate(value):
        block, where = _obj(raw, f"{param}[{j}]"), f"{param}[{j}]"
        kind = block.get("type")
        if not isinstance(kind, str) or kind not in _BLOCK_KEYS:
            _refuse(f"{where}.type", "must be thinking or redacted_thinking")
        _only(block, _BLOCK_KEYS[kind], where)
        for key in sorted(_BLOCK_KEYS[kind] - {"type"}):
            if not isinstance(block.get(key), str):
                _refuse(f"{where}.{key}", "must be a string")


def assistant_fields(msg: Mapping[str, Json], param: str) -> None:
    """LiteLLM's fields on an assistant message (the caller admits them on no other role)."""
    if "reasoning_content" in msg:
        _string_or_null(msg["reasoning_content"], f"{param}.reasoning_content")
    if "thinking_blocks" in msg:
        _thinking_blocks(msg["thinking_blocks"], f"{param}.thinking_blocks")
    if "provider_specific_fields" not in msg:
        return
    where = f"{param}.provider_specific_fields"
    # Server tool calls, search results, compaction and container state are refused here: each is
    # a hosted feature the provider bills apart, or content the hold has no rule for.
    for key, value in _obj(msg["provider_specific_fields"], where).items():
        if key == "citations":
            if value is not None:
                _refuse(f"{where}.citations", "must be null")
        elif key == "thinking_blocks":
            _thinking_blocks(value, f"{where}.{key}")
        elif key in _NULLABLE_STRINGS:
            _string_or_null(value, f"{where}.{key}")
        else:
            _refuse(f"{where}.{key}", "is not supported")


def tool_call_fields(call: Mapping[str, Json], param: str) -> None:
    """A tool call's `provider_specific_fields`: Gemini 3's thought signature and nothing else."""
    if "provider_specific_fields" not in call:
        return
    where = f"{param}.provider_specific_fields"
    fields = _obj(call["provider_specific_fields"], where)
    _only(fields, {"thought_signature"}, where)
    if not isinstance(fields.get("thought_signature"), str):
        _refuse(f"{where}.thought_signature", "must be a string")


def chat_params(body: Mapping[str, Json]) -> None:
    """The small top-level chat fields: `top_k`, the two identifiers, and the effort fields."""
    top_k = body.get("top_k")
    if "top_k" in body and (isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1):
        _refuse("top_k", "must be a positive integer")
    for name in ("prompt_cache_key", "safety_identifier"):
        value = body.get(name)
        if name in body and (not isinstance(value, str) or not 0 < len(value) <= MAX_ID_CHARS):
            _refuse(name, f"must be a string of 1 to {MAX_ID_CHARS} characters")
    if "reasoning_effort" in body:
        one_of(body["reasoning_effort"], REASONING_EFFORTS, "reasoning_effort")
    if "output_config" in body:
        config = _obj(body["output_config"], "output_config")
        _only(config, {"effort"}, "output_config")
        one_of(config.get("effort"), REASONING_EFFORTS, "output_config.effort")


def cache_control_path(body: Mapping[str, Json], ttl: str | None = None) -> str | None:
    """The first place a checked chat body marks for caching, else None (ADR-0061); with `ttl`,
    the first mark that asks for that lifetime."""

    def wanted(holder: Json) -> bool:
        if not isinstance(holder, Mapping) or "cache_control" not in holder:
            return False
        mark = holder["cache_control"]
        return ttl is None or (isinstance(mark, Mapping) and mark.get("ttl") == ttl)

    messages = body.get("messages")
    for i, msg in enumerate(messages if isinstance(messages, list) else []):
        if wanted(msg):
            return f"messages[{i}].cache_control"
        content = msg.get("content") if isinstance(msg, Mapping) else None
        for j, part in enumerate(content if isinstance(content, list) else []):
            if wanted(part):
                return f"messages[{i}].content[{j}].cache_control"
    tools = body.get("tools")
    for i, tool in enumerate(tools if isinstance(tools, list) else []):
        if wanted(tool):
            return f"tools[{i}].cache_control"
    return None
