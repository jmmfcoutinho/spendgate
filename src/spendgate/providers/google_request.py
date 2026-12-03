"""OpenAI chat request -> Gemini request (protocol 2.7: only the fields it lists).

Anything else is refused with `Untranslatable` naming the field; nothing is silently dropped.
Pure functions over parsed JSON.
"""

import re
from collections.abc import Mapping

from spendgate.core.media import IMAGE_MIME_TYPES, inline_image
from spendgate.providers.google_shapes import as_list, as_text, dig, load_sendable
from spendgate.providers.port import Json, Untranslatable

# Gemini's image-understanding page lists png, jpeg, webp, heic and heif, not gif: a type it does
# not document is refused rather than sent (heic and heif are not priceable images here at all).
_GEMINI_IMAGES = IMAGE_MIME_TYPES - {"image/gif"}
_PASSED = frozenset(
    {"model", "messages", "max_tokens", "max_completion_tokens", "temperature", "top_p", "stop"}
    | {"tools", "tool_choice", "response_format", "stream", "user", "store", "stream_options"}
)
# Keys of the Gemini body whose values are free-form JSON, counted as the JSON text it is (M-42).
JSON_FIELDS = frozenset({"functionCall", "functionResponse"})
STRUCTURED = frozenset({"tools", "toolConfig", "responseJsonSchema"})
# "Must be a-z, A-Z, 0-9, or contain underscores, colons, dots, and dashes, with a maximum length of
# 128" (FunctionDeclaration.name, Gemini API reference, read 2026-11-30; Vertex AI says 64 and
# refuses more itself). Enforced here because one name is copied into every result of its call.
_NAME = re.compile(r"[A-Za-z0-9_:.-]{1,128}")


def _part(part: Json, where: str) -> Json:
    kind = dig(part, "type")
    if kind == "text" and isinstance(dig(part, "text"), str):
        return {"text": dig(part, "text")}
    # Gemini would fetch a remote URL itself (SSRF), so only inline data is allowed; and only an
    # image, since Gemini bills inline video, audio or PDF by its length, not as one image (M-14).
    url = dig(part, "image_url", "url") if kind == "image_url" else None
    image = inline_image(url, _GEMINI_IMAGES)
    if image is None:
        raise Untranslatable(
            "Only text and image parts are supported; images must be an inline base64 "
            "data:image/png, jpeg or webp URL for Gemini.",
            where,
        )
    return {"inlineData": {"mimeType": image[0], "data": image[1]}}


def _parts(content: Json, where: str) -> list[Json]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if not isinstance(content, list):
        raise Untranslatable("Message content must be text or a list of parts.", where)
    return [_part(p, f"{where}[{j}]") for j, p in enumerate(content)]


def _name(value: Json, where: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise Untranslatable(
            "A function name must be 1 to 128 letters, digits, '_', ':', '.' or '-'.", where
        )
    return value


def _call_part(call: Json, where: str) -> tuple[str, str, Json]:
    """(call id, function name, Gemini functionCall part) for one OpenAI tool call."""
    name = _name(dig(call, "function", "name"), f"{where}.function.name")
    args = load_sendable(as_text(dig(call, "function", "arguments")) or "{}")
    if args is None:
        raise Untranslatable("A tool call needs JSON-object arguments.", where)
    part: dict[str, Json] = {"functionCall": {"name": name, "args": args}}
    if isinstance(signature := dig(call, "extra_content", "google", "thought_signature"), str):
        # Gemini 3 needs its thought signature echoed back with the function call.
        part["thoughtSignature"] = signature
    return as_text(dig(call, "id")), name, part


def _tool_result(message: Json, names: Mapping[str, str], where: str) -> Json:
    call_id = as_text(dig(message, "tool_call_id"))
    name = names.get(call_id) if call_id else None
    if name is None:
        raise Untranslatable("A tool message must answer an earlier tool call.", where)
    parts = _parts(dig(message, "content"), where)
    text = "".join(as_text(dig(p, "text")) for p in parts)
    response = load_sendable(text) or {"result": text}
    return {"functionResponse": {"name": name, "response": response}}


def _contents(messages: Json) -> tuple[list[Json], list[Json]]:
    """Gemini contents plus system parts; consecutive tool results share one user turn."""
    if not isinstance(messages, list) or not messages:
        raise Untranslatable("messages must be a non-empty list.", "messages")
    contents: list[Json] = []
    system: list[Json] = []
    names: dict[str, str] = {}
    results: list[Json] | None = None  # the open user turn collecting tool results
    for i, message in enumerate(messages):
        where, role = f"messages[{i}]", dig(message, "role")
        if role == "tool":
            if results is None:
                results = []
                contents.append({"role": "user", "parts": results})
            results.append(_tool_result(message, names, where))
            continue
        results = None
        parts = _parts(dig(message, "content"), f"{where}.content")
        if role in ("system", "developer"):
            system += parts
        elif role in ("user", "assistant"):
            for k, call in enumerate(as_list(dig(message, "tool_calls"))):
                call_id, name, part = _call_part(call, f"{where}.tool_calls[{k}]")
                names[call_id] = name
                parts.append(part)
            contents.append({"role": "model" if role == "assistant" else "user", "parts": parts})
        else:
            raise Untranslatable("Unsupported message role.", f"{where}.role")
    return contents, system


def _tools(tools: Json) -> list[Json]:
    declarations: list[Json] = []
    for i, tool in enumerate(as_list(tools)):
        where, fn = f"tools[{i}]", dig(tool, "function")
        if dig(tool, "type") != "function":
            raise Untranslatable("Only function tools are supported.", where)
        if dig(fn, "strict") is True:  # Gemini cannot guarantee strict schemas
            raise Untranslatable(
                "strict function schemas are not supported.", f"{where}.function.strict"
            )
        decl: dict[str, Json] = {"name": _name(dig(fn, "name"), f"{where}.function.name")}
        if (text := dig(fn, "description")) is not None:
            if not isinstance(text, str):
                raise Untranslatable("must be a string.", f"{where}.function.description")
            decl["description"] = text
        if (schema := dig(fn, "parameters")) is not None:
            decl["parametersJsonSchema"] = schema
        declarations.append(decl)
    return [{"functionDeclarations": declarations}]


def _tool_config(choice: Json) -> Json:
    modes = {"auto": "AUTO", "none": "NONE", "required": "ANY"}
    if isinstance(choice, str) and choice in modes:
        return {"functionCallingConfig": {"mode": modes[choice]}}
    if dig(choice, "type") != "function":
        raise Untranslatable("Unsupported tool_choice.", "tool_choice")
    name = _name(dig(choice, "function", "name"), "tool_choice.function.name")
    return {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [name]}}


def _generation_config(body: Mapping[str, Json], ceiling: int) -> dict[str, Json]:
    # The ceiling the hold was sized with; the client's own fields are not read again (M-15).
    config: dict[str, Json] = {"maxOutputTokens": ceiling}
    for source, target in (("temperature", "temperature"), ("top_p", "topP")):
        if (number := body.get(source)) is not None:
            if isinstance(number, bool) or not isinstance(number, int | float):
                raise Untranslatable(f"{source} must be a number.", source)
            config[target] = number
    if (stop := body.get("stop")) is not None:
        stops: Json = [stop] if isinstance(stop, str) else stop
        if not isinstance(stops, list) or not all(isinstance(s, str) for s in stops):
            raise Untranslatable("stop must be a string or a list of strings.", "stop")
        config["stopSequences"] = stops
    if "response_format" in body:
        kind = dig(body["response_format"], "type")
        if kind == "json_schema":
            config["responseMimeType"] = "application/json"
            config["responseJsonSchema"] = dig(body["response_format"], "json_schema", "schema")
        elif kind != "text":
            raise Untranslatable("Only text and json_schema response formats.", "response_format")
    return config


def _check_fields(body: Mapping[str, Json]) -> None:
    for key in body:
        if key not in _PASSED:
            raise Untranslatable(f"{key} is not supported for Gemini models.", key)


def chat_to_gemini(body: Mapping[str, Json], ceiling: int) -> dict[str, Json]:
    """The Gemini request body for an OpenAI chat body; raises `Untranslatable`.

    `ceiling` is the output ceiling the hold was sized with, sent as the only `maxOutputTokens`.
    """
    _check_fields(body)
    contents, system = _contents(body.get("messages"))
    config = _generation_config(body, ceiling)
    out: dict[str, Json] = {"contents": contents, "generationConfig": config}
    if system:
        out["systemInstruction"] = {"parts": system}
    if body.get("tools"):
        out["tools"] = _tools(body["tools"])
    if "tool_choice" in body:
        out["toolConfig"] = _tool_config(body["tool_choice"])
    return out
