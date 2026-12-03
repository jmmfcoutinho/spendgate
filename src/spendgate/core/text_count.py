"""Adding up text as it is found: tokens, and the bytes of its widest rendering. Pure.

Nothing found is kept, only counted: a request's texts, and its JSON written out twice (what the
client wrote, what is sent), would otherwise all be alive at once.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Final

from spendgate.core.heuristic import Memo, heuristic_tokens, utf8_bound
from spendgate.core.json_bytes import ascii_json, pieces

type Tokenizer = Callable[[str], int]

# JSON is remembered only when short, because its text belongs to nobody else.
_SHORT_JSON: Final = 512
# Deeper JSON is refused: no real schema nests this far, and indentation makes depth cost space.
MAX_DEPTH: Final = 100
_INDENT: Final = 2


class TooDeep(ValueError):
    """JSON nested more than the levels allowed."""


@dataclass(slots=True)
class Counter:
    """Tokens of texts, by the injected tokenizer or the heuristic, each repeat counted once."""

    tokenizer: Tokenizer | None = None
    _texts: Memo = field(default_factory=Memo)
    _words: Memo = field(default_factory=Memo)

    def text(self, text: str, owned: int = 0) -> int:
        cost = self._texts.get(text)
        if cost is None:
            cost = self._count(text)
            self._texts.seen(len(text))
            self._texts.put(text, cost, owned)
        return cost

    def json(self, ascii_text: str) -> int:
        """Of the text an ASCII-escaped JSON stands for; a lone surrogate stays its escape."""
        if len(ascii_text) <= _SHORT_JSON:
            return self.text("".join(pieces(ascii_text)), len(ascii_text))
        return sum(map(self._count, pieces(ascii_text)))

    def _count(self, text: str) -> int:
        if self.tokenizer is not None:
            try:
                counted = self.tokenizer(text)
            except Exception:  # a tokenizer may refuse text (tiktoken: "<|endoftext|>"): stay safe
                return heuristic_tokens(text, self._words)
            if isinstance(counted, int) and not isinstance(counted, bool) and counted >= 0:
                return counted
        return heuristic_tokens(text, self._words)


@dataclass(slots=True)
class Text:
    """What some texts and JSON values add up to."""

    counter: Counter
    tokens: int = 0
    bound: int = 0  # UTF-8 bytes of the texts; of JSON, the bytes of its widest rendering

    def add(self, text: str) -> None:
        self.tokens += self.counter.text(text)
        self.bound += utf8_bound(text)

    def add_json(self, value: object, max_depth: int = MAX_DEPTH) -> None:
        """Compact in the tokens; indented by 2 and ASCII-escaped in the bound.

        The indented size is computed, never built: built, it costs `depth` times the body, so a
        small deep body makes gigabytes. Raises `ValueError` (too deep, or not JSON) or
        `TypeError` (not JSON).
        """
        padding = indentation(value, max_depth)  # first: it bounds how far `dumps` recurses
        text = ascii_json(value)
        self.tokens += self.counter.json(text)
        self.bound += len(text) + padding


def indentation(value: object, max_depth: int = MAX_DEPTH) -> int:
    """Bytes `indent=2` adds to compact JSON: one line per item, spaces by depth.

    Raises `TooDeep` for more than `max_depth` levels, an empty innermost one included.
    """
    total = 0
    stack: list[Iterator[object]] = [iter((value,))]
    while stack:
        for node in stack[-1]:
            if not isinstance(node, dict | list | tuple):
                continue
            depth = len(stack) - 1
            if depth >= max_depth:
                raise TooDeep("JSON is nested too deeply")
            if node:  # a newline per item and one before the closing bracket; ": " for ":"
                total += len(node) * (1 + _INDENT * (depth + 1)) + 1 + _INDENT * depth
                total += len(node) if isinstance(node, dict) else 0
                stack.append(iter(node.values() if isinstance(node, dict) else node))
                break
        else:
            stack.pop()
    return total
