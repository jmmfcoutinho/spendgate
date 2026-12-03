"""Compact JSON, as UTF-8 bytes or as text to count, without a whole wide string. Pure.

`json.dumps(value, ensure_ascii=False)` is one Python string, and Python stores each character of
a string at the width of its widest one (PEP 393): four bytes each if one is an emoji. So JSON is
written in ASCII, one byte per character, and its escapes are undone a window at a time. A lone
surrogate has no UTF-8 form and keeps its escape (`\\ud83d`), which is valid JSON text.
"""

import codecs
import json
import re
from collections.abc import Iterator
from typing import Final

WINDOW: Final = 4 * 1024  # characters: at four bytes each, and a few copies, about 64 KiB
_ESCAPE: Final = "\\u"
_CONTROL: Final = re.compile("[\x00-\x1f]")
_SURROGATE: Final = re.compile("[\ud800-\udfff]")
_HIGH_AT_END: Final = re.compile("[\ud800-\udbff]\\Z")


def ascii_json(value: object, *, allow_nan: bool = True) -> str:
    """Compact and ASCII-escaped: the longest of the unindented renderings."""
    return json.dumps(value, separators=(",", ":"), allow_nan=allow_nan)


def compact_json(value: object, *, allow_nan: bool = True) -> bytes:
    """Compact UTF-8, what an adapter sends."""
    ascii_text = ascii_json(value, allow_nan=allow_nan)
    if _ESCAPE not in ascii_text:
        return ascii_text.encode("ascii")
    out = bytearray(len(ascii_text))  # UTF-8 is never longer than its escapes: it never grows
    used = 0
    for piece in _unescaped(ascii_text):
        data = piece.encode()
        out[used : used + len(data)] = data
        used += len(data)
    del ascii_text  # one copy fewer alive while the bytes are made
    return bytes(memoryview(out)[:used])


def _unescaped(ascii_text: str) -> Iterator[str]:
    """The JSON text with every escape that has a UTF-8 form undone, window by window."""
    decoder = codecs.getincrementaldecoder("raw_unicode_escape")()  # `\uXXXX` and nothing else
    held = ""  # a high surrogate at the end of a window: its pair may open the next one
    for start in range(0, len(ascii_text), WINDOW):
        last = start + WINDOW >= len(ascii_text)
        text = held + decoder.decode(ascii_text[start : start + WINDOW].encode("ascii"), last)
        held = text[-1:] if not last and _HIGH_AT_END.search(text) else ""
        yield _writable(text[: len(text) - len(held)])


def _writable(text: str) -> str:
    if _CONTROL.search(text):  # JSON writes these only as escapes, so they go back to them
        text = _CONTROL.sub(lambda m: f"\\u{ord(m[0]):04x}", text)
    if _SURROGATE.search(text):  # pairs become one character, a lone one its escape
        joined = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")
        text = joined.encode("utf-8", "backslashreplace").decode()
    return text


def pieces(ascii_text: str) -> Iterator[str]:
    """The unescaped JSON text in pieces whose token counts add up to the whole's.

    A piece ends after a quote or a comma, which are single symbols to the heuristic, or before the
    first of a run of spaces, which no rule reads back past.
    """
    if len(ascii_text) <= WINDOW:
        yield "".join(_unescaped(ascii_text))
        return
    kept: list[str] = []
    for text in _unescaped(ascii_text):
        cut = _last_cut(text)
        if cut:
            yield "".join([*kept, text[:cut]])
            kept = []
        kept.append(text[cut:])
    yield "".join(kept)


def _last_cut(text: str) -> int:
    """Where the last safe piece ends in `text`; 0 when it has no safe end."""
    space = text.rfind(" ")
    while space > 0 and text[space - 1] == " ":
        space -= 1
    return max(text.rfind('"') + 1, text.rfind(",") + 1, space, 0)
