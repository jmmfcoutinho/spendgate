"""Whether an error answer speaks of an answer that was begun, or of a safety system's verdict.

One word list for every adapter (M-28, ADR-0044). A word means "output may exist": the answer then
costs the whole hold, before any reason to charge less is looked at. It is what we recognise, not a
proof: a wording without any of these words is not seen. OpenAI's classifiers run "as model outputs
are generated", so a verdict counts like an answer. Like `billing`, this is not an adapter.
"""

import json
import re
from collections.abc import Mapping

from spendgate.providers.port import Json, UpstreamResponse, load_json

ABOUT_AN_ANSWER = (
    *("output", "generat", "complet", "truncat", "finish", "interrupt", "stopped", "refus"),
    *("reached", "cut ", " cut"),
)
ABOUT_A_VERDICT = (
    *("policy", "safety", "safeguard", "filter", "moderat", "blocked", "flagged", "violat"),
    *("classif", "invalid_prompt"),
)
# Names that carry one of those words and say nothing of an answer: request fields and values, the
# methods of the Gemini API, and what an AWS access-denied message is made of: ARNs (a role, a
# resource or a policy has the name its owner gave it) and the kinds of policy that docs.aws.amazon.
# com/IAM/latest/UserGuide/troubleshoot_access-denied.html lists. Removed before the search.
_POLICY = (
    "(?:identity-based|resource-based|session|service control|resource control|vpc endpoint"
    "|role trust) policy"
)
_NAMES = re.compile(
    r"max_output_tokens|max_completion_tokens|maxoutputtokens|output_text|function_call_output"
    r"|no tool output found for function call|output_?config|generation_?config|'refusal'"
    r"|chat/completions|generativelanguage|generativeservice|(?:stream)?generatecontent(?:request)?"
    r"|arn:aws[a-z-]*:[^\s\"'\\,]+"
    rf"|no {_POLICY} allows|deny in (?:an?|the) {_POLICY}"
)

# Whole messages that carry a word and say nothing of an answer: a prompt that is too long, a limit
# that is too large, a Marketplace subscription, and a quota or limit of the account (never "token
# limit", nor "you have reached your limit", which may be one). With a word before or behind it such
# a sentence may stand beside a cut-off answer, so only the whole message counts (ADR-0044).
_WHO = r"(?:your|the|this) (?:account|organization|project|subscription|workspace|team|plan)"
_LIMIT = (
    r"(?:(?:(?:account|organization|project|subscription|workspace|team|plan|usage|spend|spending"
    r"|credit|billing|hard|soft|monthly|daily|weekly) )+limit"
    r"|(?:(?:account|organization|project|usage|credit|monthly|daily|weekly) )*quota)"
)
_HONEST = re.compile(
    r"this model's maximum context length is [0-9]+ tokens\. however, you requested [0-9]+ tokens"
    r" \([0-9]+ in the messages, [0-9]+ in the completion\)\."
    r" please reduce the length of the messages or completion\."
    r"|max_(?:completion_)?tokens is too large: [0-9]+\. this model supports at most [0-9]+"
    r" completion tokens, whereas you provided [0-9]+\."
    r"|your aws marketplace subscription for this model cannot be completed at this time\."
    rf"|(?:you(?: have|'ve)?|{_WHO}(?: has)?) reached (?:your|its|the) {_LIMIT}\.?"
    rf"|{_WHO}(?: has)? reached its limit\.?"
    rf"|(?:your|the) {_LIMIT} (?:has been|was|is) reached\.?",
    re.IGNORECASE | re.ASCII,
)


def speaks_of_answer(response: UpstreamResponse) -> bool:
    """A word of either list anywhere in the body but in `error.param`, which only names a field,
    and in a message that is as a whole an honest one."""
    body = load_json(response.body)
    if isinstance(body, Mapping):
        error, detail = body.get("error"), body.get("detail")  # `detail`: ElevenLabs
        if isinstance(error, Mapping):
            error = {**error, "param": None}
        body = {**body, "error": _unless_honest(error), "detail": _unless_honest(detail)}
        body = _unless_honest(body)
    if body is None:  # not JSON: the text as it came
        return has_word(response.body.decode(errors="replace"), ABOUT_AN_ANSWER + ABOUT_A_VERDICT)
    return has_word(json.dumps(body, ensure_ascii=False), ABOUT_AN_ANSWER + ABOUT_A_VERDICT)


def _unless_honest(value: Json) -> Json:
    """The object without its `message`, when that is one of the honest ones and nothing else."""
    message = value.get("message") if isinstance(value, Mapping) else None
    if isinstance(value, Mapping) and isinstance(message, str) and _HONEST.fullmatch(message):
        return {**value, "message": None}
    return value


def has_word(text: str, words: tuple[str, ...]) -> bool:
    rest = _NAMES.sub("", text.lower())
    return any(word in rest for word in words)


def answer_in(value: Json) -> bool:
    """A word about an answer anywhere in a parsed body (its verdict words are expected there)."""
    return has_word(json.dumps(value, ensure_ascii=False), ABOUT_AN_ANSWER)
