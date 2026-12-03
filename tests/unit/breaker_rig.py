"""Attempts driven by hand: the real `Forwarder`, `Router` and breaker, over scripted collaborators.

No event loop, socket or sleep: every await of a collaborator (the adapter's `prepare`, the send, a
body read, a wait for a cooling deployment) suspends once, and the test decides whether to resume
the call, to raise something into it, to close it (the loop died) or to leave it there. So a call
can be stopped at any point, and calls can be interleaved in any order on the injected clock.
"""

import asyncio
import contextlib
import inspect
import json
from collections.abc import AsyncIterator, Callable, Coroutine, Generator
from dataclasses import dataclass, replace

import httpx

from spendgate.config import Settings
from spendgate.core.cost import Usage
from spendgate.core.money import Money
from spendgate.core.outcomes import DEFAULT_FREE_STATUSES
from spendgate.pipeline.candidates import Router
from spendgate.pipeline.forward_results import Answered, Failed, Job
from spendgate.pipeline.model import AttemptEvent, NoopObserver
from spendgate.pipeline.routing import Forwarder
from spendgate.pipeline.settle import Book, Pricing
from spendgate.pipeline.streaming import Live
from spendgate.pipeline.waiting import Waiting
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.port import (
    CleanRequest,
    Deployment,
    SseLimits,
    StreamRelay,
    UpstreamError,
    UpstreamRequest,
    UpstreamResponse,
)
from tests.conftest import FakeClock
from tests.integration.harness import NOW_MS
from tests.unit.test_streaming_leases import FACTS

type Result = Answered | Failed | Live
type Run = Coroutine[object, None, Result]
COOLDOWN_MS = 5_000
TRIPS = 5
GOOD_BODY = json.dumps(
    {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
).encode()


class Suspend:
    def __await__(self) -> Generator[object]:
        yield self


@dataclass(frozen=True, slots=True)
class Script:
    """What one attempt meets. The default is a healthy buffered 200."""

    stream: bool = False
    status: int = 200
    headers: tuple[tuple[str, str], ...] = ()
    body: tuple[bytes, ...] = (GOOD_BODY,)
    send: BaseException | None = None  # the send raises
    read: BaseException | None = None  # the body read raises, after `body`
    at: str = ""  # the adapter step that raises `raises`: prepare, translate, usage, ...
    raises: BaseException | None = None
    unbuildable: bool = False  # a request httpx itself refuses to build


FAILING = Script(status=500, body=(b"{}",))


class Upstream(OpenAIProvider):
    """The OpenAI adapter, raising where the running script says so."""

    def __init__(self) -> None:
        super().__init__()
        self.script = Script()
        self.tripwire: Callable[[], None] = lambda: None  # called in every collaborator

    def _step(self, name: str) -> None:
        self.tripwire()
        if self.script.at == name and self.script.raises is not None:
            raise self.script.raises

    async def prepare(self, deployment: Deployment) -> None:
        await Suspend()
        self._step("prepare")

    def translate(self, req: CleanRequest, deployment: Deployment) -> UpstreamRequest:
        self._step("translate")
        up = super().translate(req, deployment)
        if self.script.unbuildable:
            return replace(up, headers={**up.headers, "x-bad": "\N{SNOWMAN}"})
        return up

    def relay(self, req: CleanRequest, limits: SseLimits = SseLimits()) -> StreamRelay:  # noqa: B008
        self._step("relay")
        return super().relay(req, limits)

    def usage(self, req: CleanRequest, response: UpstreamResponse) -> Usage | None:
        self._step("usage")
        return super().usage(req, response)

    def response(self, req: CleanRequest, resp: UpstreamResponse) -> UpstreamResponse:
        self._step("response")
        return super().response(req, resp)

    def error(self, response: UpstreamResponse) -> UpstreamError:
        self._step("error")
        return super().error(response)


class Body(httpx.AsyncByteStream):
    def __init__(self, script: Script, tripwire: Callable[[], None]) -> None:
        self._script, self._tripwire = script, tripwire

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for part in self._script.body:
            await Suspend()
            self._tripwire()
            yield part
        if self._script.read is not None:
            raise self._script.read

    async def aclose(self) -> None:
        await Suspend()
        self._tripwire()


class Rig(NoopObserver):
    """One gateway instance's failover loop, over deployment(s) of one alias."""

    def __init__(self, s: Settings, alias: str = "alpha-b") -> None:
        self.clock, self.provider = FakeClock(NOW_MS), Upstream()
        self.router = Router(s.routes, s.health, lambda low, high: high)
        self.targets = self.router.targets(alias)
        self.catalog_entry = s.catalog.lookup("openai", "gpt-6-luna", NOW_MS)
        self.forwarder = Forwarder(
            self, self.router, s.catalog, self._now, self, 2, sleep=self._sleep,
        )  # fmt: skip
        self.sent = 0

    # --- the collaborators ---------------------------------------------------------------------

    def _now(self) -> int:
        self.provider.tripwire()
        return self.clock.now()

    async def _sleep(self, seconds: float) -> None:
        await Suspend()
        self.clock.advance(ms=int(seconds * 1000))

    async def send(self, request: httpx.Request, *, stream: bool = False) -> httpx.Response:
        script = self.provider.script  # the attempt's own, before another call changes it
        await Suspend()
        self.provider.tripwire()
        self.sent += 1
        if script.send is not None:
            raise script.send
        body = Body(script, self.provider.tripwire)
        return httpx.Response(script.status, headers=list(script.headers), stream=body)

    def on_attempt(self, event: AttemptEvent) -> None:
        self.provider.tripwire()

    # --- driving -------------------------------------------------------------------------------

    def start(self, script: Script | None = None) -> "Call":
        return Call(self, script or Script())

    def run(self, script: Script | None = None) -> Result:
        return self.start(script).finish()

    def serves(self) -> bool:
        """A healthy call made now is served (and tells the breaker so)."""
        return isinstance(self.run(), Answered)

    def refuses(self) -> bool:
        """A call made now is refused, every deployment being out, without contacting anyone."""
        before = self.sent
        result = self.run()
        return isinstance(result, Failed) and result.status == 503 and self.sent == before

    def open_breaker(self) -> None:
        for _ in range(TRIPS * len(self.targets)):
            self.run(FAILING)
        assert self.refuses()


class Call:
    """One client request in the failover loop, resumed one suspension at a time."""

    def __init__(self, rig: Rig, script: Script) -> None:
        self.rig, self.script = rig, script
        self.request = CleanRequest(
            "/v1/chat/completions", "alpha-b",
            {"model": "alpha-b", "messages": [{"role": "user", "content": "hi"}]},
            stream=script.stream, output_ceiling=16,
        )  # fmt: skip
        self.book = Book(Pricing(rig.catalog_entry, 10**9, Money(1_000_000, "USD")), "x/0")
        waiting = Waiting(self.book, FACTS, stream=script.stream)  # nobody stops it
        job = Job("r", self.request, rig.provider, rig.targets, DEFAULT_FREE_STATUSES, "m", waiting)
        self.run: Run = rig.forwarder.run(job, self.book)
        self.result: Result | None = None
        self.done = False

    def step(self, raised: BaseException | None = None) -> bool:
        """Resume to the next suspension (raising `raised` into it); True once it has ended."""
        self.rig.provider.script = self.script
        try:
            if raised is None:
                self.run.send(None)
            else:
                self.run.throw(raised)
        except StopIteration as stop:
            self.result, self.done = stop.value, True
        except BaseException:
            self.done = True
            raise
        return self.done

    def finish(self) -> Result:
        while not self.step():
            pass
        assert self.result is not None
        return self.result

    def stop(self, how: BaseException | None) -> None:
        """End it where it stands: an exception thrown into it, or (None) its coroutine closed."""
        self.done = True
        if how is None:
            while inspect.getcoroutinestate(self.run) != inspect.CORO_CLOSED:
                with contextlib.suppress(RuntimeError):  # it awaited again on its way out
                    self.run.close()
            return
        ends = (StopIteration, asyncio.CancelledError, KeyboardInterrupt, RuntimeError)
        with contextlib.suppress(*ends):
            self.run.throw(how)
            while True:  # an ending that awaits something on its way out
                self.run.send(None)
