"""What the Anthropic adapter accepts: the `/v1/messages` and count_tokens allowlists, the version
and the betas (protocol.md 2.7). Pure checks, split from `anthropic` to keep each module small.

Every check raises `Untranslatable` naming the field; a field nobody listed is refused (fail
closed). What changes the bill in a way the catalog cannot price is refused by name, so the client
learns why (ADR-0062).
"""

from collections.abc import Mapping
from dataclasses import dataclass

from spendgate.core.media import IMAGE_MIME_TYPES, is_base64
from spendgate.providers.cache_control import check_cache_control
from spendgate.providers.port import Json, Untranslatable

PATH = "/v1/messages"
COUNT_PATH = "/v1/messages/count_tokens"  # free at Anthropic: never held or charged (M-53)
VERSION_HEADER = "anthropic-version"
BETA_HEADER = "anthropic-beta"
# Checked 2026-11-17: platform.claude.com/docs/en/api/versioning lists 2026-10-21 as the latest.
CURRENT_VERSION = "2026-10-21"
# From this version on Anthropic answers 400 to temperature, top_p and top_k on every model.
SAMPLING_REMOVED_IN = "2026-10-21"

_COUNT_TOP = frozenset(
    {
        "model",
        "messages",
        "system",
        "tools",
        "tool_choice",
        "thinking",
        "output_config",
        "context_management",
    }
)
_TOP = _COUNT_TOP | frozenset(
    {"max_tokens", "stop_sequences", "stream", "metadata", "temperature", "top_p", "top_k"}
)
_SAMPLING = ("temperature", "top_p", "top_k")
# Options that change what Anthropic bills (or run tools it bills) and that the catalog does not
# price: refused by name so the client learns why, not just "unknown field".
_PRICED_OPTIONS: Mapping[str, str] = {
    "inference_geo": "US-only inference is billed at 1.1x and the catalog has no such price",
    "speed": "fast mode is billed at premium rates and the catalog has no such price",
    "service_tier": "service tiers are not supported",
    "container": "code execution containers are billed separately and not supported",
    "mcp_servers": "MCP connectors are not supported",
    "cache_control": "top-level automatic caching is not supported; set cache_control on blocks",
    # The claude CLI's auto permission mode (observed 2026-12-11, CLI 2.1.341): an Anthropic-side
    # safety classifier whose billing Anthropic does not document (ADR-0062).
    "safeguards": "Anthropic-side safety classifiers may be billed apart from the call, which "
    "spendgate cannot price",
}
_BLOCK_KEYS: Mapping[str, frozenset[str]] = {
    "text": frozenset({"type", "text", "cache_control", "citations"}),
    "image": frozenset({"type", "source", "cache_control"}),
    "tool_use": frozenset({"type", "id", "name", "input", "cache_control"}),
    "tool_result": frozenset({"type", "tool_use_id", "content", "is_error", "cache_control"}),
    "thinking": frozenset({"type", "thinking", "signature"}),
    "redacted_thinking": frozenset({"type", "data"}),
}
# Block types a client may send that change the bill in a way the hold cannot bound.
_UNPRICED_BLOCKS: Mapping[str, str] = {
    "document": "documents (PDF) are billed per page as text and images, which the hold cannot "
    "bound; send the text instead",
    "server_tool_use": "server tools are billed per use and not supported",
    "web_search_tool_result": "server tools are billed per use and not supported",
    "web_fetch_tool_result": "server tools are billed per use and not supported",
    "container_upload": "code execution containers are billed separately and not supported",
}
_TOOL_KEYS = frozenset(
    {
        "type",
        "name",
        "description",
        "input_schema",
        "cache_control",
        "strict",
        # Price-neutral: how the input streams, whether the definition is loaded at all, and
        # examples that are part of the prompt (held as the bytes they are).
        "eager_input_streaming",
        "defer_loading",
        "input_examples",
    }
)
_SMALL: Mapping[str, frozenset[str]] = {
    "thinking": frozenset({"type", "budget_tokens", "display"}),
    "tool_choice": frozenset({"type", "name", "disable_parallel_tool_use"}),
    "output_config": frozenset({"effort", "format"}),
}
_EFFORT = frozenset({"effort"})
_MAX_USER_ID = 1024
# Context editing that only removes input (ADR-0062, M-53): each type with its fields.
_EDITS: Mapping[str, frozenset[str]] = {
    "clear_tool_uses_20250919": frozenset(
        {"type", "trigger", "keep", "clear_at_least", "exclude_tools", "clear_tool_inputs"}
    ),
    "clear_thinking_20251015": frozenset({"type", "keep"}),
}
_COMPACTION = (
    "server-side compaction runs extra model calls, billed in usage.iterations, which spendgate "
    "cannot price"
)


@dataclass(frozen=True, slots=True)
class AnthropicConfig:
    """`anthropic.*` config: the only versions and betas a client may send."""

    # Older SDKs send 2023-06-01; a version changes no price, so refusing it only adds friction.
    allowed_versions: tuple[str, ...] = ("2023-06-01", CURRENT_VERSION)
    allowed_betas: frozenset[str] = frozenset()
    default_version: str = CURRENT_VERSION  # used when the client sends none

    def __post_init__(self) -> None:
        if self.default_version not in self.allowed_versions:
            raise ValueError("anthropic.default_version must be in allowed_versions")


def _obj(value: Json, path: str) -> Mapping[str, Json]:
    if not isinstance(value, Mapping):
        raise Untranslatable(f"{path} must be an object", path)
    return value


def _only(obj: Mapping[str, Json], allowed: frozenset[str], path: str) -> None:
    for key in obj:
        if key not in allowed:
            name = f"{path}.{key}" if path else key
            raise Untranslatable(f"{name} is not supported", name)


def _list(value: Json, path: str) -> list[Json]:
    if not isinstance(value, list) or not value:
        raise Untranslatable(f"{path} must be a non-empty list", path)
    return value


def _number(value: Json, path: str, *, integer: bool = False) -> None:
    ok = isinstance(value, int) if integer else isinstance(value, int | float)
    if isinstance(value, bool) or not ok:
        raise Untranslatable(f"{path} must be a number", path)


def _image(block: Mapping[str, Json], path: str) -> None:
    """Only base64 images: url and file sources would make Anthropic fetch from the network."""
    source = _obj(block.get("source"), f"{path}.source")
    _only(source, frozenset({"type", "media_type", "data"}), f"{path}.source")
    if source.get("type") != "base64":
        raise Untranslatable("only base64 image sources are supported", f"{path}.source.type")
    media = source.get("media_type")  # only images are priced (M-14); fail closed on others
    if not isinstance(media, str) or media not in IMAGE_MIME_TYPES:
        where = f"{path}.source.media_type"
        raise Untranslatable(f"{where} must be image/png, jpeg, webp or gif", where)
    if not is_base64(source.get("data")):  # the same payload rule as the data URLs
        where = f"{path}.source.data"
        raise Untranslatable(f"{where} must be base64 on one line", where)


def _block(value: Json, path: str, *, kinds: frozenset[str]) -> None:
    block = _obj(value, path)
    kind = block.get("type")
    if isinstance(kind, str) and kind in _UNPRICED_BLOCKS:
        raise Untranslatable(f"{path}.type {kind}: {_UNPRICED_BLOCKS[kind]}", f"{path}.type")
    if not isinstance(kind, str) or kind not in kinds:
        raise Untranslatable(f"{path}.type is not supported", f"{path}.type")
    _only(block, _BLOCK_KEYS[kind], path)
    if "cache_control" in block:
        check_cache_control(block["cache_control"], f"{path}.cache_control")
    if kind == "image":
        _image(block, path)
    if kind == "tool_result" and isinstance(block.get("content"), list):
        _blocks(block["content"], f"{path}.content", frozenset({"text", "image"}))


def _blocks(value: Json, path: str, kinds: frozenset[str]) -> None:
    for i, item in enumerate(_list(value, path)):
        _block(item, f"{path}[{i}]", kinds=kinds)


def _system_message(msg: Mapping[str, Json], path: str) -> None:
    """A system message within the conversation: text only, and its own `output_config` (the
    per-turn effort, observed 2026-12-11), effort only. With one its content may be empty."""
    _only(msg, frozenset({"role", "content", "output_config"}), path)
    if "output_config" in msg:
        _only(_obj(msg["output_config"], f"{path}.output_config"), _EFFORT, f"{path}.output_config")
    content = msg.get("content")
    if content == [] and "output_config" in msg:
        return
    if not isinstance(content, str):
        _blocks(content, f"{path}.content", frozenset({"text"}))


def _messages(value: Json) -> None:
    every = frozenset(_BLOCK_KEYS)
    for i, item in enumerate(_list(value, "messages")):
        path = f"messages[{i}]"
        msg = _obj(item, path)
        if msg.get("role") == "system":
            _system_message(msg, path)
            continue
        _only(msg, frozenset({"role", "content"}), path)
        if msg.get("role") not in ("user", "assistant"):
            raise Untranslatable("role must be user, assistant or system", f"{path}.role")
        if not isinstance(msg.get("content"), str):
            _blocks(msg.get("content"), f"{path}.content", every)


def _metadata(value: Json) -> None:
    """`user_id` is any string (the claude CLI sends a JSON document as one), within reason."""
    metadata = _obj(value, "metadata")
    _only(metadata, frozenset({"user_id"}), "metadata")
    user = metadata.get("user_id")
    if "user_id" in metadata and not (isinstance(user, str) and len(user) <= _MAX_USER_ID):
        where = "metadata.user_id"
        raise Untranslatable(
            f"{where} must be a string of at most {_MAX_USER_ID} characters", where
        )


def _tools(value: Json) -> None:
    for i, item in enumerate(_list(value, "tools")):
        path = f"tools[{i}]"
        tool = _obj(item, path)
        kind = tool.get("type", "custom")
        if kind != "custom":  # web search, web fetch, code execution, ... bill per use
            name = kind if isinstance(kind, str) else "this tool"
            raise Untranslatable(
                f"{path}: server tool {name} is billed per use, which spendgate cannot price; "
                "only custom tools are supported",
                f"{path}.type",
            )
        _only(tool, _TOOL_KEYS, path)
        if "cache_control" in tool:
            check_cache_control(tool["cache_control"], f"{path}.cache_control")


def _amount(value: Json, path: str, kinds: frozenset[str]) -> None:
    """A context-editing bound: `{type, value}` with a known type and a count."""
    amount = _obj(value, path)
    _only(amount, frozenset({"type", "value"}), path)
    if amount.get("type") not in kinds:
        raise Untranslatable(f"{path}.type is not supported", f"{path}.type")
    count = amount.get("value")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise Untranslatable(f"{path}.value must be a whole number", f"{path}.value")


def _names(value: Json, path: str) -> None:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise Untranslatable(f"{path} must be a list of tool names", path)


def _edit(value: Json, path: str) -> None:
    edit = _obj(value, path)
    kind = edit.get("type")
    if isinstance(kind, str) and kind.startswith("compact_"):
        raise Untranslatable(f"{path}.type {kind}: {_COMPACTION}", f"{path}.type")
    if not isinstance(kind, str) or kind not in _EDITS:
        raise Untranslatable(f"{path}.type is not supported", f"{path}.type")
    _only(edit, _EDITS[kind], path)
    tokens, uses = frozenset({"input_tokens"}), frozenset({"tool_uses"})
    bounds = {"trigger": tokens | uses, "clear_at_least": tokens, "keep": uses}
    if kind == "clear_thinking_20251015":
        if edit.get("keep", "all") != "all":
            _amount(edit["keep"], f"{path}.keep", frozenset({"thinking_turns"}))
        return
    for key, kinds in bounds.items():
        if key in edit:
            _amount(edit[key], f"{path}.{key}", kinds)
    if "exclude_tools" in edit:
        _names(edit["exclude_tools"], f"{path}.exclude_tools")
    inputs = edit.get("clear_tool_inputs", False)
    if not isinstance(inputs, bool):
        _names(inputs, f"{path}.clear_tool_inputs")


def _context_management(value: Json) -> None:
    """Only edits that clear input: compaction runs billed model calls of its own."""
    managed = _obj(value, "context_management")
    _only(managed, frozenset({"edits"}), "context_management")
    for i, edit in enumerate(_list(managed.get("edits"), "context_management.edits")):
        _edit(edit, f"context_management.edits[{i}]")


def _shared(body: Mapping[str, Json], top: frozenset[str]) -> None:
    """The checks a message and a token count share."""
    for key, why in _PRICED_OPTIONS.items():
        if key in body:
            raise Untranslatable(f"{key}: {why}", key)
    _only(body, top, "")
    if not isinstance(body.get("model"), str) or not body["model"]:
        raise Untranslatable("model is required", "model")
    _messages(body.get("messages"))
    if "system" in body and not isinstance(body["system"], str):
        _blocks(body["system"], "system", frozenset({"text"}))
    if "tools" in body:
        _tools(body["tools"])
    for key, allowed in _SMALL.items():
        if key in body:
            _only(_obj(body[key], key), allowed, key)
    if "context_management" in body:
        _context_management(body["context_management"])
    if "metadata" in body:
        _metadata(body["metadata"])


def check_body(body: Mapping[str, Json], version: str) -> None:
    """A `/v1/messages` body."""
    _shared(body, _TOP)
    _number(body.get("max_tokens"), "max_tokens", integer=True)
    for key in _SAMPLING:
        if key in body:
            if version >= SAMPLING_REMOVED_IN:
                raise Untranslatable(f"{key} is rejected by anthropic-version {version}", key)
            _number(body[key], key)
    if "stream" in body and not isinstance(body["stream"], bool):
        raise Untranslatable("stream must be a boolean", "stream")


def check_count(body: Mapping[str, Json]) -> None:
    """A count_tokens body: what a message holds, without the output and sampling options."""
    _shared(body, _COUNT_TOP)


def forwarded(body: Mapping[str, Json], endpoint: str) -> dict[str, Json]:
    """The allowlisted fields of `body` but the model, which `translate` sets per deployment."""
    top = _COUNT_TOP if endpoint == COUNT_PATH else _TOP
    return {k: v for k, v in body.items() if k in top and k != "model"}


def version_of(headers: Mapping[str, str], config: AnthropicConfig) -> str:
    """The client's version header (any case) when allowed, else the configured default."""
    version = {k.lower(): v for k, v in headers.items()}.get(VERSION_HEADER)
    if version is None:
        return config.default_version
    if version not in config.allowed_versions:
        raise Untranslatable(f"anthropic-version {version!r} is not allowed", VERSION_HEADER)
    return version


def betas_of(headers: Mapping[str, str], config: AnthropicConfig) -> str | None:
    value = {k.lower(): v for k, v in headers.items()}.get(BETA_HEADER, "")
    raw = [b.strip() for b in value.split(",") if b.strip()]
    for beta in raw:
        if beta not in config.allowed_betas:
            raise Untranslatable(
                f"anthropic-beta {beta!r} is not allowed: an operator who knows it changes no "
                "price can list it in anthropic.allowed_betas",
                BETA_HEADER,
            )
    return ",".join(raw) or None
