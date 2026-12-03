"""M-42, M-43: each adapter's body, counted: images, tools, calls, limits and the bytes sent.

`test_sent_within_hold.py` generates; these pin one line of the money path each, so that dropping
it fails a test named for what it protects.
"""

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given
from hypothesis import settings as hypothesis_settings

from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.estimate import estimate
from spendgate.core.heuristic import heuristic_tokens
from spendgate.core.sent import Sent, count_sent
from spendgate.core.text_count import Counter, Text
from spendgate.pipeline import intake, steps
from spendgate.pipeline.model import ENDPOINTS
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import CleanRequest
from tests.integration.harness import async_test, open_stack
from tests.integration.sent_rig import (
    CHAT,
    DATA_URL,
    EMBEDDINGS,
    MESSAGES_PATH,
    PIXELS,
    RESPONSES,
    SPEECH,
    TRANSCRIPTIONS,
    Rig,
    accepted,
    chat,
    tool_loop,
)
from tests.integration.test_sent_within_hold import CHAT_MODELS, _chat_body
from tests.unit.audio_builders import wav

type Doc = dict[str, object]
TEXT = {"type": "text", "text": "look"}
IMAGE = {"type": "image_url", "image_url": {"url": DATA_URL}}


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    with pytest.MonkeyPatch.context() as patch:
        yield Rig(tmp_path, patch)


def _prepared(rig: Rig, path: str, body: Mapping[str, object]) -> steps.Prepared:
    result = rig.prepare(path, json.dumps(body).encode(), "application/json")
    assert isinstance(result, steps.Prepared), result
    return result


# --- images ---


def _chat_images(model: str, n: int, pixels: str = PIXELS) -> Doc:
    part = {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{pixels}"}}
    return chat(model, {"role": "user", "content": [TEXT, *[part] * n]})


def _responses_images(model: str, n: int, pixels: str = PIXELS) -> Doc:
    part = {"type": "input_image", "image_url": f"data:image/png;base64,{pixels}"}
    content: list[object] = [{"type": "input_text", "text": "look"}, *[part] * n]
    item = {"role": "user", "content": content}
    return {"model": model, "max_output_tokens": 16, "input": [item]}


def _messages_images(model: str, n: int, pixels: str = PIXELS) -> Doc:
    source = {"type": "base64", "media_type": "image/png", "data": pixels}
    return chat(
        model, {"role": "user", "content": [TEXT, *[{"type": "image", "source": source}] * n]}
    )


IMAGE_ROUTES: list[tuple[str, str, Callable[..., Doc]]] = [
    *((m, CHAT, _chat_images) for m in CHAT_MODELS),
    ("openai", RESPONSES, _responses_images),
    ("azure", RESPONSES, _responses_images),
    ("anthropic", MESSAGES_PATH, _messages_images),
]


@pytest.mark.parametrize(("model", "path", "build"), IMAGE_ROUTES)
def test_t_mon_12_m42_each_image_is_held_at_the_image_price_on_every_adapter(
    rig: Rig, model: str, path: str, build: Callable[..., Doc]
) -> None:
    none, one, two = (accepted(rig.weigh(path, build(model, n))) for n in (0, 1, 2))
    per_image = two.estimate.input_tokens - one.estimate.input_tokens
    entry = _prepared(rig, path, build(model, 1)).pricing.entry
    assert entry.limits is not None
    ceiling = entry.limits.max_image_tokens or 61_000
    assert ceiling <= per_image <= ceiling + 100  # the part's few keys
    assert one.estimate.input_tokens - none.estimate.input_tokens >= ceiling
    assert two.estimate.input_tokens_bound >= 2 * ceiling


@pytest.mark.parametrize(("model", "path", "build"), IMAGE_ROUTES)
def test_m42_pixels_are_not_counted_as_text_whatever_their_size(
    rig: Rig, model: str, path: str, build: Callable[..., Doc]
) -> None:
    """Dropped, `image_bytes` would put the pixels into the bound (and take the long tier)."""
    small = accepted(rig.weigh(path, build(model, 1)))
    large = accepted(rig.weigh(path, build(model, 1, "QUJD" * 50_000)))
    assert large.estimate == small.estimate


@pytest.mark.parametrize(("model", "path", "build"), IMAGE_ROUTES)
def test_m42_an_image_takes_only_its_own_bytes_out_of_the_bound(
    rig: Rig, model: str, path: str, build: Callable[..., Doc]
) -> None:
    """The sent bytes set the bound here (the text is all escapes); one image's payload leaves."""
    quotes = '"' * 30_000
    doc = json.loads(json.dumps(build(model, 1)).replace('"look"', json.dumps(quotes)))
    w = accepted(rig.weigh(path, doc))
    prepared = _prepared(rig, path, doc)
    per_image = w.estimate.input_tokens_bound - (len(prepared.request.wire) - len(PIXELS))
    entry = prepared.pricing.entry
    assert entry.limits is not None
    ceiling = entry.limits.max_image_tokens or 61_000
    # An OpenAI data URL leaves with its prefix: 22 bytes of it are not pixels.
    assert ceiling - 22 <= per_image <= ceiling


# --- tools, output formats, calls ---

HOSTILE = ["\n", "\t", '"', "\x01", '\t"a": "b",\n', "é", "\x7f", "\\"]


def _where(place: str, text: str, model: str) -> Doc:
    fn: Doc = {"name": "f", "description": "d", "parameters": {"type": "object"}}
    if place == "description":
        fn["description"] = text
    if place == "schema":
        fn["parameters"] = {"type": "object", "title": text}
    if place in ("description", "schema"):
        return chat(model, tools=[{"type": "function", "function": fn}])
    if place == "format":
        schema = {"type": "object", "title": text}
        fmt = {"type": "json_schema", "json_schema": {"name": "s", "schema": schema}}
        return chat(model, response_format=fmt)
    args, result = ("{}", text) if place == "result" else (json.dumps({"a": text}), "ok")
    return chat(model, *tool_loop(args, [result]))


@pytest.mark.parametrize("unit", HOSTILE)
@pytest.mark.parametrize("place", ["description", "schema", "format", "arguments", "result"])
@pytest.mark.parametrize("model", CHAT_MODELS)
def test_t_mon_12_m42_escapes_in_every_place_are_held_as_the_json_that_is_sent(
    rig: Rig, model: str, place: str, unit: str
) -> None:
    w = accepted(rig.weigh(CHAT, _where(place, unit * 4000, model)))
    assert w.sent_tokens() <= w.estimate.input_tokens
    assert w.sent_text_bytes() <= w.estimate.input_tokens_bound + len('"model":"m",')


def _json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


class _Seen(Text):
    """A `Text` that also remembers what was added to it."""

    def __init__(self, counter: Counter) -> None:
        super().__init__(counter)
        self.values: list[object] = []
        self.keys: list[str] = []

    def add(self, text: str) -> None:
        self.keys.append(text)
        super().add(text)

    def add_json(self, value: object, max_depth: int = 100) -> None:
        self.values.append(value)
        super().add_json(value, max_depth)


@pytest.mark.parametrize("model", ["google", "bedrock"])
def test_m42_what_a_provider_may_render_as_json_is_counted_whole(
    rig: Rig, model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fmt = {"type": "json_schema", "json_schema": {"name": "s", "schema": {"a": [1]}}}
    tools = [{"type": "function", "function": {"name": "f", "parameters": {"b": [2]}}}]
    choice = {"type": "function", "function": {"name": "f"}}
    body = chat(model, *tool_loop('{"x":[1.5]}', ['{"y":[2.5]}']), tools=tools)
    prepared = _prepared(rig, CHAT, body | {"tool_choice": choice, "response_format": fmt})
    sent = prepared.provider.render(prepared.request)
    doc = json.loads(sent.wire)
    monkeypatch.setattr("spendgate.core.sent.Text", _Seen)
    found: Any = count_sent(sent, Counter())
    if model == "google":
        config = doc["generationConfig"]
        structured = [doc["tools"], doc["toolConfig"], config["responseJsonSchema"]]
        names = ["responseJsonSchema", "toolConfig", "tools"]
        contents = doc["contents"]
        plain = [p[k] for c in contents for p in c["parts"] for k in p if k.startswith("function")]
        assert len(plain) == 2
    else:
        structured, names = [doc["toolConfig"], doc["outputConfig"]], ["outputConfig", "toolConfig"]
        plain = [b["toolUse"] for m in doc["messages"] for b in m["content"] if "toolUse" in b]
        assert len(plain) == 1
    assert sorted(map(_json, found.structured.values)) == sorted(map(_json, structured))
    assert sorted(map(_json, found.plain.values)) == sorted(map(_json, plain))
    assert sorted(found.structured.keys) == names
    wide = sum(len(json.dumps(v, indent=2)) for v in structured)
    assert found.structured.bound == wide + sum(map(len, names))


@pytest.mark.parametrize("model", ["google", "bedrock"])
@pytest.mark.parametrize("place", ["tools", "format"])
def test_m42_the_bound_covers_the_widest_rendering_of_the_sent_tools_and_schema(
    rig: Rig, model: str, place: str
) -> None:
    """Indented and ASCII-escaped, at the depth the values are sent at."""
    schema: object = [0, "é"] * 400
    for _ in range(80):
        schema = [schema]
    doc = {"type": "object", "é": schema}
    tools = [{"type": "function", "function": {"name": "f", "parameters": doc}}]
    fmt = {"type": "json_schema", "json_schema": {"name": "s", "schema": doc}}
    extra = {"tools": tools} if place == "tools" else {"response_format": fmt}
    w = accepted(rig.weigh(CHAT, chat(model) | extra))
    sent = json.loads(w.sent)
    widest = sent.get("toolConfig", sent.get("tools", doc))
    assert w.estimate.input_tokens_bound >= len(json.dumps(widest, indent=2))


# --- never below what 0.6.0 held ---


@hypothesis_settings(
    max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(body=_chat_body())
@pytest.mark.parametrize("model", CHAT_MODELS)
def test_m42_a_hold_is_never_below_the_count_of_what_the_client_wrote(
    rig: Rig, model: str, body: str
) -> None:
    """The walk of the client's body is 0.6.0's count; the sent body may only add to it."""
    result = rig.weigh_raw(CHAT, f'{{"model":"{model}",{body}'.encode())
    if isinstance(result, Refusal):
        return

    def client_only(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        kwargs.pop("render")()  # the pipeline keeps what it rendered; here it is not counted
        return estimate(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("spendgate.pipeline.steps.estimate", client_only)
        client = accepted(rig.weigh_raw(CHAT, f'{{"model":"{model}",{body}'.encode()))
    assert result.estimate.input_tokens >= client.estimate.input_tokens
    assert result.estimate.input_tokens_bound >= client.estimate.input_tokens_bound


def test_m42_text_an_adapter_adds_to_a_body_in_the_clients_shape_is_held(rig: Rig) -> None:
    """A faulty OpenAI adapter that doubles the messages: the estimate counts them twice."""

    class Doubles(OpenAIProvider):
        def render(self, req: CleanRequest) -> Sent:
            sent = super().render(req)
            messages = sent.body["messages"]
            assert isinstance(messages, list)
            return Sent({**sent.body, "messages": messages * 2}, lambda: sent.wire)

    body = chat("openai", {"role": "user", "content": "word " * 2000})
    once = accepted(rig.weigh(CHAT, body)).estimate.input_tokens
    rig.providers["openai"] = Doubles()
    assert accepted(rig.weigh(CHAT, body)).estimate.input_tokens >= 2 * once


STREAMED = {True: (54, 58), False: (55, 59)}


@pytest.mark.parametrize("usage", [True, False])
@pytest.mark.parametrize("model", CHAT_MODELS)
def test_m42_a_streamed_hold_is_never_below_0_6_0s(rig: Rig, model: str, usage: bool) -> None:
    """0.6.0 counted the client's `stream_options`. Recorded by running this body there."""
    body = chat(model) | {"stream": True, "stream_options": {"include_usage": usage}}
    w = accepted(rig.weigh(CHAT, body))
    tokens, bound = STREAMED[usage]
    assert w.estimate.input_tokens >= tokens and w.estimate.input_tokens_bound >= bound


def test_m42_a_streamed_call_holds_no_more_than_the_same_call_unstreamed(rig: Rig) -> None:
    """The forced `stream_options` is ours, not input."""
    for model in ("openai", "azure"):
        plain, streamed = (
            accepted(rig.weigh(CHAT, chat(model) | {"stream": s})) for s in (False, True)
        )
        assert b"include_usage" in streamed.sent
        assert streamed.estimate.input_tokens == plain.estimate.input_tokens


# --- the bytes that were measured are the bytes sent ---

_IN = "word " * 10
_CHAT: Doc = {"max_tokens": 16, "messages": [{"role": "user", "content": _IN}]}
_INPUT: Doc = {"max_output_tokens": 16, "input": _IN}
JSON_CALLS: list[tuple[str, str, Doc]] = [
    *((m, CHAT, _CHAT) for m in CHAT_MODELS),
    ("anthropic", MESSAGES_PATH, _CHAT),
    ("openai", RESPONSES, _INPUT),
    ("azure", RESPONSES, _INPUT),
    ("embed", EMBEDDINGS, {"input": _IN}),
    ("tts", SPEECH, {"input": _IN, "voice": "alloy"}),
    ("eleven", SPEECH, {"input": _IN, "voice": "a" * 20}),
]


@pytest.mark.parametrize(("model", "path", "body"), JSON_CALLS)
def test_m42_translate_sends_the_rendered_bytes_and_adds_only_the_model(
    rig: Rig, model: str, path: str, body: Doc
) -> None:
    prepared = _prepared(rig, path, {"model": model, **body})
    rendered = prepared.provider.render(prepared.request).wire
    assert prepared.request.wire == rendered  # carried by the pipeline
    marked = replace(prepared, request=replace(prepared.request, wire=b'{"marker":1}'))
    sent = json.loads(rig.translate(marked).body)
    assert sent.pop("model", sent.pop("model_id", "m")) == "m"
    assert sent == {"marker": 1}  # nothing rendered again


def test_m42_the_cap_before_the_send_is_the_rendered_bytes_the_files_and_8_kib(rig: Rig) -> None:
    prepared = _prepared(rig, CHAT, chat("openai"))
    request = replace(prepared.request, wire=b"x" * 100, files={"file": b"y" * 1000})
    assert request.max_sent_bytes == 100 + 1000 + 8192


@async_test
async def test_m42_a_body_larger_than_the_slack_is_sent_on_every_chat_adapter(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path) as s:
        for model in ("alpha", "gemini", "bedrock-haiku"):
            r = await s.chat(model, messages=[{"role": "user", "content": "word " * 4000}])
            assert r.status_code == 200, r.text


def test_m43_the_clients_bytes_are_what_growth_is_measured_against() -> None:
    raw = b'{"model":"m"}   '
    inbound = intake.parse_body(ENDPOINTS[CHAT], {"content-type": "application/json"}, raw)
    assert not isinstance(inbound, Refusal) and inbound.size == len(raw)
    head = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n\r\n'
    form = head + wav(1.0) + b"\r\n--b--\r\n"
    media = {"content-type": "multipart/form-data; boundary=b"}
    upload = intake.parse_body(ENDPOINTS[TRANSCRIPTIONS], media, form)
    assert not isinstance(upload, Refusal) and upload.size == len(form)


# --- field limits ---


def _refused(result: object, param: str) -> None:
    assert isinstance(result, Refusal), result
    assert (result.code, result.param) == (ErrorCode.INVALID_REQUEST, param)


@pytest.mark.parametrize(
    ("extra", "param"),
    [
        ({"temperature": "0.5"}, "temperature"), ({"temperature": True}, "temperature"),
        ({"top_p": [1]}, "top_p"), ({"stop": {"a": 1}}, "stop"), ({"stop": ["a", 1]}, "stop"),
        ({"tools": [{"type": "function", "function": {"name": "f", "description": {"x": 1}}}]},
         "tools[0].function.description"),
    ],
)  # fmt: skip
def test_m43_gemini_fields_have_their_documented_type(rig: Rig, extra: Doc, param: str) -> None:
    _refused(rig.weigh(CHAT, chat("google") | extra), param)


@pytest.mark.parametrize("number", ["NaN", "Infinity", "1e999"])
def test_m43_tool_arguments_gemini_cannot_be_sent_name_the_call(rig: Rig, number: str) -> None:
    body = chat("google", *tool_loop(f'{{"a":{number}}}', ["ok"]))
    _refused(rig.weigh(CHAT, body), "messages[1].tool_calls[0]")


@pytest.mark.parametrize(
    ("model", "good", "bad"), [("google", "n" * 128, "n" * 129), ("bedrock", "n" * 64, "n" * 65)]
)
def test_m43_tool_choice_names_have_the_limit_of_tool_names(
    rig: Rig, model: str, good: str, bad: str
) -> None:
    for name, ok in ((good, True), (bad, False)):
        tools = [{"type": "function", "function": {"name": "f"}}]
        choice = {"type": "function", "function": {"name": name}}
        result = rig.weigh(CHAT, chat(model, tools=tools, tool_choice=choice))
        if ok:
            accepted(result)
        else:
            _refused(result, "tool_choice.function.name")


@pytest.mark.parametrize("bad", ["i" * 65, "a b", "é", "", None, 7])
def test_m43_bedrock_call_ids_have_the_documented_form_on_calls_and_results(
    rig: Rig, bad: object
) -> None:
    good = "a.B:c_d-1".ljust(64, "x")
    for call_id, result_id, param in (
        (good, good, None),
        (bad, good, "messages[1].tool_calls[0].id"),
        (good, bad, "messages[2].tool_call_id"),
    ):
        user, call, result = tool_loop("{}", ["ok"])
        assert isinstance(call, dict) and isinstance(result, dict)
        calls = [{**call["tool_calls"][0], "id": call_id}]
        messages = (user, call | {"tool_calls": calls}, result | {"tool_call_id": result_id})
        body = chat("bedrock", *messages)
        if param is None:
            accepted(rig.weigh(CHAT, body))
        else:
            _refused(rig.weigh(CHAT, body), param)


@pytest.mark.parametrize("model", ["google", "bedrock"])
def test_m43_converted_tool_arguments_are_at_most_100_levels_deep(rig: Rig, model: str) -> None:
    """Checked where they are parsed, so the adapter's wrapping neither adds nor takes levels."""
    for lists, ok in ((99, True), (100, False), (107, False), (5000, False)):
        args = '{"a":' + "[" * lists + "]" * lists + "}"
        result = rig.weigh(CHAT, chat(model, *tool_loop(args, ["ok"])))
        if ok:
            accepted(result)
        else:
            assert isinstance(result, Refusal) and result.code is ErrorCode.INVALID_REQUEST
            assert result.param is not None and "tool_calls[0]" in result.param


_HI: Doc = {"role": "user", "content": "x"}


def _tool_with(model: str, value: object) -> tuple[str, Doc]:
    fn: Doc = {"name": "f", "parameters": {"a": value}}
    if model == "anthropic":
        tool: Doc = {"name": "f", "input_schema": {"a": value}}
        return MESSAGES_PATH, chat(model, _HI, tools=[tool])
    if model.startswith("responses "):
        body = {"model": model.partition(" ")[2], "max_output_tokens": 16, "input": "x"}
        return RESPONSES, body | {"tools": [{"type": "function", **fn}]}
    return CHAT, chat(model, _HI, tools=[{"type": "function", "function": fn}])


def _format_with(model: str, value: object) -> tuple[str, Doc]:
    schema = {"name": "s", "schema": {"a": value}}
    return CHAT, chat(model, response_format={"type": "json_schema", "json_schema": schema})


def _input_with(model: str, value: object) -> tuple[str, Doc]:
    use: Doc = {"type": "tool_use", "id": "t", "name": "f", "input": {"a": value}}
    return MESSAGES_PATH, chat(model, {"role": "user", "content": [use]})


DEPTHS: list[tuple[str, Callable[[str, object], tuple[str, Doc]], int]] = [
    *((m, _tool_with, 96) for m in CHAT_MODELS),
    *((m, _tool_with, 97) for m in ("anthropic", "responses openai", "responses azure")),
    *((m, _format_with, 97) for m in CHAT_MODELS),
    ("anthropic", _input_with, 99),
]


@pytest.mark.parametrize("leaf", ["empty", "scalar"])
@pytest.mark.parametrize(("model", "build", "limit"), DEPTHS)
def test_m43_the_depth_limits_are_the_documented_ones(
    rig: Rig, model: str, build: Callable[[str, object], tuple[str, Doc]], limit: int, leaf: str
) -> None:
    for levels, ok in ((limit, True), (limit + 1, False)):
        value: object = [] if leaf == "empty" else [1]
        for _ in range(levels - 1):
            value = [value]
        result = rig.weigh(*build(model, value))
        if ok:
            accepted(result)
        else:
            assert isinstance(result, Refusal) and result.code is ErrorCode.INVALID_REQUEST


# --- a Gemini tool result that cannot be written again is text ---


@pytest.mark.parametrize(
    "text",
    [
        '{"t":' + "[" * 100 + "]" * 100 + "}", '{"t":' + "[" * 101 + "]" * 101 + "}",
        '{"t":' + "[" * 5000 + "]" * 5000 + "}", '{"a":NaN}', '{"a":-Infinity}', '{"a":1e999}',
        "[1]", "{}", "{", "plain",
    ],
)  # fmt: skip
def test_m43_a_tool_result_that_cannot_be_written_again_is_sent_as_the_text_it_is(
    rig: Rig, text: str
) -> None:
    """It stays in the history: refused, every later turn of the conversation would be refused."""
    w = accepted(rig.weigh(CHAT, chat("google", *tool_loop("{}", [text]))))
    part = json.loads(w.sent)["contents"][-1]["parts"][0]["functionResponse"]
    assert part["response"] == {"result": text}
    assert heuristic_tokens(_json(part)) * 1.25 <= w.estimate.input_tokens


@pytest.mark.parametrize("text", ['{"t":"\\ud83d\\ude00"}', '{"t":' + "[" * 99 + "]" * 99 + "}"])
def test_m43_a_tool_result_that_can_be_written_again_is_sent_as_json(rig: Rig, text: str) -> None:
    w = accepted(rig.weigh(CHAT, chat("google", *tool_loop("{}", [text]))))
    part = json.loads(w.sent)["contents"][-1]["parts"][0]["functionResponse"]
    assert part["response"] == json.loads(text)
