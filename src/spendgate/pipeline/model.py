"""Plain data and ports of the request pipeline: endpoints, replies, observer events.

No HTTP framework here. The gateway turns an `Inbound` into a call to `Pipeline` and a `Reply`
back into a Starlette response; library mode can do the same without Starlette.
"""

import contextlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from spendgate.core.cost import Usage
from spendgate.core.errors import ErrorCode, Refusal, Shape
from spendgate.core.estimate import RequestKind
from spendgate.core.money import Money
from spendgate.core.outcomes import Outcome
from spendgate.ledger.key_types import Principal
from spendgate.ledger.port import AttemptRecord
from spendgate.pipeline.faults import InternalEvent
from spendgate.providers.port import Json

type Clock = Callable[[], int]  # epoch milliseconds
type IdGenerator = Callable[[], str]


@dataclass(frozen=True, slots=True)
class Endpoint:
    """One data-plane route: its protocol path, what it prices and which error shape it uses.

    An endpoint that is not `billed` is free at its provider: it never reaches a price, a hold or a
    charge (count_tokens, M-53)."""

    path: str
    kind: RequestKind
    shape: Shape = "openai"
    multipart: bool = False
    billed: bool = True


CHAT = Endpoint("/v1/chat/completions", RequestKind.CHAT)
RESPONSES = Endpoint("/v1/responses", RequestKind.RESPONSES)
EMBEDDINGS = Endpoint("/v1/embeddings", RequestKind.EMBEDDING)
TRANSCRIPTIONS = Endpoint("/v1/audio/transcriptions", RequestKind.TRANSCRIPTION, multipart=True)
SPEECH = Endpoint("/v1/audio/speech", RequestKind.SPEECH)
IMAGE_GENERATIONS = Endpoint("/v1/images/generations", RequestKind.IMAGE)
IMAGE_EDITS = Endpoint("/v1/images/edits", RequestKind.IMAGE, multipart=True)
MESSAGES = Endpoint("/v1/messages", RequestKind.MESSAGES, "anthropic")
COUNT_TOKENS = Endpoint(
    "/v1/messages/count_tokens", RequestKind.MESSAGES, "anthropic", billed=False
)


def models_endpoint(shape: Shape) -> Endpoint:
    """`GET /v1/models` has no priced kind; CHAT is a placeholder that nothing reads."""
    return Endpoint("/v1/models", RequestKind.CHAT, shape)


ENDPOINTS = {
    e.path: e
    for e in (
        CHAT,
        RESPONSES,
        EMBEDDINGS,
        TRANSCRIPTIONS,
        SPEECH,
        IMAGE_GENERATIONS,
        IMAGE_EDITS,
        MESSAGES,
        COUNT_TOKENS,
    )
}


@dataclass(frozen=True, slots=True)
class Inbound:
    """A request after step 1: size-checked and parsed (JSON object, or multipart fields+files)."""

    endpoint: Endpoint
    headers: Mapping[str, str]  # lower-case names
    body: Mapping[str, Json] = field(repr=False)
    files: Mapping[str, bytes] = field(default_factory=dict, repr=False)
    size: int = 0  # bytes the client sent: what the rendered body may not outgrow (M-43)


class ByteStream(Protocol):
    """A live relayed stream. The adapter iterates it and MUST call `aclose()` when it stops
    (done, client gone, error): that is what aborts the upstream call and settles the hold."""

    def __aiter__(self) -> "ByteStream": ...

    async def __anext__(self) -> bytes: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class Reply:
    """What the HTTP adapter sends: a buffered `body`, or a live `stream`."""

    status: int
    headers: Mapping[str, str]
    body: bytes = field(default=b"", repr=False)
    stream: ByteStream | None = field(default=None, repr=False)


class Sender(Protocol):
    """The one HTTP call the pipeline makes; `httpx.AsyncClient` satisfies it."""

    async def send(self, request: httpx.Request, *, stream: bool = False) -> httpx.Response: ...


class KeyVerifier(Protocol):
    """`ledger.keys.KeyService` as the pipeline sees it."""

    async def verify_api(self, raw: str, now: int) -> Principal | Refusal: ...

    async def still_active(self, principal: Principal, now: int) -> bool:
        """Whether the key `principal` was verified from may still be used at `now`.

        A cheap re-check by key id after a slow step (the body upload), not a second
        authentication: no secret is compared and no new principal is made.
        """
        ...


# --- observer ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RefusedEvent:
    request_id: str
    code: ErrorCode
    endpoint: str
    model: str | None = None  # the routed catalog id; None when the body names no routed model
    key_id: str | None = None


@dataclass(frozen=True, slots=True)
class HeldEvent:
    request_id: str
    model: str
    hold: Money


@dataclass(frozen=True, slots=True)
class AttemptEvent:
    request_id: str
    model: str
    provider: str
    deployment: str
    outcome: Outcome
    status: int | None
    not_processed: bool
    latency_ms: int
    cooldown_ms: int | None = None  # set when the attempt put the deployment into cooldown


@dataclass(frozen=True, slots=True)
class SettledEvent:
    request_id: str
    key_id: str
    scope_id: str
    endpoint: str
    model: str
    deployment: str
    outcome: Outcome
    charged: Money  # what the ledger kept; the gateway's decision if it did not answer
    hold: Money
    usage: Usage | None
    latency_ms: int
    # True: a release was decided (every attempt was not_processed) and no sweeper had charged the
    # hold before it, as far as the ledger answered.
    released: bool
    remaining: Money | None = None  # room left in the tightest budget after this settlement
    scope_path: str | None = None
    review_required: bool = False  # C-22: absurd reported usage, booked in full and flagged
    ttft_ms: int | None = None  # streams: request start to the first byte sent to the client
    http_status: int | None = None  # the provider's status on the last attempt; None: no answer
    upstream_ms: int = 0  # summed attempt latencies; latency_ms minus this is gateway overhead
    last: AttemptRecord | None = None  # the last attempt's row: its upstream facts (ADR-0063)


@dataclass(frozen=True, slots=True)
class CountedEvent:
    """A token count sent upstream (M-53): never its body, never a price."""

    request_id: str
    key_id: str
    route: str  # the alias the client named
    deployment: str  # `<alias>/<index>`
    provider: str
    status: int  # what the client was answered
    http_status: int | None  # the upstream's status; None: no answer


@dataclass(frozen=True, slots=True)
class LedgerEvent:
    """One money-path ledger call: `op` is a fixed name (hold, settle, release, renew)."""

    op: str
    ms: int
    ok: bool  # False: it raised, or a hold outran its deadline


class Observer(Protocol):
    """Receives facts, never decisions. Implemented by gateway-side metrics and logs.

    Methods must not raise; the pipeline ignores an observer that does, because money handling
    must never depend on a metrics bug.
    """

    def on_refused(self, event: RefusedEvent) -> None: ...

    def on_held(self, event: HeldEvent) -> None: ...

    def on_attempt(self, event: AttemptEvent) -> None: ...

    def on_settled(self, event: SettledEvent) -> None: ...

    def on_counted(self, event: CountedEvent) -> None: ...

    def on_internal(self, event: InternalEvent) -> None: ...

    def on_ledger(self, event: LedgerEvent) -> None: ...

    def on_heartbeat_failed(self, step: str) -> None: ...


class NoopObserver:
    def on_refused(self, event: RefusedEvent) -> None:
        pass

    def on_held(self, event: HeldEvent) -> None:
        pass

    def on_attempt(self, event: AttemptEvent) -> None:
        pass

    def on_settled(self, event: SettledEvent) -> None:
        pass

    def on_counted(self, event: CountedEvent) -> None:
        pass

    def on_internal(self, event: InternalEvent) -> None:
        pass

    def on_ledger(self, event: LedgerEvent) -> None:
        pass

    def on_heartbeat_failed(self, step: str) -> None:
        pass


def report_ledger(observer: Observer, op: str, started: int, now: int, *, ok: bool) -> None:
    """Time one ledger call for the metrics; an older or failing observer changes nothing."""
    with contextlib.suppress(Exception):
        observer.on_ledger(LedgerEvent(op, max(now - started, 0), ok))


def report_internal(observer: Observer | None, event: InternalEvent) -> None:
    """Hand a redacted trace to the observer; a failing (or older) observer changes nothing."""
    if observer is not None:
        with contextlib.suppress(Exception):
            observer.on_internal(event)
