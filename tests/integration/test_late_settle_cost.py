"""After a sweep, the reply reports the charge the ledger kept, not the usage (issue 124, M-04).

The owner lost its lease while the provider was answering (no heartbeat reached the ledger), so a
sweeper charged the full hold. The close that follows books nothing more unless the usage is above
the hold. The cost header, a stream's cost comment, the settled event (call log line and spend
metric) and library mode's reply must all say what the ledger says. The sweep runs inside the
provider's answer, through the injected delay: no real time passes.
"""

import io
import json
import logging
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from pathlib import Path

from spendgate.core.money import Money
from spendgate.core.outcomes import Outcome, ReservationState
from spendgate.gateway.logs import configure_json_logging
from spendgate.gateway.metrics import Metrics
from spendgate.gateway.wiring import GatewayObserver
from spendgate.ledger.port import LedgerUnavailable, Settlement
from spendgate.ledger.sqlite import SqliteLedger
from spendgate.local.runtime import Call, Runtime
from spendgate.pipeline import tracing
from tests.conftest import FakeClock
from tests.fakes import FakeUpstream, FakeUsage, Script
from tests.integration.harness import NOW_MS, Stack, async_test, open_stack
from tests.integration.stream_rig import DONE, chat_chunk, chat_usage
from tests.integration.test_close_retry import SettleDown, no_sleep
from tests.integration.test_gateway_streaming import SEEN, gated, open_call, priced
from tests.integration.test_local_support import BODY, CHAT, settings_in

LEASE_MS = 60_000
LATENCY_MS = 100_000  # the provider answers after its call's lease ran out
SLOW = Script(latency_ms=LATENCY_MS)
ABOVE_HOLD = FakeUsage(input_tokens=100_000, output_tokens=100)


@asynccontextmanager
async def swept(
    tmp_path: Path, script: Script = SLOW, kwargs: dict[str, object] | None = None
) -> AsyncIterator[Stack]:
    """A gateway whose calls are swept while the provider answers: its heartbeat never runs."""
    stacks: list[Stack] = []

    async def lose_the_lease(seconds: float) -> None:
        s = stacks[0]
        s.clock.advance(seconds=int(seconds))
        assert len((await s.ledger.sweep_expired(s.clock.now())).expired) == 1

    fake = FakeUpstream(default=script, delay=lose_the_lease)
    async with open_stack(tmp_path, fake=fake, attempts=1, pipeline_kwargs=kwargs) as s:
        stacks.append(s)
        yield s


async def booked(s: Stack, rid: str) -> str:
    """The swept reservation's charge, as the cost header prints it; the budget must agree."""
    res = await s.ledger.get_reservation(rid)
    assert res is not None and res.state is ReservationState.EXPIRED
    assert res.charged_nano is not None
    assert await s.totals() == (res.charged_nano, 0)
    return Money(res.charged_nano, "USD").format()


@async_test
async def test_m04_a_late_reply_reports_the_swept_hold_not_the_usage(tmp_path: Path) -> None:
    async with swept(tmp_path) as s:
        r = await s.chat()
        rid, hold = s.observer.held[0].request_id, s.observer.held[0].hold
        assert r.status_code == 200
        assert r.headers["x-spendgate-cost"] == await booked(s, rid) == hold.format()
        left = Money.from_amount("10", "USD") - hold
        assert r.headers["x-spendgate-budget-remaining"] == left.format()  # the two headers agree
        (row,) = await s.ledger.get_calls(rid)
        assert (row.charged_nano, row.usage_cost_nano) == (hold.nano, priced(s))


@async_test
async def test_m04_a_late_reply_above_the_hold_reports_the_usage(tmp_path: Path) -> None:
    async with swept(tmp_path, Script(latency_ms=LATENCY_MS, usage=ABOVE_HOLD)) as s:
        r = await s.chat()
        rid, hold = s.observer.held[0].request_id, s.observer.held[0].hold
        usage = priced(s, ABOVE_HOLD)
        assert usage > hold.nano
        assert r.headers["x-spendgate-cost"] == await booked(s, rid) == Money(usage, "USD").format()


@async_test
async def test_m04_a_late_provider_error_reports_the_swept_hold_not_zero(tmp_path: Path) -> None:
    """A 4xx without usage settles at 0; after a sweep the hold stays charged."""
    async with swept(tmp_path, Script(status=400, latency_ms=LATENCY_MS)) as s:
        r = await s.chat()
        hold = s.observer.held[0].hold
        assert r.status_code == 400
        cost = await booked(s, s.observer.held[0].request_id)
        assert r.headers["x-spendgate-cost"] == cost == hold.format()


@async_test
async def test_a_release_after_the_sweep_reports_the_swept_hold_not_zero(tmp_path: Path) -> None:
    """A 429 frees the hold, but not one a sweeper already charged: nothing was given back."""
    async with swept(tmp_path, Script(status=429, latency_ms=LATENCY_MS)) as s:
        r = await s.chat("alpha-one")
        hold = s.observer.held[0].hold
        assert r.status_code == 429
        cost = await booked(s, s.observer.held[0].request_id)
        assert r.headers["x-spendgate-cost"] == cost == hold.format()
        (event,) = s.observer.settled
        assert (event.charged, event.released) == (hold, False)


class ReleaseDown(SettleDown):
    """A ledger whose `release` fails: the hold of an unbilled call stays pending."""

    async def release(self, *args: object, **kwargs: object) -> Settlement:
        raise LedgerUnavailable("gone")


class SettleSpans:
    """A tracer that keeps the attributes of each settle span."""

    def __init__(self) -> None:
        self.seen: list[dict[str, tracing.Attribute]] = []

    def parent(self, headers: Mapping[str, str]) -> object:
        return None

    def span(
        self, name: str, parent: object, attributes: Mapping[str, tracing.Attribute]
    ) -> AbstractContextManager[tracing.Span]:
        return self._span(name)

    @contextmanager
    def _span(self, name: str) -> Iterator[tracing.Span]:
        attributes: dict[str, tracing.Attribute] = {}
        yield _Span(attributes)
        if name == tracing.SETTLE:
            self.seen.append(attributes)


class _Span:
    def __init__(self, attributes: dict[str, tracing.Attribute]) -> None:
        self._attributes = attributes

    def set(self, name: str, value: tracing.Attribute) -> None:
        self._attributes[name] = value


@async_test
async def test_the_settle_span_of_a_release_after_the_sweep_says_it_was_not_released(
    tmp_path: Path,
) -> None:
    """The trace tells the same story as the event and the header."""
    tracer = SettleSpans()
    script = Script(status=429, latency_ms=LATENCY_MS)
    async with swept(tmp_path, script, {"tracer": tracer}) as s:
        await s.chat("alpha-one")
        (event,) = s.observer.settled
        (span,) = tracer.seen
        assert (span["spendgate.released"], event.released) == (False, False)


@async_test
async def test_the_settle_span_of_an_unanswered_release_says_the_hold_is_not_booked(
    tmp_path: Path,
) -> None:
    """The ledger took no release: the span says the gateway decided to release (`released`) and
    that nothing is known to be booked (`booked`)."""
    ledger, tracer = ReleaseDown(), SettleSpans()
    kwargs: dict[str, object] = {"sleep": no_sleep, "tracer": tracer}
    script = Script(status=429)
    async with open_stack(
        tmp_path, fake=FakeUpstream(default=script), wrap_ledger=ledger.wrap, attempts=1,
        pipeline_kwargs=kwargs,
    ) as s:  # fmt: skip
        await s.chat("alpha-one")
        (span,) = tracer.seen
        assert (span["spendgate.released"], span["spendgate.booked"]) == (True, False)


@async_test
async def test_m04_a_late_streams_cost_comment_reports_the_swept_hold(tmp_path: Path) -> None:
    """Another gateway's sweeper (its clock ahead of ours) takes the hold between two chunks, and
    the stream ends before the next heartbeat can notice."""
    async with gated(tmp_path) as (s, up):
        call = await open_call(s)
        up.streams[0].put(chat_chunk("Hi"))
        assert await call.chunk() == chat_chunk("Hi")
        assert (await s.ledger.sweep_expired(s.clock.now() + LEASE_MS + 1)).expired
        up.streams[0].put(chat_usage(SEEN) + DONE)
        up.streams[0].end()
        text = (await call.read_all()).decode()
        await call.finish()
        rid, hold = s.observer.held[0].request_id, s.observer.held[0].hold
        assert priced(s) < hold.nano
        assert f": spendgate request_id={rid} cost={hold.format()} " in text
        assert await booked(s, rid) == hold.format()
        (row,) = await s.ledger.get_calls(rid)
        assert (row.outcome, row.usage_cost_nano) == (Outcome.OK, priced(s))


@async_test
async def test_a_stream_the_ledger_did_not_settle_ends_without_a_cost_comment(
    tmp_path: Path,
) -> None:
    """No number is known, so none is shown: the stream still ends normally, with `[DONE]`."""
    ledger = SettleDown()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with gated(tmp_path, wrap_ledger=ledger.wrap, pipeline_kwargs=kwargs) as (s, up):
        call = await open_call(s)
        up.streams[0].put(chat_chunk("Hi") + chat_usage(SEEN) + DONE)
        up.streams[0].end()
        text = (await call.read_all()).decode()
        await call.finish()
        assert ": spendgate" not in text and text.endswith(DONE.decode())
        assert s.pipeline.unsettled() == {s.observer.held[0].request_id}


@async_test
async def test_a_stream_that_cost_nothing_still_carries_its_cost_comment(tmp_path: Path) -> None:
    """Zero is a known charge, not a missing one."""
    async with gated(tmp_path) as (s, up):
        call = await open_call(s)
        nothing = FakeUsage(input_tokens=0, output_tokens=0)
        up.streams[0].put(chat_chunk("Hi") + chat_usage(nothing) + DONE)
        up.streams[0].end()
        text = (await call.read_all()).decode()
        await call.finish()
        rid = s.observer.held[0].request_id
        assert f": spendgate request_id={rid} cost=0.000000000 USD " in text
        assert await s.totals() == (0, 0)


@async_test
async def test_a_close_the_ledger_did_not_answer_reports_the_gateways_decision(
    tmp_path: Path,
) -> None:
    """The event (log line, spend metric) then carries what the gateway decided, the usage here,
    never the hold; the client gets no number at all."""
    ledger = SettleDown()
    kwargs: dict[str, object] = {"sleep": no_sleep}
    async with open_stack(tmp_path, wrap_ledger=ledger.wrap, pipeline_kwargs=kwargs) as s:
        r = await s.chat()
        assert r.status_code == 200 and "x-spendgate-cost" not in r.headers
        (event,) = s.observer.settled
        assert priced(s) < event.hold.nano
        assert (event.charged.nano, event.released) == (priced(s), False)


@async_test
async def test_the_call_log_and_spend_metric_of_a_swept_call_show_the_booked_charge(
    tmp_path: Path,
) -> None:
    metrics, out = Metrics(), io.StringIO()
    observer = GatewayObserver(metrics, configure_json_logging(logging.StreamHandler(out)))
    async with swept(tmp_path, kwargs={"observer": observer}) as s:
        r = await s.chat()
        cost = await booked(s, r.headers["x-spendgate-request-id"])
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        (logged,) = [line["cost"] for line in lines if line["event"] == "call"]
        assert f"{logged} USD" == cost
        spend = [ln for ln in metrics.render().splitlines() if ln.startswith("spendgate_spend_")]
        assert [int(float(ln.rsplit(" ", 1)[1])) for ln in spend] == [(await s.totals())[0]]


@async_test
async def test_library_mode_reports_the_swept_hold_of_a_late_reply(tmp_path: Path) -> None:
    """Every script sweeps the shared file: here a second one takes the first one's hold."""
    clock, path = FakeClock(NOW_MS), tmp_path / "local.db"

    async def lose_the_lease(seconds: float) -> None:
        clock.advance(seconds=int(seconds))
        other = SqliteLedger.open(str(path), currency="USD")
        try:
            assert len((await other.sweep_expired(clock.now())).expired) == 1
        finally:
            other.close()

    client = FakeUpstream(default=SLOW, delay=lose_the_lease).client()
    cap = Money.from_amount("10", "USD")
    runtime = Runtime(settings_in(tmp_path), path, cap, client=client, now_ms=clock.now)
    try:
        raw = json.dumps(BODY).encode()
        call = Call("POST", CHAT, {"content-type": "application/json"}, raw, None)
        reply = await runtime.handle(call)
        rid = reply.headers["X-Spendgate-Request-Id"]
        res = await runtime._ledger.get_reservation(rid)
        assert reply.status == 200 and res is not None and res.charged_nano is not None
        assert res.state is ReservationState.EXPIRED
        assert reply.headers["X-Spendgate-Cost"] == Money(res.charged_nano, "USD").format()
        (row,) = await runtime._ledger.get_calls(rid)
        assert row.usage_cost_nano is not None and row.usage_cost_nano < res.charged_nano
    finally:
        await runtime.aclose()
        await client.aclose()
