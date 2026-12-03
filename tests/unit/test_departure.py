"""Whether a request may have begun to leave (M-13, M-31): what counts as "not yet", and that
everything else counts as sent. The events are httpcore's; `tests/integration/test_kill_unsent.py`
runs them for real."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from spendgate.core.money import Money
from spendgate.core.outcomes import Outcome
from spendgate.pipeline.departure import DEPARTURE, Departure, ReportingSender
from spendgate.pipeline.settle import Book, Flight, Pricing, decide
from tests.unit.test_pipeline_settle import NOW, catalog

type Event = tuple[str, dict[str, object]]
POST: dict[str, object] = {"request": SimpleNamespace(method=b"POST")}
CONNECT: dict[str, object] = {"request": SimpleNamespace(method=b"CONNECT")}
DIRECT: list[Event] = [
    ("connection.connect_tcp.started", POST),
    ("connection.connect_tcp.complete", {}),
    ("connection.start_tls.started", POST),
    ("connection.start_tls.complete", {}),
]
TUNNEL: list[Event] = [
    ("connection.connect_tcp.started", CONNECT),
    ("connection.connect_tcp.complete", {}),
    ("http11.send_request_headers.started", CONNECT),
    ("http11.send_request_headers.complete", {}),
    ("http11.send_request_body.started", CONNECT),
    ("http11.receive_response_headers.complete", {}),
    ("proxy.start_tls.started", {}),
    ("proxy.start_tls.complete", {}),
]
BEFORE: dict[str, list[Event]] = {
    "nothing": [],
    "direct": DIRECT,
    "tunnel": TUNNEL,
    "socks": [("socks.connect_tcp.started", POST), ("socks.start_tls.complete", {})],
    "http2": [*DIRECT, ("http2.send_connection_init.started", POST)],
    "retry": [("connection.connect_tcp.failed", {}), ("connection.retry.started", POST)],
}


def after(events: list[Event]) -> Departure:
    left = Departure()
    left.sent = False  # what a reporting sender says first

    async def main() -> None:
        for name, info in events:
            await left.trace(name, info)

    asyncio.run(main())
    return left


@pytest.mark.parametrize("way", list(BEFORE))
def test_m13_connecting_and_asking_a_proxy_for_a_tunnel_send_nothing(way: str) -> None:
    assert after(list(BEFORE[way])).sent is False


@pytest.mark.parametrize("way", list(BEFORE))
@pytest.mark.parametrize("version", ["http11", "http2"])
def test_m13_the_request_has_left_as_soon_as_its_headers_start(way: str, version: str) -> None:
    started = (f"{version}.send_request_headers.started", dict(POST))
    assert after([*BEFORE[way], started]).sent is True


@pytest.mark.parametrize(
    "event",
    ["http11.send_request_body.started", "http3.anything.started", "http2.response_closed", ""],
)
def test_m13_an_event_that_is_not_known_to_come_before_the_request_counts_as_the_request(
    event: str,
) -> None:
    assert after([*DIRECT, (event, {})]).sent is True


def test_m13_our_own_headers_end_a_tunnel_whatever_came_between() -> None:
    headers = "http11.send_request_headers.started"
    assert after([(headers, dict(CONNECT))]).sent is False
    assert after([(headers, dict(CONNECT)), (headers, dict(POST))]).sent is True


def test_m13_what_left_stays_left() -> None:
    sent: Event = ("http11.send_request_headers.started", dict(POST))
    assert after([*DIRECT, sent, *TUNNEL]).sent is True


class Inner:
    def __init__(self, fails: bool = False) -> None:
        self.fails, self.seen = fails, [True]

    async def send(self, request: httpx.Request, *, stream: bool = False) -> httpx.Response:
        departure = request.extensions.get(DEPARTURE)
        if isinstance(departure, Departure):
            self.seen = [departure.sent, "trace" in request.extensions]
        if self.fails:
            raise httpx.ReadError("gone")
        return httpx.Response(200)


def request_with(departure: object) -> httpx.Request:
    request = httpx.Request("POST", "https://x.test")
    request.extensions[DEPARTURE] = departure
    return request


def test_m13_a_departure_counts_as_sent_unless_a_sender_that_reports_has_it() -> None:
    inner, left = Inner(), Departure()
    asyncio.run(inner.send(request_with(left), stream=True))
    assert inner.seen == [True, False] and left.sent


@pytest.mark.parametrize("fails", [False, True])
def test_m13_with_a_sender_that_reports_it_has_left_once_the_send_ended(fails: bool) -> None:
    inner, left = Inner(fails), Departure()
    sender = ReportingSender(inner)
    if fails:
        with pytest.raises(httpx.ReadError):
            asyncio.run(sender.send(request_with(left), stream=True))
    else:
        asyncio.run(sender.send(request_with(left), stream=True))
    assert inner.seen == [False, True]
    assert left.sent


def test_a_request_without_a_departure_is_only_passed_on() -> None:
    assert asyncio.run(ReportingSender(Inner()).send(request_with(None))).status_code == 200


HOLD = Money.from_amount("1", "USD")


def book(left: Departure) -> Book:
    entry = catalog().lookup("openai", "gpt-6-luna", NOW)
    flight = Flight(1, "openai", "alpha/0", NOW, None, left)
    return Book(Pricing(entry, 10**9, HOLD), "alpha/0", flight=flight)


@pytest.mark.parametrize(
    "ended", [Outcome.CANCELLED, Outcome.TIMEOUT, Outcome.STREAM_BROKEN, Outcome.INTERNAL_ERROR]
)
def test_m13_an_attempt_of_which_nothing_left_is_no_attempt_whatever_ended_it(
    ended: Outcome,
) -> None:
    left = Departure()
    left.sent = False
    decision = decide(book(left), ended, NOW)
    assert decision.release and decision.charge == Money.zero("USD") and decision.attempts == ()
    left.sent = True
    decision = decide(book(left), ended, NOW)
    assert not decision.release and decision.charge == HOLD


@pytest.mark.parametrize(("status", "free"), [(429, True), (529, True), (429, False), (500, False)])
def test_m13_an_answer_cut_short_is_free_only_when_its_head_was_a_free_status(
    status: int, free: bool
) -> None:
    left = Departure()
    left.answered(status, free=free)
    decision = decide(book(left), Outcome.STREAM_BROKEN, NOW)
    (attempt,) = decision.attempts
    assert (attempt.http_status, attempt.not_processed) == (status, free)
    assert decision.release is free
    assert decision.charge == (Money.zero("USD") if free else HOLD)
    assert attempt.outcome is (Outcome.THROTTLED if free else Outcome.STREAM_BROKEN)
