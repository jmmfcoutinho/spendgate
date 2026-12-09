"""From what a request holds to input tokens and their hard bound (M-14, M-42). Pure.

A converting adapter's body is counted beside the client's, and the larger is held, separately for
the structured fields (tools, output format) and for everything else: the count of what is sent can
raise a hold and never lower it.
"""

from dataclasses import dataclass, field
from decimal import Decimal

from spendgate.core.heuristic import utf8_bound
from spendgate.core.sent import Counted
from spendgate.core.text_count import Counter, Text

# Added to the text count before the safety factor. Chat formats cost a few tokens per message
# (role, separators) and a few per request (reply priming); 8 and 16 sit above published figures.
MESSAGE_OVERHEAD_TOKENS = 8
REQUEST_OVERHEAD_TOKENS = 16
# Providers render tool definitions into a hidden system prompt around the JSON (counted as text
# below): Anthropic publishes 286 to 804 tokens per request for it by model and tool choice ("Tool
# use", Pricing, read 2026-12-01; 804 is Opus 4.7 with a forced tool), OpenAI wraps each function in
# a namespace. Added, like the overheads above, before the safety factor, for every provider: with
# one tool and one message the total is above the 804 published.
TOOLS_OVERHEAD_TOKENS = 600
TOOL_OVERHEAD_TOKENS = 32  # per definition
# A JSON-schema or JSON-mode output format is also turned into hidden instructions around the
# schema (counted as text below); assumed to fit the same budget as the tool prompt.
STRUCTURED_OUTPUT_OVERHEAD_TOKENS = 600


@dataclass(slots=True)
class Input:
    """What the walk of the client's body found: text to count plus the things that are not."""

    plain: Text
    structured: Text  # tools and output formats, as JSON
    structured_output: bool = False
    messages: int = 0
    tools: int = 0  # tool definitions, each rendered into the hidden prompt
    images: int = 0
    fixed_tokens: int = 0  # embedding token ids, opaque blobs at their bytes: hard, no margin
    audio_seconds: Decimal = field(default_factory=Decimal)
    image_bytes: int = 0  # image payloads, held as image tokens and not as text
    wire_bytes: int = 0  # the body as it is sent: the hard bound is never below it
    sent: Counted | None = None  # what a converting adapter sends
    safety: int = 25  # the margin `input_counts` adds, which `add_opaque` needs per text
    opaque_tokens: int = 0  # history fields, each at its bytes or margined count (ADR-0061)
    opaque_bytes: int = 0

    def add_opaque(self, text: str) -> None:
        """A text the provider may bill above what it shows (thinking and its signatures): held
        at the larger of its UTF-8 bytes and its margined count, each text apart (M-42)."""
        size = utf8_bound(text)
        self.opaque_bytes += size
        self.opaque_tokens += max(size, _margined(self.plain.counter.text(text), self.safety))


def _overhead(acc: Input) -> int:
    tools = TOOLS_OVERHEAD_TOKENS + TOOL_OVERHEAD_TOKENS * acc.tools if acc.tools else 0
    schema = STRUCTURED_OUTPUT_OVERHEAD_TOKENS if acc.structured_output else 0
    return REQUEST_OVERHEAD_TOKENS + MESSAGE_OVERHEAD_TOKENS * acc.messages + tools + schema


def new_input(counter: Counter, safety: int = 25) -> Input:
    """One counter for both bodies: they share most texts, and each is counted once."""
    return Input(Text(counter), Text(counter), safety=safety)


def input_counts(acc: Input, safety: int, per_image: int) -> tuple[int, int]:
    """The input estimate and its hard bound (see `Estimate`).

    The bound is a ceiling no tokenizer can exceed: one token per UTF-8 byte of the text (M-14),
    and never below the bytes of the body as it is sent, images aside (M-42).
    """
    sent = acc.sent if acc.sent is not None else Counted(acc.plain, acc.structured)
    text = max(acc.plain.tokens, sent.plain.tokens)
    text += max(acc.structured.tokens, sent.structured.tokens) + _overhead(acc)
    bound = max(acc.plain.bound, sent.plain.bound)
    bound += max(acc.structured.bound, sent.structured.bound) + _overhead(acc)
    image_bytes = acc.image_bytes if acc.sent is None else sent.image_bytes
    bound = max(bound + acc.fixed_tokens + acc.opaque_bytes, acc.wire_bytes - image_bytes)
    images = per_image * max(acc.images, sent.images)
    # Only counted text takes the margin; images and token ids are already worst-case or exact,
    # and opaque texts took theirs one by one.
    tokens = _margined(text, safety) + acc.fixed_tokens + acc.opaque_tokens
    return tokens + images, bound + images


def _margined(tokens: int, safety: int) -> int:
    return -(-tokens * (100 + safety) // 100)
