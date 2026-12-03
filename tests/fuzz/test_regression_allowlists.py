"""Regressions found by the fuzz targets, pinned as ordinary tests (they run in `make test`).

`xfail(strict=True)`: the test fails today because the bug is open. When it is fixed the xfail turns
into an unexpected pass (a failure) and must be removed, so the pin cannot rot.
"""

import math
from collections.abc import Callable
from typing import Any

import pytest

from spendgate.core.errors import ErrorCode
from spendgate.providers import openai_shapes as openai
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import AuthMode, CleanRequest, Deployment, Untranslatable

NOT_FINITE = "The body holds a number that is not finite."  # the reason; the code is shared


@pytest.mark.parametrize("bad_type", [[], {}, [1], {"a": 1}])
def test_fz01_unhashable_item_type_is_refused_not_raised(bad_type: object) -> None:
    body: dict[str, Any] = {
        "model": "m",
        "input": [{"type": bad_type, "role": "user", "content": "hi"}],
    }
    refusal = openai.validate(openai.RESPONSES, body)
    assert refusal is not None
    assert refusal.param == "input[0].type"


def assert_refused_as_not_finite(request: CleanRequest) -> None:
    """Refused for that reason when rendered (before the hold) and when translated."""
    provider = OpenAIProvider()
    deployment = Deployment(
        "openai", "https://api.example.test", "m", AuthMode.API_KEY, credential="k"
    )  # pragma: allowlist secret
    steps: list[Callable[[], object]] = [
        lambda: provider.render(request).wire,
        lambda: provider.translate(request, deployment),
    ]
    for step in steps:
        with pytest.raises(Untranslatable) as caught:
            step()
        refusal = caught.value.refusal
        assert refusal.code is ErrorCode.INVALID_REQUEST
        assert (refusal.message, refusal.param) == (NOT_FINITE, None)


# The allowlists target's OpenAI case (SPENDGATE_FUZZ_SEED=20261203, shrunk to this embeddings body
# with `inf`): no JSON carries NaN or an infinity, so the adapter refuses the body as
# `invalid_request` when it renders it, before the hold, and again when it translates it (M-43,
# ADR-0049). It used to be sent with a bare `Infinity`.
@pytest.mark.parametrize("number", [math.inf, -math.inf, math.nan])
def test_m43_a_number_json_cannot_carry_is_refused_when_rendered_and_translated(
    number: float,
) -> None:
    body: dict[str, Any] = {
        "model": "m",
        "input": [["a", {"type": "input_file", "input_file": number}], "b"],
        "encoding_format": "float",
    }
    assert_refused_as_not_finite(CleanRequest(openai.EMBEDDINGS, "m", body))


_SCHEMA_NAN = {"type": "object", "properties": {"a": {"type": "number", "default": math.nan}}}


# The same rule on chat, which the short run reaches rarely: a sampling field and a number inside a
# tool's schema. Tool call arguments are text on OpenAI and are sent as written; the converting
# adapters read them as JSON and are pinned in tests/integration/test_sent_counting.py.
@pytest.mark.parametrize(
    "extra",
    [
        {"temperature": math.inf},
        {"top_p": -math.inf},
        {"tools": [{"type": "function", "function": {"name": "f", "parameters": _SCHEMA_NAN}}]},
    ],
)
def test_m43_a_chat_body_with_a_number_json_cannot_carry_is_refused(extra: dict[str, Any]) -> None:
    body: dict[str, Any] = {"model": "m", "messages": [{"role": "user", "content": "hi"}], **extra}
    assert_refused_as_not_finite(CleanRequest(openai.CHAT, "m", body, output_ceiling=64))
