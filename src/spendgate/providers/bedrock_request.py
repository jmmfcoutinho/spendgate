"""OpenAI chat request -> Converse request (protocol 2.7: only the fields it lists).

Anything else is refused with `Untranslatable` naming the field; nothing is silently
dropped. Pure functions over parsed JSON; no HTTP, no botocore.
"""

import base64
import binascii
import json
import re
import sys
from collections.abc import Mapping

from spendgate.core.media import IMAGE_URL_RULE, inline_image
from spendgate.core.sent import check_depth
from spendgate.providers.bedrock_stream import as_obj
from spendgate.providers.port import UNREADABLE, Json, Untranslatable, wire_json

# Chat fields the protocol translates, plus fields the gateway itself sets or consumes.
_TRANSLATED = frozenset(
    {"model", "messages", "max_tokens", "max_completion_tokens", "temperature", "top_p", "stop"}
    | {"tools", "tool_choice", "response_format", "stream", "user", "stream_options", "store"}
)
# Keys of the Converse body whose values are free-form JSON, counted as the JSON it is (M-42).
JSON_FIELDS = frozenset({"toolUse"})
STRUCTURED = frozenset({"toolConfig", "outputConfig"})
# One shared object: a copy per tool would multiply the memory of a body of bare tools.
_NO_PARAMETERS: Json = {"type": "object", "properties": {}}
# Converse API reference, read 2026-11-30: ToolSpecification, ToolUseBlock and ToolResultBlock give
# `name` "Maximum length of 64. Pattern: [a-zA-Z0-9_-]+" and `toolUseId` "Maximum length of 64.
# Pattern: [a-zA-Z0-9_.:-]+".
_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_ID = re.compile(r"[a-zA-Z0-9_.:-]{1,64}")


def _refuse(param: str, message: str) -> Untranslatable:
    return Untranslatable(f"{param}: {message}", param)


def _named(value: Json, param: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise _refuse(param, "must be 1 to 64 letters, digits, '_' or '-'")
    return value


def _call_id(value: Json, param: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise _refuse(param, "must be 1 to 64 letters, digits, '_', '.', ':' or '-'")
    return value


def _text_blocks(content: Json, param: str) -> list[Json]:
    if isinstance(content, str):
        return [{"text": content}]
    if not isinstance(content, list):
        raise _refuse(param, "must be a string or a list of text parts")
    blocks: list[Json] = []
    for i, part in enumerate(content):
        obj = as_obj(part)
        if obj.get("type") != "text" or not isinstance(obj.get("text"), str):
            raise _refuse(f"{param}[{i}].type", "only text parts are supported here")
        blocks.append({"text": obj["text"]})
    return blocks


def _image_block(url: Json, param: str) -> Json:
    # The one definition of a priceable image (M-14); Converse names the format without "image/".
    image = inline_image(url)
    if image is None:
        raise _refuse(param, IMAGE_URL_RULE)
    mime, data = image
    try:
        base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise _refuse(param, "invalid base64 image data") from None
    return {"image": {"format": sys.intern(mime.removeprefix("image/")), "source": {"bytes": data}}}


def _user_blocks(content: Json, param: str) -> list[Json]:
    if isinstance(content, str):
        return [{"text": content}]
    if not isinstance(content, list):
        raise _refuse(param, "must be a string or a list of parts")
    blocks: list[Json] = []
    for i, part in enumerate(content):
        obj, where = as_obj(part), f"{param}[{i}]"
        if obj.get("type") == "text" and isinstance(obj.get("text"), str):
            blocks.append({"text": obj["text"]})
        elif obj.get("type") == "image_url":
            blocks.append(
                _image_block(as_obj(obj.get("image_url")).get("url"), f"{where}.image_url")
            )
        else:
            raise _refuse(f"{where}.type", "only text and image_url parts are supported")
    return blocks


def _tool_use(call: Json, param: str) -> Json:
    obj, fn = as_obj(call), as_obj(as_obj(call).get("function"))
    args = fn.get("arguments", "{}")
    if obj.get("type") != "function":
        raise _refuse(param, "must be a function call with id and name")
    call_id = _call_id(obj.get("id"), f"{param}.id")
    name = _named(fn.get("name"), f"{param}.function.name")
    try:
        parsed = json.loads(args) if isinstance(args, str) else None
        check_depth(parsed)
    except UNREADABLE:
        parsed = None
    if not isinstance(parsed, Mapping):
        raise _refuse(f"{param}.function.arguments", "must be a JSON object string")
    return {"toolUse": {"toolUseId": call_id, "name": name, "input": parsed}}


def _message(msg: Json, i: int) -> tuple[str, list[Json]]:
    """One chat message as (Converse role, content blocks)."""
    obj, param = as_obj(msg), f"messages[{i}]"
    role, content = obj.get("role"), obj.get("content")
    if role == "user":
        return "user", _user_blocks(content, f"{param}.content")
    if role == "tool":
        call_id = _call_id(obj.get("tool_call_id"), f"{param}.tool_call_id")
        result: Json = {"toolUseId": call_id, "content": _text_blocks(content, f"{param}.content")}
        return "user", [{"toolResult": result}]
    if role == "assistant":
        blocks: list[Json] = []
        if content not in (None, "", []):
            blocks = _text_blocks(content, f"{param}.content")
        calls = obj.get("tool_calls") or []
        if not isinstance(calls, list):
            raise _refuse(f"{param}.tool_calls", "must be a list")
        blocks += [_tool_use(c, f"{param}.tool_calls[{j}]") for j, c in enumerate(calls)]
        if not blocks:
            raise _refuse(f"{param}.content", "an assistant message needs content or tool calls")
        return "assistant", blocks
    raise _refuse(f"{param}.role", "must be system, developer, user, assistant or tool")


def _conversation(messages: Json) -> tuple[list[Json], list[Json]]:
    """(system blocks, messages), merging same-role neighbours as Converse requires."""
    if not isinstance(messages, list) or not messages:
        raise _refuse("messages", "must be a non-empty list")
    system: list[Json] = []
    turns: list[tuple[str, list[Json]]] = []
    for i, msg in enumerate(messages):
        role = as_obj(msg).get("role")
        if role in ("system", "developer"):
            system += _text_blocks(as_obj(msg).get("content"), f"messages[{i}].content")
            continue
        turn_role, blocks = _message(msg, i)
        if turns and turns[-1][0] == turn_role:
            turns[-1][1].extend(blocks)
        else:
            turns.append((turn_role, blocks))
    return system, [{"role": r, "content": b} for r, b in turns]


def _number(body: Mapping[str, Json], key: str) -> float | int | None:
    value = body.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _refuse(key, "must be a number")
    return value


def _inference_config(body: Mapping[str, Json], ceiling: int) -> dict[str, Json]:
    # The ceiling the hold was sized with; the client's own fields are not read again (M-15).
    cfg: dict[str, Json] = {"maxTokens": ceiling}
    for key, target in (("temperature", "temperature"), ("top_p", "topP")):
        if (value := _number(body, key)) is not None:
            cfg[target] = value
    stop = body.get("stop")
    if isinstance(stop, str):
        cfg["stopSequences"] = [stop]
    elif isinstance(stop, list) and all(isinstance(s, str) for s in stop):
        cfg["stopSequences"] = stop
    elif stop is not None:
        raise _refuse("stop", "must be a string or a list of strings")
    return cfg


def _tool_specs(tools: Json) -> list[Json]:
    if not isinstance(tools, list) or not tools:
        raise _refuse("tools", "must be a non-empty list")
    specs: list[Json] = []
    for i, tool in enumerate(tools):
        fn = as_obj(as_obj(tool).get("function"))
        if as_obj(tool).get("type") != "function":
            raise _refuse(f"tools[{i}]", "only function tools are supported")
        if fn.get("strict"):
            raise _refuse(f"tools[{i}].function.strict", "strict tool schemas are not supported")
        schema = fn.get("parameters") or _NO_PARAMETERS
        name = _named(fn.get("name"), f"tools[{i}].function.name")
        spec: dict[str, Json] = {"name": name, "inputSchema": {"json": schema}}
        if isinstance(fn.get("description"), str):
            spec["description"] = fn["description"]
        specs.append({"toolSpec": spec})
    return specs


def _tool_choice(choice: Json) -> Json:
    if choice is None or choice == "auto":
        return {"auto": {}} if choice else None
    if choice == "required":
        return {"any": {}}
    if as_obj(choice).get("type") != "function":
        raise _refuse("tool_choice", "must be auto, required, none or a function")
    picked = as_obj(as_obj(choice).get("function")).get("name")
    return {"tool": {"name": _named(picked, "tool_choice.function.name")}}


def _tool_config(body: Mapping[str, Json]) -> Json:
    tools, choice = body.get("tools"), body.get("tool_choice")
    if tools is None:
        if choice is not None:
            raise _refuse("tool_choice", "requires tools")
        return None
    if choice == "none":
        return None  # Converse has no "none"; sending no tools is the same thing
    config: dict[str, Json] = {"tools": _tool_specs(tools)}
    if (picked := _tool_choice(choice)) is not None:
        config["toolChoice"] = picked
    return config


def _output_config(fmt: Json) -> Json:
    if fmt is None:
        return None
    obj = as_obj(fmt)
    if obj.get("type") == "text":
        return None
    schema = as_obj(obj.get("json_schema"))
    if obj.get("type") != "json_schema" or not isinstance(schema.get("schema"), Mapping):
        raise _refuse("response_format", "only text and json_schema are supported")
    # A string inside the body, so its own escapes would be billed text: UTF-8 and compact.
    definition: dict[str, Json] = {"schema": wire_json(as_obj(schema["schema"])).decode()}
    for key in ("name", "description"):
        if isinstance(schema.get(key), str):
            definition[key] = schema[key]
    return {"textFormat": {"type": "json_schema", "structure": {"jsonSchema": definition}}}


def converse_body(body: Mapping[str, Json], ceiling: int) -> dict[str, Json]:
    """The Converse request for an allowlisted chat body; refuses everything not translated.

    `ceiling` is the output ceiling the hold was sized with, sent as the only `maxTokens`.
    """
    for key in body:
        if key not in _TRANSLATED:
            raise _refuse(key, "is not supported for Bedrock")
    if body.get("store") not in (None, False):
        raise _refuse("store", "must be false")
    system, messages = _conversation(body.get("messages"))
    out: dict[str, Json] = {"messages": messages}
    if system:
        out["system"] = system
    out["inferenceConfig"] = _inference_config(body, ceiling)
    if (tools := _tool_config(body)) is not None:
        out["toolConfig"] = tools
    if (fmt := _output_config(body.get("response_format"))) is not None:
        out["outputConfig"] = fmt
    # `user`, `stream`, `stream_options` and the client's ceiling fields: consumed by the gateway.
    return out
