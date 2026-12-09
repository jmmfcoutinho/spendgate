"""The hold covers LiteLLM's history fields on chat (M-42, ADR-0061).

An app appends each answer as LiteLLM returned it: thinking text, signed thinking blocks and
Gemini's thought signatures go back upstream and are billed as input, and a signature may stand for
more thinking than its text shows. Each is held at no less than its bytes, nor than the margined
heuristic count where that is larger.
"""

import math
from collections.abc import Callable
from typing import Any

import pytest

from spendgate.core.cost import Estimate
from spendgate.core.estimate import DEFAULT_SAFETY_PERCENT, RequestKind, estimate
from spendgate.core.heuristic import heuristic_tokens, utf8_bound
from tests.unit.test_estimate import CHAT

CALL: dict[str, Any] = {
    "id": "toolu_fake01",
    "type": "function",
    "function": {"name": "get_status", "arguments": '{"service": "db"}'},
}
# Prose counts far below its bytes, symbols and control characters at or above them, and a
# signature is base64: each must be held at the larger of the two.
TEXTS = {
    "prose": "Let me check the status of the database before I answer. " * 40,
    "symbols": "#{}[]<>|~^`\\" * 80,
    "controls": "\x01\x02\x03\r" * 80,
    "cjk": "思考する前に確認します。" * 40,
    "base64": "c2lnLWZha2UtZ2VtaW5pLTAwMDA+/=" * 40,
}


def _assistant(**fields: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"role": "assistant", "content": None, "tool_calls": [CALL], **fields}


PLACES: dict[str, Callable[[str], dict[str, Any]]] = {
    "reasoning_content": lambda s: _assistant(reasoning_content=s),
    "thinking_blocks": lambda s: _assistant(
        thinking_blocks=[{"type": "thinking", "thinking": s, "signature": "sig-fake"}]
    ),
    "signature": lambda s: _assistant(
        thinking_blocks=[{"type": "thinking", "thinking": "x", "signature": s}]
    ),
    "redacted_thinking": lambda s: _assistant(
        thinking_blocks=[{"type": "redacted_thinking", "data": s}]
    ),
    "provider_specific_fields": lambda s: _assistant(
        provider_specific_fields={"citations": None, "reasoning_content": s}
    ),
    "thought_signature": lambda s: _assistant(
        tool_calls=[{**CALL, "provider_specific_fields": {"thought_signature": s}}]
    ),
}


def _held(message: dict[str, Any]) -> Estimate:
    body = {
        "model": "m",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "hello"}, message],
    }
    held = estimate(RequestKind.CHAT, body, entry=CHAT)
    assert isinstance(held, Estimate), held
    return held


@pytest.mark.parametrize("text", sorted(TEXTS))
@pytest.mark.parametrize("place", sorted(PLACES))
def test_m42_litellms_history_fields_are_held_at_their_bytes_or_their_margined_count(
    place: str, text: str
) -> None:
    value = TEXTS[text]
    with_field, without = _held(PLACES[place](value)), _held(PLACES[place](""))
    added = with_field.input_tokens - without.input_tokens
    margined = math.ceil(heuristic_tokens(value) * (100 + DEFAULT_SAFETY_PERCENT) / 100)
    assert added >= utf8_bound(value), (place, text)
    assert added >= margined, (place, text)
    assert with_field.input_tokens_bound - without.input_tokens_bound >= utf8_bound(value)


def test_m42_prose_as_thinking_is_held_at_its_bytes_and_as_content_at_its_count() -> None:
    prose = TEXTS["prose"]
    base = _held({"role": "assistant", "content": ""}).input_tokens
    as_content = _held({"role": "assistant", "content": prose}).input_tokens - base
    as_thinking = _held({"role": "assistant", "content": "", "reasoning_content": prose})
    assert as_content < utf8_bound(prose) <= as_thinking.input_tokens - base


def test_m42_a_history_value_is_counted_whole() -> None:
    """Every block of a list and every string in it, keys included, at least at their bytes."""
    blocks = [
        {"type": "thinking", "thinking": TEXTS["prose"], "signature": TEXTS["base64"]},
        {"type": "redacted_thinking", "data": TEXTS["base64"]},
    ]
    added = (
        _held(_assistant(thinking_blocks=blocks)).input_tokens - _held(_assistant()).input_tokens
    )
    strings = [s for block in blocks for pair in block.items() for s in pair]
    assert added >= sum(map(utf8_bound, strings))
