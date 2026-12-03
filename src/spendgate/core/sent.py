"""What an adapter sends, measured, so a hold is sized on that and not on what the client wrote.

An adapter may re-serialise (`9e15` becomes `9000000000000000.0`), copy (a tool name per tool
result) or wrap what the client sent, and the provider bills what it receives. So the body is
rendered before the hold (`Provider.render`), the estimate counts that rendering (`Sent`), and the
bytes measured here are the bytes sent (M-42, ADR-0049). Pure: no I/O.
"""

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Final

from spendgate.core.heuristic import utf8_bound
from spendgate.core.media import ImageData
from spendgate.core.text_count import MAX_DEPTH, Counter, Text, indentation

# The most an adapter may grow a body, in bytes: the rendered body is at most this many times the
# client's, plus the slack. The worst construction that is accepted stays below it: a float
# (`9e15`, 4 bytes, is sent as 18: 4.5x) and a Gemini tool result naming its function (5.5x).
MAX_EXPANSION: Final = 6
# What the adapter adds whatever the request: forced fields, the model name, multipart headers.
SENT_SLACK_BYTES: Final = 8 * 1024
# The same limit for a value inside the levels an adapter wraps it in (`toolConfig.tools[].toolSpec
# .inputSchema.json`). The client's own JSON is held to `MAX_DEPTH` before it is wrapped: tools and
# formats when the client's body is counted, arguments and results where they are parsed.
_WRAPPED_DEPTH: Final = MAX_DEPTH + 8


def max_sent_bytes(client_bytes: int) -> int:
    """The largest rendered body accepted for a client body of `client_bytes` (M-43)."""
    return MAX_EXPANSION * client_bytes + SENT_SLACK_BYTES


@dataclass(slots=True)
class Sent:
    """One rendered upstream body: what the estimate counts and the bytes the provider gets.

    `json_fields` is None when the adapter keeps the client's shape: its values are the client's
    own. A converting adapter names the keys whose whole value the provider may render as JSON:
    tool calls and results (`json_fields`), tool definitions and output formats (`structured`,
    held apart, against the client's own). Everything else is counted by its leaves, and
    only an `ImageData` string, which no client JSON can contain, counts as an image.

    `characters` is what a provider that bills by characters will count for this body when the
    adapter knows it to be more than the input's length (an ElevenLabs voice with its own rate,
    ADR-0054); 0 leaves the input's length.
    """

    body: Mapping[str, object] = field(repr=False)
    encode: Callable[[], bytes] = field(repr=False)  # the bytes, without the model name
    json_fields: frozenset[str] | None = None
    structured: frozenset[str] = frozenset()
    characters: int = 0
    _wire: bytes | None = field(default=None, repr=False)

    @property
    def wire(self) -> bytes:
        """What `translate` sends but for the model name, which the deployment adds.

        Built on first use, after the body was counted: the two need their own working memory, and
        a request that is refused while it is counted needs no bytes.
        """
        if self._wire is None:
            self._wire = self.encode()
        return self._wire


@dataclass(slots=True)
class Counted:
    """What `count_sent` found in a converted body."""

    plain: Text
    structured: Text
    images: int = 0
    image_bytes: int = 0


def check_depth(value: object) -> None:
    """Raises `ValueError` for JSON nested more than `MAX_DEPTH` levels, before it is wrapped."""
    indentation(value)


def image_bytes(part: Mapping[object, object]) -> int:
    """Bytes of the payload of a client image part: the one string in it not billed as text."""
    inner = part.get("source", part.get("image_url"))  # Anthropic, or the two OpenAI shapes
    data = inner.get("data", inner.get("url")) if isinstance(inner, Mapping) else inner
    return utf8_bound(data) if isinstance(data, str) else 0


def count_sent(sent: Sent, counter: Counter) -> Counted:
    """Everything in a converted body; raises `ValueError` (too deep).

    `structured` values are counted whole, as the JSON a provider may render them to: keys,
    framing, escapes and all, as the walk of the client's body counts them.
    """
    out = Counted(Text(counter), Text(counter))
    json_fields = sent.json_fields or frozenset()
    stack: list[Iterator[object]] = [iter((sent.body,))]
    while stack:  # no recursion: the shape is the adapter's, free-form JSON is `add_json`'s
        for node in stack[-1]:
            if isinstance(node, Mapping):
                stack.append(_fields(node, sent.structured, json_fields, out))
                break
            if isinstance(node, list | tuple):
                stack.append(iter(node))
                break
            _leaf(node, out)
        else:
            stack.pop()
    return out


def _leaf(node: object, out: Counted) -> None:
    if isinstance(node, ImageData):
        out.images += 1
        out.image_bytes += len(node)
    else:
        out.plain.add(node if isinstance(node, str) else json.dumps(node))


def _fields(
    node: Mapping[object, object],
    structured: frozenset[str],
    json_fields: frozenset[str],
    out: Counted,
) -> Iterator[object]:
    """Count the keys and the JSON values of an object; the other values are for the caller."""
    for key, value in node.items():
        into = out.structured if key in structured else out.plain
        into.add(str(key))
        if key in json_fields or key in structured:
            into.add_json(value, _WRAPPED_DEPTH)
        else:
            yield value
