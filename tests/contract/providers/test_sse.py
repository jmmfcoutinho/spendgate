"""The shared SSE codec: incremental parsing, limits, serialisation round trip."""

import re

import pytest

from spendgate.core.cost import Usage
from spendgate.core.outcomes import Least
from spendgate.providers import sse
from spendgate.providers.port import SseEvent, SseLimits, StreamBroken, StreamLimitExceeded
from spendgate.providers.sse import SseParser, SseRelay, StreamMeter, asked_for_usage, serialise


def parse(raw: bytes) -> list[SseEvent]:
    parser = SseParser()
    return [*parser.feed(raw), *parser.close()]


def test_events_round_trip_through_serialise_and_parse() -> None:
    events = [
        SseEvent(None, "[DONE]"),
        SseEvent("message_start", '{"a":1}'),
        SseEvent(None, "a\nb"),
    ]
    assert parse(b"".join(serialise(e) for e in events)) == events


def test_every_byte_split_gives_the_same_events() -> None:
    raw = b"event: x\r\ndata: one\r\n\r\n: keep-alive\r\ndata: two\ndata: lines\n\ndata:three\r\r"
    expected = parse(raw)
    assert expected == [
        SseEvent("x", "one"),
        SseEvent(None, "two\nlines"),
        SseEvent(None, "three"),
    ]
    for size in (1, 2, 3, 5):
        parser = SseParser()
        got = [e for i in range(0, len(raw), size) for e in parser.feed(raw[i : i + size])]
        assert [*got, *parser.close()] == expected


def test_comments_other_fields_and_data_less_events_are_dropped() -> None:
    assert parse(b": hi\nid: 4\nretry: 5\n\nevent: only-a-name\n\n") == []


@pytest.mark.parametrize(
    ("limits", "raw"),
    [
        (SseLimits(max_line_bytes=8), b"data: 123456789\n\n"),
        (SseLimits(max_line_bytes=8), b"data: 1234567"),  # a partial line already too long
        (SseLimits(max_event_bytes=20), b"data: 1234567\ndata: 1234567\ndata: 1234567\n\n"),
        (SseLimits(max_events=1), b"data: 1\n\ndata: 2\n\n"),
        (SseLimits(max_stream_bytes=10), b"data: 12345\n\ndata: 6\n\n"),
    ],
    ids=["line", "partial-line", "event", "events", "stream"],
)
def test_each_limit_raises_stream_limit_exceeded(limits: SseLimits, raw: bytes) -> None:
    with pytest.raises(StreamLimitExceeded):
        SseParser(limits).feed(raw)


def test_a_half_event_or_bad_utf8_is_a_broken_stream() -> None:
    parser = SseParser()
    parser.feed(b"data: {")
    with pytest.raises(StreamBroken):
        parser.close()
    with pytest.raises(StreamBroken):
        SseParser().feed(b"data: \xff\n\n")


def test_the_meter_counts_bytes_and_events() -> None:
    meter = StreamMeter(SseLimits(max_events=1, max_stream_bytes=4))
    meter.add_bytes(4)
    meter.add_event()
    with pytest.raises(StreamLimitExceeded):
        meter.add_bytes(1)
    with pytest.raises(StreamLimitExceeded):
        meter.add_event()


def test_asked_for_usage_reads_only_an_explicit_true() -> None:
    assert asked_for_usage({"stream_options": {"include_usage": True}})
    assert not asked_for_usage({"stream_options": {"include_usage": False}})
    assert not asked_for_usage({})


class _Last:
    def __init__(self) -> None:
        self.seen: list[SseEvent] = []
        self.failed = False
        self.doubtful = False

    def feed(self, event: SseEvent) -> None:
        self.seen.append(event)

    def result(self) -> Usage | None:
        return Usage(input_tokens=len(self.seen))


def test_the_relay_reads_every_event_but_hides_what_it_is_told_to() -> None:
    reader = _Last()
    relay = SseRelay(reader, SseLimits(), lambda e: e.data == "secret")
    out = relay.feed(b"data: a\n\ndata: secret\n\n") + relay.close()
    assert out == b"data: a\n\n"
    assert len(reader.seen) == 2 and relay.usage() == Usage(input_tokens=2)
    assert relay.least() is Least.NOTHING
    reader.doubtful = True
    assert relay.least() is Least.HOLD


def test_an_unfinished_event_and_its_next_line_share_the_event_limit() -> None:
    """Together they are what a stream holds: apart, they could be twice the event limit."""
    parser = SseParser(SseLimits(max_line_bytes=20, max_event_bytes=20))
    assert parser.feed(b"data: 12345\n") == []
    with pytest.raises(StreamLimitExceeded):
        parser.feed(b"data: 123456789")


class _Searched:
    """The parser's line-end pattern, counting the bytes it is asked to look at."""

    def __init__(self) -> None:
        self.real, self.looked_at = sse._LINE_END, 0

    def search(self, buf: bytearray, pos: int = 0) -> re.Match[bytes] | None:
        match = self.real.search(buf, pos)
        self.looked_at += (match.end() if match else len(buf)) - pos
        return match


def test_a_long_line_in_many_chunks_is_searched_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Searching the whole buffer again at every chunk would make a long line quadratic."""
    counted = _Searched()
    monkeypatch.setattr(sse, "_LINE_END", counted)
    parser = SseParser()
    wire = b"data: " + b"x" * 5_000 + b"\r\n\r\n"  # split between CR and LF as well
    events = [e for i in range(len(wire)) for e in parser.feed(wire[i : i + 1])]
    assert events == [SseEvent(None, "x" * 5_000)]
    assert counted.looked_at <= 2 * len(wire)


def test_an_event_of_one_line_up_to_the_default_limit_parses_whatever_its_size() -> None:
    data = "y" * (1024 * 1024 - 7)
    assert parse(f"data: {data}\n\n".encode()) == [SseEvent(None, data)]
    with pytest.raises(StreamLimitExceeded):
        parse(f"data: {data}y\n\n".encode())


def test_data_lines_keep_their_empty_values_and_their_order() -> None:
    assert parse(b"data\ndata:\ndata: a\n\n") == [SseEvent(None, "\n\na")]
    assert parse(b"event\ndata:\n\n") == [SseEvent("", "")]


def test_only_one_leading_space_of_a_value_is_removed() -> None:
    assert parse(b"event:  e\ndata:  two spaces\n\n") == [SseEvent(" e", " two spaces")]


def test_a_stream_cut_between_its_data_line_and_the_blank_line_is_broken() -> None:
    parser = SseParser()
    assert parser.feed(b"data: whole\n") == []
    with pytest.raises(StreamBroken):
        parser.close()


@pytest.mark.parametrize("size", [1, 2, 7, 1_000])
def test_a_line_that_is_both_too_long_and_not_utf8_is_too_long_whatever_the_chunking(
    size: int,
) -> None:
    """The limit is the caller's doing and the bytes the provider's: one must not become the other
    with the way the bytes arrive."""
    parser, wire = SseParser(SseLimits(max_event_bytes=20)), b"data: \xff" + b"x" * 40 + b"\n\n"
    with pytest.raises(StreamLimitExceeded):
        for i in range(0, len(wire), size):
            parser.feed(wire[i : i + size])


@pytest.mark.parametrize("size", [1, 3, 10, 1_000])
def test_a_fault_before_the_stream_limit_is_that_fault_whatever_the_chunking(size: int) -> None:
    parser, wire = SseParser(SseLimits(max_stream_bytes=40)), b"data: \xff\n\n" + b": x\n" * 40
    with pytest.raises(StreamBroken) as raised:
        for i in range(0, len(wire), size):
            parser.feed(wire[i : i + size])
    assert not isinstance(raised.value, StreamLimitExceeded)


@pytest.mark.parametrize("size", [1, 3, 10, 1_000])
def test_a_stream_may_fill_its_limit_and_not_pass_it(size: int) -> None:
    wire = b"data: abcd\n\n" * 4
    limits = SseLimits(max_stream_bytes=len(wire))
    parser = SseParser(limits)
    events = [e for i in range(0, len(wire), size) for e in parser.feed(wire[i : i + size])]
    assert events == [SseEvent(None, "abcd")] * 4
    with pytest.raises(StreamLimitExceeded):
        parser.feed(b"\n")


@pytest.mark.parametrize("size", [1, 3, 10, 1_000])
def test_a_fault_after_the_stream_limit_is_never_reached_whatever_the_chunking(size: int) -> None:
    parser, wire = SseParser(SseLimits(max_stream_bytes=40)), b": x\n" * 12 + b"data: \xff\n\n"
    with pytest.raises(StreamLimitExceeded):
        for i in range(0, len(wire), size):
            parser.feed(wire[i : i + size])
