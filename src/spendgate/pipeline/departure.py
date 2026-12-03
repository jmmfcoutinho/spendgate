"""Whether one attempt's request may have begun to leave (M-13, M-31).

An attempt waits for a place in the connection pool, connects and negotiates TLS before a byte of
its request is written. Until then it has cost nothing: a stop, a client that leaves or a deadline
can end it at 0. Only the transport knows when that ends, and only httpx's own says so, through the
events httpcore reports to a request's `trace` extension. So `Departure` starts as "sent", and
`ReportingSender`, which is put only around a client built here, is what can say "not yet".

Fail closed: whatever is not known to come before the request counts as the request.
"""

from collections.abc import Mapping

import httpx

from spendgate.pipeline.model import Sender

DEPARTURE = "spendgate.departure"  # the request extension that carries it to the sender
_CONNECTING = ("connection.", "proxy.", "socks.", "http2.send_connection_init.")


class Departure:
    def __init__(self) -> None:
        self.sent = True  # unless and until a sender that reports says otherwise
        self.status: int | None = None  # of an error answer whose body is still being read
        self.free = False  # and whether that status means the provider did nothing
        self._tunnel = False  # a proxy is being asked to connect: not our request

    def answered(self, status: int, *, free: bool) -> None:
        self.sent, self.status, self.free = True, status, free

    async def trace(self, event: str, info: Mapping[str, object]) -> None:
        if event.startswith(_CONNECTING):
            self._tunnel = self._tunnel and event != "proxy.start_tls.started"
            return
        request = info.get("request")
        if event.endswith(".send_request_headers.started"):
            self._tunnel = getattr(request, "method", None) == b"CONNECT"
        if not self._tunnel:
            self.sent = True


class ReportingSender:
    """Around an `httpx.AsyncClient` with httpx's own transports: marks when each request leaves.

    Never around a client somebody else built: with another transport no event would come, and a
    request that was sent would pass for one that was not.
    """

    def __init__(self, inner: Sender) -> None:
        self._inner = inner

    async def send(self, request: httpx.Request, *, stream: bool = False) -> httpx.Response:
        departure = request.extensions.get(DEPARTURE)
        if not isinstance(departure, Departure):
            return await self._inner.send(request, stream=stream)
        departure.sent = False
        request.extensions["trace"] = departure.trace
        try:
            response = await self._inner.send(request, stream=stream)
        except Exception:  # what kind of failure it was decides whether it left (`classify`)
            departure.sent = True
            raise
        departure.sent = True
        return response
