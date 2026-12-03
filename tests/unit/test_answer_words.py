"""The one list of words that say an answer was begun, and the names that carry one (M-28)."""

import json

import pytest

from spendgate.providers.answer_words import (
    ABOUT_A_VERDICT,
    ABOUT_AN_ANSWER,
    answer_in,
    has_word,
    speaks_of_answer,
)
from spendgate.providers.port import Json, UpstreamResponse

EXPECTED = [
    "output", "generat", "complet", "truncat", "finish", "interrupt", "stopped", "refus",
    "reached", "cut ", " cut", "policy", "safety", "safeguard", "filter", "moderat", "blocked",
    "flagged", "violat", "classif", "invalid_prompt",
]  # fmt: skip
NAMES = [
    "max_output_tokens", "max_completion_tokens", "maxOutputTokens", "output_text",
    "function_call_output", "No tool output found for function call", "outputConfig",
    "output_config", "generation_config", "generationConfig", "'refusal'", "v1/chat/completions",
    "generativelanguage.googleapis.com", "GenerativeService", "StreamGenerateContent",
    "GenerateContentRequest", "generateContent", "no identity-based policy allows",
    "no resource-based policy allows", "no session policy allows",
    "no service control policy allows", "no role trust policy allows",
    "explicit deny in an identity-based policy", "explicit deny in a resource control policy",
    "explicit deny in a service control policy", "explicit deny in a resource-based policy",
    "explicit deny in a session policy", "throughput", "no VPC endpoint policy allows",
    "explicit deny in a VPC endpoint policy", "no resource control policy allows",
    "explicit deny in the role trust policy", "arn:aws:iam::1:role/content-moderation-prod",
    "arn:aws-cn:organizations::1:policy/o-x/service_control_policy/p-x",
    "arn:aws:sts::1:assumed-role/output/filter",
]  # fmt: skip


HONEST = [
    "This model's maximum context length is 128000 tokens. However, you requested 130000 tokens"
    " (125000 in the messages, 5000 in the completion). Please reduce the length of the messages"
    " or completion.",
    "max_tokens is too large: 5000. This model supports at most 4096 completion tokens, whereas"
    " you provided 5000.",
    "max_completion_tokens is too large: 5000. This model supports at most 4096 completion tokens,"
    " whereas you provided 5000.",
    "Your AWS Marketplace subscription for this model cannot be completed at this time.",
    "You have reached your quota.", "Your account has reached its limit.", "You reached your quota",
    "You've reached your monthly usage limit.", "Your organization reached its monthly spend limit",
    "Your project has reached its limit.", "You have reached the daily quota.",
    "Your billing hard limit has been reached.", "Your quota was reached",
    "The account quota is reached.",
]  # fmt: skip


def answer(body: Json) -> UpstreamResponse:
    return UpstreamResponse(400, {}, json.dumps(body).encode())


def test_the_list_is_the_one_the_rule_names() -> None:
    assert [*ABOUT_AN_ANSWER, *ABOUT_A_VERDICT] == EXPECTED


@pytest.mark.parametrize("word", EXPECTED)
def test_m28_a_word_is_found_wherever_an_error_can_say_it(word: str) -> None:
    for said in (f"a {word}b", f"a {word}b".upper()):
        assert speaks_of_answer(answer({"error": {"message": said}}))
        assert speaks_of_answer(answer({"error": {"code": said, "type": None}}))
        assert speaks_of_answer(answer({"error": {"innererror": {"x": [said]}}}))
        assert speaks_of_answer(answer({"error": {}, "beside": said}))
        assert speaks_of_answer(answer([{"message": said}]))
        assert speaks_of_answer(answer(said))
        assert speaks_of_answer(UpstreamResponse(400, {}, f"<p>{said}</p>".encode()))
        assert speaks_of_answer(UpstreamResponse(400, {}, b"\xff" + said.encode()))


@pytest.mark.parametrize("name", NAMES)
def test_m28_a_name_is_no_word_and_hides_none(name: str) -> None:
    assert not speaks_of_answer(answer({"error": {"message": f"Bad {name}."}}))
    assert speaks_of_answer(answer({"error": {"message": f"Bad {name}: the output went."}}))


@pytest.mark.parametrize("message", HONEST)
def test_m28_an_honest_message_counts_only_when_it_is_the_whole_message(message: str) -> None:
    for where in ("error", "detail"):
        assert not speaks_of_answer(answer({where: {"message": message}}))
        assert not speaks_of_answer(answer({where: {"message": message.upper()}}))
        for said in (f"The model ended early. {message}", f"{message} All were used.",
                     f"x{message}", f"{message}x", f" {message}", f"{message}\n"):  # fmt: skip
            assert speaks_of_answer(answer({where: {"message": said}})), said
        for at in (i for i, letter in enumerate(message) if letter == " "):
            said = f"{message[:at]} aborted{message[at:]}"
            assert speaks_of_answer(answer({where: {"message": said}})), said
        assert speaks_of_answer(answer({where: {"message": message, "x": "the output was lost"}}))
        assert speaks_of_answer(answer({where: {"message": message}, "x": "truncated"}))
        assert speaks_of_answer(answer({where: {"message": message, "inner": message}}))
        assert speaks_of_answer(answer({where: {"message": message, "code": "cut off"}}))
    assert not speaks_of_answer(answer({"message": message}))
    assert speaks_of_answer(answer({"message": message, "detail": "it was cut off"}))
    assert speaks_of_answer(answer({"message": f"{message} Decoding was aborted."}))
    assert speaks_of_answer(answer([{"message": message}]))
    assert speaks_of_answer(answer(message))
    assert speaks_of_answer(UpstreamResponse(400, {}, message.encode()))


def test_m28_the_parameter_an_error_names_is_not_searched() -> None:
    assert not speaks_of_answer(answer({"error": {"param": "output", "message": "Bad."}}))
    assert speaks_of_answer(answer({"error": {"message": "Bad."}, "param": "output"}))


@pytest.mark.parametrize("body", ["", "null", "{}", "[]", "Bad request.", "\x00"])
def test_a_body_without_a_word_says_nothing(body: str) -> None:
    assert not speaks_of_answer(UpstreamResponse(400, {}, body.encode()))


def test_m28_a_refused_prompt_is_searched_for_words_about_an_answer_only() -> None:
    assert not answer_in({"error": {"code": "content_filter", "message": "blocked by policy"}})
    assert all(answer_in({"x": [{"y": f"a {word}b"}]}) for word in ABOUT_AN_ANSWER)
    assert answer_in({"content_filter_completion": {}})
    assert has_word("OUTPUT", ABOUT_AN_ANSWER) and not has_word("input", ABOUT_AN_ANSWER)
