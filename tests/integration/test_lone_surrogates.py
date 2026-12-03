"""M-42: half an emoji in text is sent as its JSON escape, as up to 0.6.1, and held at no less.

Cutting a string in the middle of an emoji leaves a lone surrogate, which JSON can spell
(`\\ud83d`) and UTF-8 cannot. It stays in the history of a conversation, so refusing it would
refuse every later turn. This file uses only names 0.6.0 has: run on it, the same cases pass, and
`HELD` is what it held for them (input tokens, hard bound), recorded by running it there.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.integration.sent_rig import (
    CHAT,
    EMBEDDINGS,
    MESSAGES_PATH,
    RESPONSES,
    SPEECH,
    Rig,
    accepted,
    chat,
    tool_loop,
)

LONE, LOW = "\ud83d", "\udc00"
CUT = "cut " + LONE + " and " + LOW
TIMES = CUT * 50
ESCAPED = json.dumps({"t": LONE, LOW: "k"})  # JSON text whose strings escape a lone surrogate
RAW = '{"t":"' + LONE + '"}'  # JSON text that holds one
type Doc = dict[str, object]


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    with pytest.MonkeyPatch.context() as patch:
        yield Rig(tmp_path, patch)


def _tools(text: str) -> list[Doc]:
    schema = {"type": "object", "title": text}
    return [
        {"type": "function", "function": {"name": "f", "description": text, "parameters": schema}}
    ]


def _chat_cases(model: str) -> dict[str, tuple[str, Doc]]:
    schema = {"type": "object", "title": TIMES}
    fmt = {"type": "json_schema", "json_schema": {"name": "s", "schema": schema}}
    part: Doc = {"type": "text", "text": TIMES}
    hi: Doc = {"role": "user", "content": "x"}
    cases: dict[str, Doc] = {
        "user": chat(model, {"role": "user", "content": TIMES}),
        "part": chat(model, {"role": "user", "content": [part]}),
        "system": chat(model, {"role": "system", "content": TIMES}, hi),
        "assistant": chat(model, hi, {"role": "assistant", "content": TIMES}),
        "tools": chat(model, tools=_tools(TIMES)),
        "format": chat(model, response_format=fmt),
        "result text": chat(model, *tool_loop("{}", [TIMES])),
        "result json escaped": chat(model, *tool_loop("{}", [ESCAPED])),
        "result json raw": chat(model, *tool_loop("{}", [RAW])),
        "arguments escaped": chat(model, *tool_loop(ESCAPED, ["ok"])),
        "arguments raw": chat(model, *tool_loop(RAW, ["ok"])),
    }  # fmt: skip
    return {name: (CHAT, body) for name, body in cases.items()}


def _other_cases() -> dict[str, tuple[str, Doc]]:
    text: Doc = {"type": "text", "text": TIMES}
    use: Doc = {"type": "tool_use", "id": "t", "name": "f", "input": {"t": TIMES}}
    result: Doc = {"type": "tool_result", "tool_use_id": "t", "content": TIMES}
    user: Doc = {"role": "user", "content": [text, use, result]}
    tool: Doc = {"name": "f", "description": TIMES, "input_schema": {"title": TIMES}}
    items: list[object] = [
        {"role": "user", "content": TIMES},
        {"type": "function_call", "call_id": "c", "name": "f", "arguments": RAW},
        {"type": "function_call_output", "call_id": "c", "output": TIMES},
    ]
    responses: Doc = {"max_output_tokens": 16, "input": items, "instructions": TIMES}
    return {
        "anthropic messages": (MESSAGES_PATH, chat("anthropic", user, system=TIMES, tools=[tool])),
        "openai responses": (RESPONSES, {"model": "openai", **responses}),
        "azure responses": (RESPONSES, {"model": "azure", **responses}),
        "openai embeddings": (EMBEDDINGS, {"model": "embed", "input": [TIMES, "x"]}),
        "openai speech": (SPEECH, {"model": "tts", "input": TIMES, "voice": "alloy"}),
    }


CASES = {
    f"{model} {name}": case
    for model in ("openai", "azure", "google", "bedrock")
    for name, case in _chat_cases(model).items()
} | _other_cases()
HELD: dict[str, tuple[int, int]] = {
    "openai user": (790, 790),
    "openai part": (798, 801),
    "openai system": (813, 815),
    "openai assistant": (815, 818),
    "openai tools": (2425, 2952),
    "openai format": (1620, 1823),
    "openai result text": (875, 897),
    "openai result json escaped": (158, 177),
    "openai result json raw": (139, 158),
    "openai arguments escaped": (157, 177),
    "openai arguments raw": (138, 158),
    "azure user": (790, 790),
    "azure part": (798, 801),
    "azure system": (813, 815),
    "azure assistant": (815, 818),
    "azure tools": (2425, 2952),
    "azure format": (1620, 1823),
    "azure result text": (875, 897),
    "azure result json escaped": (158, 177),
    "azure result json raw": (139, 158),
    "azure arguments escaped": (157, 177),
    "azure arguments raw": (138, 158),
    "google user": (790, 790),
    "google part": (798, 801),
    "google system": (813, 815),
    "google assistant": (815, 818),
    "google tools": (2425, 2952),
    "google format": (1620, 1823),
    "google result text": (875, 897),
    "google result json escaped": (158, 177),
    "google result json raw": (139, 158),
    "google arguments escaped": (157, 177),
    "google arguments raw": (138, 158),
    "bedrock user": (790, 790),
    "bedrock part": (798, 801),
    "bedrock system": (813, 815),
    "bedrock assistant": (815, 818),
    "bedrock tools": (2425, 2952),
    "bedrock format": (1620, 1823),
    "bedrock result text": (875, 897),
    "bedrock result json escaped": (158, 177),
    "bedrock result json raw": (139, 158),
    "bedrock arguments escaped": (157, 177),
    "bedrock arguments raw": (138, 158),
    "anthropic messages": (5448, 6252),
    "openai responses": (2378, 2393),
    "azure responses": (2378, 2393),
    "openai embeddings": (772, 772),
    "openai speech": (0, 0),
}  # fmt: skip


def _strings(node: Any) -> list[str]:  # noqa: ANN401
    """Every string and key that was sent, JSON inside strings (Bedrock's schema) read too."""
    if isinstance(node, str):
        try:
            inner = json.loads(node)
        except ValueError:
            return [node]
        return [node, *_strings(inner)] if isinstance(inner, dict) else [node]
    if isinstance(node, list):
        return [s for item in node for s in _strings(item)]
    if isinstance(node, dict):
        return [s for k, v in node.items() for s in [k, *_strings(v)]]
    return []


@pytest.mark.parametrize("case", CASES)
def test_m42_a_lone_surrogate_is_sent_as_its_escape_and_held_at_no_less_than_before(
    rig: Rig, case: str
) -> None:
    path, body = CASES[case]
    w = accepted(rig.weigh_raw(path, json.dumps(body).encode()))
    sent = _strings(json.loads(w.sent))
    source = json.dumps(body)
    expected = [t for t in (TIMES, RAW, LONE) if json.dumps(t)[1:-1] in source]
    assert any(LONE in s for s in sent)
    assert TIMES not in expected or TIMES in sent  # letter for letter, nothing replaced
    assert b"\\ud83d" in w.sent and b"\xed\xa0\xbd" not in w.sent and "�".encode() not in w.sent
    tokens, bound = HELD[case]
    assert w.estimate.input_tokens >= tokens and w.estimate.input_tokens_bound >= bound
    if path == SPEECH:
        assert w.estimate.characters == len(TIMES)


@pytest.mark.parametrize("model", ["openai", "azure", "google", "bedrock"])
def test_m42_a_surrogate_written_as_raw_bytes_is_sent_as_its_escape(rig: Rig, model: str) -> None:
    """Python's JSON reads the three-byte form too; a pair of them is one emoji to the provider."""
    for text in (LONE, "😀"):
        raw = json.dumps(chat(model, {"role": "user", "content": "@"}))
        w = accepted(
            rig.weigh_raw(CHAT, raw.encode().replace(b"@", text.encode("utf-8", "surrogatepass")))
        )
        assert b"\xed" not in w.sent
        joined = text.encode("utf-16", "surrogatepass").decode("utf-16", "surrogatepass")
        assert joined in _strings(json.loads(w.sent))


def test_m42_a_lone_surrogate_is_served_by_elevenlabs_too(rig: Rig) -> None:
    """Up to 0.6.1 it raised while it encoded the body, after the hold: a 500."""
    body = {"model": "eleven", "input": TIMES, "voice": "a" * 20}
    w = accepted(rig.weigh_raw(SPEECH, json.dumps(body).encode()))
    assert json.loads(w.sent)["text"] == TIMES
    assert w.estimate.characters == len(TIMES)


@pytest.mark.parametrize("place", ["description", "schema", "format"])
@pytest.mark.parametrize("model", ["openai", "azure", "google", "bedrock"])
def test_m42_an_emoji_written_as_two_halves_is_held_as_the_emoji_it_is_sent_as(
    rig: Rig, model: str, place: str
) -> None:
    """The one hold below that of releases up to 0.6.1, which counted the halves apart."""
    fn: Doc = {"name": "f", "description": "d", "parameters": {"title": "t"}}
    fmt: Doc = {"type": "json_schema", "json_schema": {"name": "s", "schema": {"a": "@"}}}
    if place == "format":
        body = chat(model, response_format=fmt)
    else:
        fn |= {"description": "@"} if place == "description" else {"parameters": {"title": "@"}}
        body = chat(model, tools=[{"type": "function", "function": fn}])
    halves, whole = ("\ud83d\ude00".encode("utf-8", "surrogatepass"), "\U0001f600".encode())
    raw = json.dumps(body).encode()
    a, b = (accepted(rig.weigh_raw(CHAT, raw.replace(b"@", t * 2000))) for t in (halves, whole))
    assert a.sent == b.sent
    assert a.estimate == b.estimate
    assert a.estimate.input_tokens >= 4 * 2000  # the bytes of the emoji, sent once each
