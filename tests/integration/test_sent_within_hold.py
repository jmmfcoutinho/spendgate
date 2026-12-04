"""M-42 and M-43: what an adapter sends never outgrows what its hold was sized on, nor the client.

T-MON-12: the hold's estimate and its byte bound cover the body that is sent, for every adapter.
T-DOS-07: a small body cannot become a large one (bytes, memory, counted work) before it is sent.
The numbers (6 times plus 8 KiB, depth 100) are the documented ones. Memory has no documented bound:
a ceiling is asserted on the shapes named here, as they are and with one wide character in them.
"""

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from spendgate.core import heuristic, text_count
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.sent import Sent
from spendgate.pipeline import intake
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import CleanRequest, Deployment, UpstreamRequest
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
    Weighed,
    accepted,
    chat,
    tool_loop,
)
from tests.unit.audio_builders import wav

SLACK = 8 * 1024
CHAT_MODELS = ("openai", "azure", "google", "bedrock")
TEXT_ROUTES = [*((m, CHAT) for m in CHAT_MODELS), ("anthropic", MESSAGES_PATH)]
BAD_NAMES = [
    ("google", "n" * 129), ("google", "é"), ("google", ""), ("bedrock", "n" * 65),
    ("bedrock", "a.b"),
]  # fmt: skip


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    with pytest.MonkeyPatch.context() as patch:
        yield Rig(tmp_path, patch)


def check(w: Weighed) -> None:
    """The three promises about one accepted JSON request."""
    assert len(w.sent) <= 6 * w.raw + SLACK
    assert w.sent_text_bytes() <= w.estimate.input_tokens_bound + len('"model":"m",')
    assert w.sent_tokens() <= w.estimate.input_tokens


# --- generated requests, every text adapter --------------------------------------------------

_CHARS = st.sampled_from(["a", "é", "\x7f", "漢", "😀", '"', "\\", "\n", "\x01", "0", " ", "word "])
_TEXT = st.lists(_CHARS, max_size=40).map("".join)
_NUMBERS = st.sampled_from(
    ["9e15", "1e15", "1E9", "-9e15", "1e-4", "0", "-0.0", "123456789", "1.5"]
)


@st.composite
def _json_source(draw: st.DrawFn) -> str:
    """JSON text of an object as a client may spell it: short literals that parse to long ones."""
    items = draw(st.lists(_NUMBERS | _TEXT.map(json.dumps) | st.just("{}"), max_size=8))
    repeat = draw(st.sampled_from([1, 40]))
    return json.dumps(draw(_TEXT)).join(["{", ":[" + ",".join(items * repeat) + "]}"])


_NAMES = st.sampled_from(["f", "n" * 64, "n" * 128, "n" * 5000, "a.b", "é" * 64])


@st.composite
def _chat_body(draw: st.DrawFn) -> str:
    """The raw JSON of a chat body (raw: `json.dumps` would already spell numbers the long way)."""
    q = json.dumps
    name, text = draw(_NAMES), draw(_TEXT)
    fn = f'{{"name":{q(name)},"arguments":{q(draw(_json_source()))}}}'
    result = q(draw(_TEXT | _json_source()))
    count = draw(st.sampled_from([1, 2, 60]))
    messages = [f'{{"role":"system","content":{q(text)}}}']
    image = [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": DATA_URL}}]
    messages.append(f'{{"role":"user","content":{q(draw(st.sampled_from(["hi", image])))}}}')
    messages.append(
        f'{{"role":"assistant","tool_calls":[{{"id":"c","type":"function","function":{fn}}}]}}'
    )
    messages += [f'{{"role":"tool","tool_call_id":"c","content":{result}}}'] * count
    schema = draw(_json_source())
    tool = f'{{"type":"function","function":{{"name":{q(name)},"parameters":{schema}}}}}'
    bare = f'{{"type":"function","function":{{"name":{q(name)}}}}}'
    tools = ",".join([draw(st.sampled_from([tool, bare]))] * draw(st.sampled_from([1, 20])))
    fmt = f'{{"type":"json_schema","json_schema":{{"name":"s","schema":{draw(_json_source())}}}}}'
    extra = draw(st.sampled_from(["", f',"tools":[{tools}]', f',"response_format":{fmt}']))
    return f'"max_tokens":16,"messages":[{",".join(messages)}]{extra}}}'


@hypothesis_settings(
    max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(model=st.sampled_from(CHAT_MODELS), body=_chat_body())
def test_m42_generated_chat_bodies_are_sent_within_their_hold(
    rig: Rig, model: str, body: str
) -> None:
    result = rig.weigh_raw(CHAT, f'{{"model":"{model}",{body}'.encode())
    if not isinstance(result, Refusal):  # refused before any hold is within it too
        check(result)


@hypothesis_settings(
    max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(text=_TEXT, args=_json_source(), repeat=st.sampled_from([1, 30]))
def test_m42_generated_messages_and_responses_are_sent_within_their_hold(
    rig: Rig, text: str, args: str, repeat: int
) -> None:
    q = json.dumps
    image = q(
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PIXELS}}
    )
    blocks = ",".join(
        [f'{{"type":"text","text":{q(text or "x")}}}', image]
        + [f'{{"type":"tool_use","id":"t","name":"f","input":{args}}}'] * repeat
    )
    tools = f'[{{"name":"f","input_schema":{args}}}]'
    check(accepted(rig.weigh_raw(MESSAGES_PATH, (
        f'{{"model":"anthropic","max_tokens":16,"tools":{tools},'
        f'"messages":[{{"role":"user","content":[{blocks}]}}]}}').encode())))  # fmt: skip
    call = f'{{"type":"function_call","call_id":"c","name":"f","arguments":{q(args)}}}'
    out = f'{{"type":"function_call_output","call_id":"c","output":{q(text)}}}'
    items = ",".join([call, out] * repeat)
    for model in ("openai", "azure"):
        check(accepted(rig.weigh_raw(RESPONSES, (
            f'{{"model":"{model}","max_output_tokens":16,"input":[{items}],"tools":'
            f'[{{"type":"function","name":"f","parameters":{args}}}]}}').encode())))  # fmt: skip


# --- the two findings, and their relatives, at full weight --------------------------------------


@pytest.mark.parametrize("model", CHAT_MODELS)
def test_m42_reserialised_numbers_are_held_at_the_size_they_are_sent(rig: Rig, model: str) -> None:
    """F-04: `9e15` in tool arguments is sent as `9000000000000000.0` where they become JSON."""
    args = '{"a":[' + ",".join(["9e15"] * 5000) + "]}"
    check(accepted(rig.weigh(CHAT, chat(model, *tool_loop(args, ["ok", args])))))


def test_m42_a_name_copied_to_every_tool_result_is_held(rig: Rig) -> None:
    w = accepted(rig.weigh(CHAT, chat("google", *tool_loop("{}", [""] * 3000, "n" * 128))))
    check(w)
    assert w.sent.count(b"n" * 128) == 3001


def test_m42_a_schema_sent_as_text_to_bedrock_is_not_escaped_into_more_text(rig: Rig) -> None:
    schema = {"type": "object", "title": "\x7fé" * 2000}
    fmt = {"type": "json_schema", "json_schema": {"name": "s", "schema": schema}}
    check(accepted(rig.weigh(CHAT, chat("bedrock", response_format=fmt))))


def test_m42_text_labelled_as_image_data_inside_arguments_is_text(rig: Rig) -> None:
    """Only an image part the adapter built is an image; a lookalike in JSON is counted as text."""
    fake = json.dumps({"inlineData": {"mimeType": "image/png", "data": "uo zyqo " * 4000}})
    body = chat("google", *tool_loop(fake, ["ok"]))
    assert accepted(rig.weigh(CHAT, body)).estimate.input_tokens > 4000 * 3


@pytest.mark.parametrize(("model", "name"), BAD_NAMES)
def test_m43_a_name_no_provider_accepts_is_refused_before_the_hold(
    rig: Rig, model: str, name: str
) -> None:
    result = rig.weigh(CHAT, chat(model, *tool_loop("{}", ["ok"], name)))
    assert isinstance(result, Refusal) and result.code is ErrorCode.INVALID_REQUEST
    assert result.param is not None and result.param.endswith("function.name")


@pytest.mark.parametrize("model", ["google", "bedrock"])
def test_m43_a_tool_result_without_its_call_id_is_refused(rig: Rig, model: str) -> None:
    for tail in ({"role": "tool", "content": "x"}, {"role": "tool", "tool_call_id": ""}):
        calls: list[object] = [{"type": "function", "function": {"name": "f"}}]
        result = rig.weigh(CHAT, chat(model, {"role": "assistant", "tool_calls": calls}, tail))
        assert isinstance(result, Refusal)


@pytest.mark.parametrize(("model", "path"), TEXT_ROUTES)
def test_m43_text_is_sent_at_its_own_size_not_ascii_escaped(
    rig: Rig, model: str, path: str
) -> None:
    """A DEL is one byte; ASCII-escaped it was six."""
    w = accepted(rig.weigh(path, chat(model, {"role": "user", "content": "\x7f" * 50_000})))
    assert w.growth < 1.05


@pytest.mark.parametrize(("model", "path"), TEXT_ROUTES)
def test_m43_a_number_that_is_not_json_is_refused_before_the_hold(
    rig: Rig, model: str, path: str
) -> None:
    for number in ("NaN", "Infinity", "1e999"):
        body = f'{{"model":"{model}","max_tokens":16,"messages":[{{"role":"user","content":"hi"}}],'
        result = rig.weigh_raw(path, (body + f'"temperature":{number}}}').encode())
        assert isinstance(result, Refusal) and result.code is ErrorCode.INVALID_REQUEST


# --- speech, transcription, embeddings: nothing grows ---------------------------------------------


def test_m42_speech_embeddings_and_audio_are_sent_as_held(rig: Rig) -> None:
    text = "é\x7f😀" * 1000
    for model, voice in (("tts", "alloy"), ("eleven", "a" * 20)):
        body = {"model": model, "input": text, "voice": voice}
        w = accepted(rig.weigh(SPEECH, body))
        sent = json.loads(w.sent)
        assert len(sent.get("input") or sent["text"]) == w.estimate.characters
        assert w.growth <= 1.1
    items: dict[str, object] = {"model": "embed", "input": [text, "x"]}
    w = accepted(rig.weigh(EMBEDDINGS, items))
    assert w.sent_tokens() <= w.estimate.input_tokens and w.growth <= 1.1
    audio = wav(2.0)
    for model in ("stt", "azure-stt"):
        head = f'--b\r\nContent-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'
        head += '--b\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\n'
        raw = head.encode() + audio + b"\r\n--b--\r\n"
        w = accepted(rig.weigh_raw(TRANSCRIPTIONS, raw, "multipart/form-data; boundary=b"))
        assert w.sent.count(audio) == 1 and len(w.sent) <= w.raw + SLACK


# --- memory, depth and counted work (T-DOS-07) ----------------------------------------------------

SIZE = 64 * 1024
# Times the bodies named here, steps 1 to 8, the body's own bytes aside. Measured at most 50.3
# (deep nesting with one emoji; 46.8 without), and about the same at 1 MiB (ADR-0055).
MEMORY = 52
_NOT_ON_BEDROCK = {"long gemini name", "minimal calls", "results without content"}
_HI = '"messages":[{"role":"user","content":"hi"}'


def _fill(head: str, unit: str, tail: str) -> bytes:
    return (head + ",".join([unit] * ((SIZE - len(head)) // (len(unit) + 1))) + tail).encode()


_TOOL = '{"type":"function","function":{"name":"f","parameters":'
_FN = '{"type":"function","function":{"name":"f"}}'
_FN_ID = '{"id":"c",' + _FN[1:]
_CALL = '"messages":[{"role":"assistant","tool_calls":[' + _FN_ID.partition('"f"}')[0]
_RESULT = '{"role":"tool","tool_call_id":"c","content":""}'
_BARE, _EMPTY = '{"function":{"name":"f"}}', '{"role":"tool","tool_call_id":"c"}'
_DEEP = '{"":' * 95 + "0" + "}" * 95
_FMT = '],"response_format":{"type":"json_schema","json_schema":{"name":"s","schema":{"a":['
_ARGS = _CALL + '"f","arguments":"{\\"a\\":['
_ARGS_END = ']}"}}]}]'
_WORD = _ARGS[:-1] + '\\"'  # one string: the word is the whole value
SHAPES = {
    "floats": (_HI + '],"tools":[' + _TOOL + "[", "9e15", "]}}]"),
    "nested tool lists": (_HI + '],"tools":[' + _TOOL + "[" * 90, "0", "]" * 90 + "}}]"),
    "empty tool objects": (_HI + '],"tools":[' + _TOOL + "[", "{}", "]}}]"),
    "bare tools": (_HI + '],"tools":[', _FN, "]"),
    "tool calls": (_HI + ',{"role":"assistant","tool_calls":[', _FN_ID, "]}]"),
    "long name": (_CALL + '"' + "n" * 64 + '"}}]},', _RESULT, "]"),
    "long gemini name": (_CALL + '"' + "n" * 128 + '"}}]},', _RESULT, "]"),
    "short messages": ('"messages":[', '{"role":"user","content":""}', "]"),
    "parts": ('"messages":[{"role":"user","content":[', '{"type":"text","text":""}', "]}]"),
    "stops": (_HI + '],"stop":[', '"1"', "]"),
    "nests in a tool": (_HI + '],"tools":[' + _TOOL + "[", "[" * 95 + "]" * 95, "]}}]"),
    "object nests in a tool": (_HI + '],"tools":[' + _TOOL + "[", _DEEP, "]}}]"),
    "objects in a tool": (_HI + '],"tools":[' + _TOOL + "[", '{"":{"":{"":{}}}}', "]}}]"),
    "lists in a tool": (_HI + '],"tools":[' + _TOOL + "[", "[{}]", "]}}]"),
    "nests in a schema": (_HI + _FMT, "[" * 90 + "]" * 90, "]}}}"),
    "nests in arguments": (_ARGS, "[" * 95 + "]" * 95, _ARGS_END),
    "objects in arguments": (_ARGS, '{\\"\\":{\\"\\":{}}}', _ARGS_END),
    "minimal calls": (_HI + ',{"role":"assistant","tool_calls":[', _BARE, "]}]"),
    "results without content": (_CALL + '"' + "n" * 128 + '"}}]},', _EMPTY, "]"),
    "one long word in arguments": (_WORD, "aB" * (SIZE // 2 - 200), '\\"' + _ARGS_END[1:]),
}  # fmt: skip


def _shape(model: str, name: str, wide: str = "") -> bytes:
    head, unit, tail = SHAPES[name]
    if wide:  # one wide character: Python then stores any text it is part of at 2 or 4 bytes each
        mark = '\\"a\\":[' if '\\"a\\":[' in head else '"parameters":['
        mark = '"schema":{"a":[' if '"schema":{"a":[' in head else mark
        quote = '\\"' if mark.startswith("\\") else '"'
        if mark in head:
            head = head.replace(mark, f"{mark}{quote}{wide}{quote},", 1)
        else:
            system = f'"messages":[{{"role":"system","content":"{wide}"}},'
            head = head.replace('"messages":[', system, 1)
    return _fill(f'{{"model":"{model}","max_tokens":16,' + head, unit, tail + "}")


def _memory_table() -> list[Any]:
    """Every shape plain, and with one emoji where it is converted; the rest by `make test-memory`.

    Azure OpenAI is left out: it renders with OpenAI's code.
    """
    rows = []
    for model in ("openai", "google", "bedrock"):
        for wide in ("", "漢", "😀"):
            usual = wide == "" or (wide == "😀" and model != "openai")
            marks = () if usual else (pytest.mark.slow, pytest.mark.memory)
            rows += [pytest.param(model, name, wide, marks=marks) for name in SHAPES]
    return rows


@pytest.mark.parametrize(("model", "name", "wide"), _memory_table())
def test_t_dos_07_m43_the_worst_bodies_found_stay_within_the_growth_and_memory_limits(
    rig: Rig, model: str, name: str, wide: str
) -> None:
    raw = _shape(model, name, wide)
    result = rig.weigh_raw(CHAT, raw)
    if isinstance(result, Refusal):
        assert model == "bedrock" and name in _NOT_ON_BEDROCK, result
        return
    assert len(result.sent) <= 6 * len(raw) + SLACK
    assert rig.peak(CHAT, raw) <= MEMORY


def test_t_dos_07_the_gate_charges_a_json_byte_at_least_the_peak_of_the_bodies_named_here() -> None:
    """A JSON body is charged its bytes times the factor: the bytes and the peak asserted above."""
    assert 1 + MEMORY <= intake.JSON_AMPLIFICATION


@pytest.mark.parametrize("where", ["tools", "response_format", "arguments"])
@pytest.mark.parametrize("model", CHAT_MODELS)
def test_t_dos_07_m43_deep_json_is_refused_without_building_its_indentation(
    rig: Rig, model: str, where: str
) -> None:
    """Depth 900 in a body of 130 kB: rendered with indentation to size the bound, 900 times it."""
    nested = "[" * 900 + ",".join(["0"] * 64_000) + "]" * 900
    tool = f'"tools":[{_TOOL}{nested}}}}}]'
    fmt = f'"response_format":{{"type":"json_schema","json_schema":{{"schema":{{"a":{nested}}}}}}}'
    args = json.dumps('{"a":' + nested + "}")
    call = f'{{"id":"c","type":"function","function":{{"name":"f","arguments":{args}}}}}'
    extra = {"tools": tool, "response_format": fmt, "arguments": '"user":"u"'}[where]
    tail = f',{{"role":"assistant","tool_calls":[{call}]}}]' if where == "arguments" else "]"
    raw = f'{{"model":"{model}","max_tokens":16,{_HI}{tail},{extra}}}'.encode()
    assert rig.peak(CHAT, raw) <= MEMORY
    converted = model in ("google", "bedrock")
    if where != "arguments" or converted:  # elsewhere arguments stay the client's own string
        result = rig.weigh_raw(CHAT, raw)
        assert isinstance(result, Refusal) and result.code is ErrorCode.INVALID_REQUEST


@pytest.mark.parametrize("name", SHAPES)
@pytest.mark.parametrize("model", CHAT_MODELS)
def test_t_dos_07_m43_the_tokenizer_reads_a_bounded_multiple_of_the_body(
    rig: Rig, model: str, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Event-loop time, counted, not timed: the heuristic's work is linear in what it reads."""
    read = 0
    real = heuristic.heuristic_tokens

    def counting(text: str, words: heuristic.Memo | None = None) -> int:
        nonlocal read
        read += len(text)
        return real(text, words)

    monkeypatch.setattr(text_count, "heuristic_tokens", counting)
    raw = _shape(model, name)
    rig.weigh_raw(CHAT, raw)
    assert read <= 2 * (6 * len(raw) + SLACK)  # what the client wrote, and what is sent


DISTINCT = 2000  # more than any small memo holds, fewer than the 4,096 entries it has


@pytest.mark.parametrize("model", ["google", "bedrock"])
def test_t_dos_07_m43_distinct_numbers_that_print_long_are_not_taken_apart_one_by_one(
    rig: Rig, model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`100e13` is sent as 16 digits. Whole numbers are counted by length, not word by word."""
    args = '{"a":[' + ",".join(f"{100 + i % DISTINCT}e13" for i in range(8 * DISTINCT)) + "]}"
    body = chat(model, *tool_loop(args, ["ok"]))
    assert _words_taken_apart(rig, body, monkeypatch, str.isdigit) == 0


def test_t_dos_07_m43_distinct_copied_names_are_each_counted_once(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"n{i:04d}" + "a1" * 61 for i in range(DISTINCT)]
    calls = [
        {"id": str(i), "type": "function", "function": {"name": n}} for i, n in enumerate(names)
    ]
    results = [
        {"role": "tool", "tool_call_id": str(i % DISTINCT), "content": ""}
        for i in range(8 * DISTINCT)
    ]
    body = chat("google", {"role": "assistant", "tool_calls": calls}, *results)
    long = _words_taken_apart(rig, body, monkeypatch, lambda w: len(w) > 100)
    assert DISTINCT <= long <= 2 * DISTINCT


def _words_taken_apart(
    rig: Rig, body: dict[str, object], monkeypatch: pytest.MonkeyPatch, which: Callable[[str], bool]
) -> int:
    taken = 0
    real = heuristic._word_tokens

    def counting(word: str) -> int:
        nonlocal taken
        taken += which(word)
        return real(word)

    monkeypatch.setattr(heuristic, "_word_tokens", counting)
    accepted(rig.weigh(CHAT, body))
    return taken


# --- through the whole gateway ------------------------------------------------------------------


@async_test
async def test_t_dos_07_f06_a_small_gemini_body_is_never_sent_large(tmp_path: Path) -> None:
    """F-06: a 20,000-character name and 1,000 tool results, 60 kB in and 20 MB out before."""
    sent: list[int] = []

    class Sink:
        async def send(self, request: httpx.Request, *, stream: bool = False) -> httpx.Response:
            sent.append(len(request.content))
            return httpx.Response(400, json={"error": {}}, request=request)

    async with open_stack(tmp_path, pipeline_kwargs={"sender": Sink()}) as s:
        r = await s.post(CHAT, chat("gemini", *tool_loop("{}", [""] * 1000, "n" * 20_000)))
        assert r.status_code == 400
        assert (sent, await s.totals(), s.observer.held) == ([], (0, 0), [])


@async_test
async def test_t_mon_12_m42_a_body_larger_than_its_hold_is_never_sent(tmp_path: Path) -> None:
    """A faulty adapter whose `translate` grows the body: refused, nothing sent, nothing held."""

    class Grows(OpenAIProvider):
        def translate(self, req: CleanRequest, deployment: Deployment) -> UpstreamRequest:
            up = super().translate(req, deployment)
            return UpstreamRequest(up.method, up.url, up.headers, up.body + b" " * 10_000)

    async with open_stack(tmp_path, providers={"openai": Grows()}) as s:
        r = await s.chat()
        assert r.status_code == 500
        s.assert_no_contact()
        assert await s.totals() == (0, 0)
        assert [e.fault.error_class for e in s.observer.internal] == ["OutgrewHold"]


@async_test
async def test_t_dos_07_m43_a_rendered_body_past_the_growth_limit_is_refused_unheld(
    tmp_path: Path,
) -> None:
    """The backstop, reached only by a faulty adapter: one whose `render` grows the body."""

    class Grows(OpenAIProvider):
        extra = 0

        def render(self, req: CleanRequest) -> Sent:
            sent = super().render(req)
            return Sent(sent.body, lambda: sent.wire + b" " * self.extra)

    adapter = Grows()
    async with open_stack(tmp_path, providers={"openai": adapter}) as s:
        adapter.extra = 10_000  # the body is about 80 bytes: 6 times that plus 8 KiB is exceeded
        r = await s.chat()
        assert (r.status_code, r.json()["error"]["code"]) == (413, "request_too_large")
        s.assert_no_contact()
        assert (await s.totals(), s.observer.held) == ((0, 0), [])


@async_test
async def test_m42_an_untranslatable_request_is_refused_with_nothing_held(tmp_path: Path) -> None:
    async with open_stack(tmp_path) as s:
        for model in ("gemini", "bedrock-haiku"):
            r = await s.chat(model, seed=1)
            assert (r.status_code, r.json()["error"]["param"]) == (400, "seed")
        s.assert_no_contact()
        assert s.observer.held == []


# --- legitimate requests still work ---------------------------------------------------------------


@pytest.mark.parametrize("model", CHAT_MODELS)
def test_m43_long_tool_loops_big_schemas_and_large_numbers_still_work(rig: Rig, model: str) -> None:
    messages: list[object] = [{"role": "user", "content": "Olá, 世界 \x7f"}]
    for i in range(400):
        fn = {"name": f"search_{i % 8}", "arguments": json.dumps({"q": "x" * 50, "n": 6.02e23})}
        call = {"id": f"call_{i}", "type": "function", "function": fn}
        messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
        answer = json.dumps({"rows": [1e15, -0.0, 12345678901234567890], "t": "é" * 40})
        messages.append({"role": "tool", "tool_call_id": f"call_{i}", "content": answer})
    schema: object = {"type": "string"}
    for _ in range(20):
        schema = {"type": "object", "properties": {f"p{j}": schema for j in range(1)} | {"n": {}}}
    tools = [
        {"type": "function", "function": {"name": f"search_{i}", "parameters": schema}}
        for i in range(128)
    ]
    w = accepted(rig.weigh(CHAT, chat(model, *messages, tools=tools, stop=[])))
    check(w)
    assert w.growth <= 1.5


def test_m42_a_tool_result_that_is_not_finite_json_is_sent_as_text(rig: Rig) -> None:
    """Python tools print NaN: kept as the text it is, not turned into invalid JSON."""
    for text in ('{"loss": NaN}', '{"x": 1e999}'):
        w = accepted(rig.weigh(CHAT, chat("google", *tool_loop("{}", [text]))))
        part = json.loads(w.sent)["contents"][-1]["parts"][0]["functionResponse"]
        assert part["response"] == {"result": text}
