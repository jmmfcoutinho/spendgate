"""M-42: the arithmetic from what was found to tokens and bound, component by component.

Each number here is one a hold is made of: an image, a text, a tool definition, a wire byte. The
larger of the client's and the sent one is held, so neither can lower the other.
"""

import json
import math
import re
import tracemalloc
from collections.abc import Callable
from dataclasses import replace

import pytest

from spendgate.core import heuristic, text_count
from spendgate.core.heuristic import heuristic_tokens, utf8_bound
from spendgate.core.input_count import (
    MESSAGE_OVERHEAD_TOKENS,
    REQUEST_OVERHEAD_TOKENS,
    Input,
    input_counts,
    new_input,
)
from spendgate.core.media import ImageData, inline_image
from spendgate.core.sent import (
    MAX_EXPANSION,
    SENT_SLACK_BYTES,
    Counted,
    Sent,
    check_depth,
    count_sent,
    max_sent_bytes,
)
from spendgate.core.text_count import MAX_DEPTH, Counter, Text, TooDeep, indentation

PIXELS = ImageData("QUJD" * 10)
BASE = REQUEST_OVERHEAD_TOKENS


def text(tokens: int = 0, bound: int = 0) -> Text:
    return Text(Counter(), tokens, bound)


def sent(plain: Text | None = None, structured: Text | None = None, **more: int) -> Counted:
    return Counted(plain or text(), structured or text(), **more)


def given(plain: Text | None = None, structured: Text | None = None, **more: object) -> Input:
    return replace(Input(plain or text(), structured or text()), **more)  # type: ignore[arg-type]


def counts(acc: Input, per_image: int = 1000) -> tuple[int, int]:
    return input_counts(acc, 25, per_image)


def held(tokens: int, overhead: int = BASE) -> int:
    return math.ceil((tokens + overhead) * 1.25)


@pytest.mark.parametrize(("client", "other"), [(90, 40), (40, 90), (90, 0), (0, 90)])
@pytest.mark.parametrize("part", ["plain", "structured"])
def test_m42_the_larger_of_the_client_and_the_sent_text_is_held(
    part: str, client: int, other: int
) -> None:
    acc = given(**{part: text(client, 2 * client)})
    acc.sent = sent(**{part: text(other, 2 * other)})  # type: ignore[arg-type]
    assert counts(acc) == (held(90), 180 + BASE)


def test_m42_plain_and_structured_text_are_compared_apart_and_then_added() -> None:
    acc = given(text(40, 400), text(90, 900), sent=sent(text(90, 900), text(40, 400)))
    assert counts(acc) == (held(180), 1800 + BASE)


@pytest.mark.parametrize(("client", "other"), [(1, 0), (0, 1), (2, 1), (1, 2)])
def test_m42_the_larger_image_count_is_held_in_tokens_and_bound(client: int, other: int) -> None:
    none = counts(given(sent=sent()))
    some = counts(given(images=client, sent=sent(images=other)))
    extra = 1000 * max(client, other)
    assert some == (none[0] + extra, none[1] + extra)


def test_m42_the_bound_is_never_below_the_sent_bytes_and_images_are_not_text() -> None:
    converted = given(wire_bytes=9000, image_bytes=77, sent=sent(image_bytes=4000))
    assert counts(converted)[1] == 5000  # the sent body's own images, not the client's
    assert counts(given(wire_bytes=9000, image_bytes=4000))[1] == 5000
    assert counts(given(wire_bytes=9000, image_bytes=4000, images=2))[1] == 7000
    assert counts(given(wire_bytes=4001, image_bytes=4000))[1] == BASE


def test_m42_messages_fixed_tokens_and_margin_stay_in_the_count() -> None:
    overhead = BASE + 3 * MESSAGE_OVERHEAD_TOKENS
    for acc in (
        given(messages=3, fixed_tokens=70),
        given(messages=3, fixed_tokens=70, sent=sent()),
    ):
        assert counts(acc) == (held(0, overhead) + 70, overhead + 70)


def test_m42_a_client_count_is_never_lowered_by_what_is_sent() -> None:
    base = given(text(40, 400), text(90, 900), messages=2, tools=1, images=1, wire_bytes=10)
    alone = counts(base)
    for other in (sent(), sent(text(1, 1), text(2, 2), image_bytes=9), sent(images=5)):
        both = counts(replace(base, sent=other))
        assert both[0] >= alone[0] and both[1] >= alone[1]


# --- what is found in a converted body ---


class Seen(Text):
    """A `Text` that also remembers what was added to it."""

    def __init__(self, counter: Counter) -> None:
        super().__init__(counter)
        self.found: list[object] = []

    def add(self, text: str) -> None:
        self.found.append(text)
        super().add(text)

    def add_json(self, value: object, max_depth: int = MAX_DEPTH) -> None:
        self.found.append(value)
        super().add_json(value, max_depth)


def sent_of(body: dict[str, object]) -> Counted:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("spendgate.core.sent.Text", Seen)
        fields = (frozenset({"call"}), frozenset({"tools"}))
        return count_sent(Sent(body, lambda: b"{}", *fields), Counter())


def found(part: Text) -> list[object]:
    assert isinstance(part, Seen)
    return part.found


def test_m42_every_leaf_key_and_scalar_of_a_converted_body_is_counted() -> None:
    out = sent_of({"k": ["text", 12.5, True, None, {"inner": "deep"}], "z": {"e": [], "f": {}}})
    expected = ["k", "text", "12.5", "true", "null", "inner", "deep", "z", "e", "f"]
    assert found(out.plain) == expected
    assert out.plain.tokens == sum(heuristic_tokens(t) for t in expected)
    assert out.plain.bound == sum(map(len, expected))
    assert (out.structured.tokens, out.structured.bound) == (0, 0)


@pytest.mark.parametrize(("key", "part"), [("call", "plain"), ("tools", "structured")])
def test_m42_a_json_field_is_counted_whole_with_its_escapes_and_widest_rendering(
    key: str, part: str
) -> None:
    value = {"name": "f", "description": "\n\té", "x": [[1, {"y": "\x7f"}]]}
    out: Text = getattr(sent_of({"deeper": [{key: value}]}), part)
    assert found(out)[-2:] == [key, value]
    compact = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    outside = 0 if part == "structured" else heuristic_tokens("deeper")
    assert out.tokens == heuristic_tokens(compact) + heuristic_tokens(key) + outside
    names = len(key) + (0 if part == "structured" else len("deeper"))
    assert out.bound == len(json.dumps(value, indent=2)) + names


def test_m42_only_an_image_an_adapter_built_is_an_image() -> None:
    out = sent_of({"a": [PIXELS, PIXELS, str(PIXELS)]})
    assert (out.images, out.image_bytes) == (2, 2 * len(PIXELS))
    assert found(out.plain) == ["a", str(PIXELS)]
    image = inline_image(f"data:image/png;base64,{PIXELS}")
    assert image is not None and type(image[1]) is ImageData


def test_m42_a_lone_surrogate_is_six_bytes_in_the_hold_and_in_the_bound() -> None:
    """Up to 0.6.1 it was held at three; it is sent as the six bytes of its escape."""
    assert heuristic_tokens("\ud83d") == utf8_bound("\ud83d") == len("\\ud83d") == 6
    part = text()
    part.add("\ud83d")
    assert (part.tokens, part.bound) == (6, 6)
    part = text()
    part.add_json("\ud83d")
    assert (part.tokens, part.bound) == (heuristic_tokens('"\\ud83d"'), len('"\\ud83d"'))
    assert part.tokens >= 6


def test_m43_the_depth_limit_is_100_and_the_adapters_wrapping_does_not_use_it_up() -> None:
    def deep(levels: int) -> object:
        value: object = 1
        for _ in range(levels):
            value = [value]
        return value

    assert MAX_DEPTH == 100
    indentation(deep(100))
    check_depth(deep(100))
    check_depth([deep(99), [[]]])
    sent_of({"tools": deep(108)})
    empty: object = []
    for _ in range(100):
        empty = {"a": empty}  # 101 levels, the innermost empty
    for too_deep in (
        lambda: indentation(deep(101)),
        lambda: check_depth(empty),
        lambda: check_depth(deep(101)),
        lambda: sent_of({"tools": deep(109)}),
        lambda: text().add_json(deep(101)),
    ):
        with pytest.raises(TooDeep):
            too_deep()


# --- the documented numbers, and repeats counted once ---


def test_m43_the_growth_limit_is_six_times_plus_8_kib() -> None:
    assert (MAX_EXPANSION, SENT_SLACK_BYTES) == (6, 8192)
    assert [max_sent_bytes(n) for n in (0, 1, 1000)] == [8192, 8198, 14192]


def test_m43_a_repeated_text_or_word_is_counted_once_and_costs_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    texts: list[str] = []
    words: list[str] = []
    real_text, real_word = heuristic.heuristic_tokens, heuristic._word_tokens
    expected = [real_text("antidisestablishment9"), real_text("xy"), real_text('{"a":1}')]

    def text_spy(value: str, words: heuristic.Memo | None = None) -> int:
        texts.append(value)
        return real_text(value, words)

    def word_spy(word: str) -> int:
        words.append(word)
        return real_word(word)

    monkeypatch.setattr(text_count, "heuristic_tokens", text_spy)
    monkeypatch.setattr(heuristic, "_word_tokens", word_spy)
    counter = Counter()
    for _ in range(50):
        both = [counter.text("antidisestablishment9"), counter.text("xy"), counter.json('{"a":1}')]
        assert both == expected
    assert texts == ["antidisestablishment9", "xy", '{"a":1}']
    words.clear()
    real_text("same same same " * 100)
    for _ in range(3):  # and across texts of one request
        counter._count("again again")
    assert words == ["same", "again"]


def test_t_dos_07_m43_what_a_memo_keeps_is_bounded_in_entries_and_by_the_text_it_saw() -> None:
    """More than 512 distinct items must fit (a caller has thousands to give); memory must not."""
    memo = heuristic.Memo()
    memo.seen(100 * 1024 * 1024)
    for i in range(5000):
        memo.put(str(i), i, 5)
    assert [memo.get(str(i)) for i in (0, 4095, 4096, 4999)] == [0, 4095, None, None]
    small = heuristic.Memo()
    kept = 0
    for i in range(5000):  # nothing seen: 32 KiB, at 128 bytes an entry and what it owns
        small.put(str(i), i, 128)
        kept += small.get(str(i)) is not None
    assert kept == 32 * 1024 // 256
    small.put("漢", 1, 1)  # and at four bytes a character where the text is not ASCII
    small.seen(255)
    small.put("no more", 1, 128)
    assert small.get("no more") is None
    small.seen(1)
    small.put("one more", 1, 128)
    small.put("no more", 1, 128)
    assert (small.get("one more"), small.get("no more"), small.get("漢")) == (1, None, None)
    wide = heuristic.Memo()
    for i in range(5000):
        wide.put(f"漢{i}", i, 32)
    assert [wide.get(f"漢{i}") for i in (0, 127, 128)] == [0, 127, None]  # 32 KiB, 256 each


def test_t_dos_07_m43_texts_are_remembered_in_proportion_to_the_text_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[str] = []

    def spy(value: str, words: heuristic.Memo | None = None) -> int:
        read.append(value)
        return 1

    monkeypatch.setattr(text_count, "heuristic_tokens", spy)
    counter = Counter()
    texts = [f"{i:04d}" * 50 for i in range(1000)]  # far past what the start of 32 KiB holds
    for value in texts + texts:
        counter.text(value)
    assert read == texts


@pytest.mark.parametrize(
    "unit",
    [
        "abC1",
        "abcD1",
        "aB9c2",
        "Ab",
        "aé",
        "aB9é",
        "A",
        "aB",
        "AAAAb",
        "abcdefghijkL",
        "AbCDe",
        "AAAb",
    ],
)
def test_m42_a_word_taken_apart_a_few_pieces_at_a_time_costs_the_same(unit: str) -> None:
    for size in (4095, 4096, 4097, 8200, 13_001):
        word = (unit * size)[:size]
        whole = sum(map(heuristic._piece_tokens, heuristic._PIECES.findall(word)))
        assert heuristic_tokens(word) == max(whole, -(-len(word) * 3 // 4))


class _Pieces:
    """The pieces of words, and the most handed out at once."""

    def __init__(self, real: re.Pattern[str]) -> None:
        self.real, self.most = real, 0

    def match(self, word: str) -> re.Match[str] | None:
        return self.real.match(word)

    def findall(self, word: str, *span: int) -> list[str]:
        found = self.real.findall(word, *span)
        self.most = max(self.most, len(found))
        return found


@pytest.mark.parametrize("unit", ["aB", "Ab", "aBC", "AAAAb", "abC1", "aé", "abcdefghijklmnoP"])
def test_t_dos_07_m43_a_long_word_is_never_listed_in_pieces_all_at_once(
    unit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A word can be the whole body; changes of case alone also split it into pieces."""
    pieces = _Pieces(heuristic._PIECES)
    monkeypatch.setattr(heuristic, "_PIECES", pieces)
    heuristic_tokens(unit * 50_000)
    assert 0 < pieces.most <= 2 * heuristic._SHORT_WORD


@pytest.mark.parametrize("unit", ["aB", "Ab", "aBC", "AAAAb", "a1"])
def test_t_dos_07_m43_counting_one_long_word_takes_about_its_own_size(unit: str) -> None:
    word = unit * (512 * 1024 // len(unit))  # one byte a character
    tracemalloc.start()
    try:
        heuristic_tokens(word)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak <= 2 * len(word)


@pytest.mark.parametrize("size", [1, 12, 13, 64, 90, 91, 100, 127, 128, 129, 600])
@pytest.mark.parametrize("unit", ["a", "word", "aB1", "é"])
def test_m43_what_is_remembered_is_what_was_counted(unit: str, size: int) -> None:
    value = (unit * size)[:size]
    memo = heuristic.Memo()
    first = heuristic_tokens(value, memo)
    assert memo.get(value) == (first if size <= 128 else None)
    assert heuristic_tokens(value, memo) == first == heuristic_tokens(value)
    counter = Counter()
    once = counter.text(value, len(value))
    assert counter._texts.get(value) == once == counter.text(value) == first


def test_t_dos_07_m43_a_memo_is_told_what_it_would_keep_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owned: dict[str, int] = {}

    def put(self: heuristic.Memo, text: str, cost: int, size: int) -> None:
        owned[text] = size

    monkeypatch.setattr(heuristic.Memo, "put", put)
    counter = Counter()
    counter.json('{"a":"b"}')
    counter.text("client text")
    assert (owned['{"a":"b"}'], owned["client"], owned["client text"]) == (9, 6, 0)


@pytest.mark.parametrize(
    ("word", "tokens"),
    [
        ("getUser", 5),
        ("aB", 2),
        ("iPhone", 5),
        ("Word", 2),
        ("word", 2),
        ("HTTPS", 4),
        ("a1b2", 4),
        ("1234567890123" + "abcdef", 17),
        ("😀漢漢", 9),
        ("11" + "z" * 14, 12),
        ("Жā" + "Ab", 6),
    ],
)
def test_m42_the_count_of_a_word_is_0_6_0s(word: str, tokens: int) -> None:
    """Recorded by running 0.6.0: a capital inside a word splits it, in the first place or not."""
    assert heuristic_tokens(word) == tokens


def test_m42_the_client_and_the_sent_body_share_one_counter() -> None:
    acc = new_input(Counter(len))
    assert acc.plain.counter is acc.structured.counter
    acc.plain.add("four")
    acc.structured.add_json({"a": 1})
    assert (acc.plain.tokens, acc.structured.tokens) == (4, len('{"a":1}'))


def test_m42_a_tokenizer_that_fails_or_answers_nonsense_is_not_believed() -> None:
    def fails(value: str) -> int:
        raise ValueError(value)

    bad: list[Callable[[str], int]] = [fails, lambda _: -1, lambda _: True]
    for tokenizer in bad:
        assert Counter(tokenizer).text("some text") == heuristic_tokens("some text")
