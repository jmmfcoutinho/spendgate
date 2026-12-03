"""A path with a line break reaches no route, on every app the gateway serves (ADR-0052).

Starlette compiles each route to a regular expression that ends in `$`, and Python's `$` also
matches just before a final newline: `/admin/v1/scopes/X%0A` named scope X and
`/v1/chat/completions%0A` the chat endpoint, under a path that a rule in a proxy in front, written
for the exact path, does not name. A `{name}` parameter also takes a newline anywhere in it. No
route has a CR or LF in it, so a path that holds either, once percent-decoded, is answered as an
unknown path before the router sees it; CR goes with LF because a proxy may end a line at either.
"""

from collections.abc import Callable

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

LINE_BREAKS = frozenset("\r\n")

type Unrouted = Callable[[Request, Exception], Response]


def has_line_break(path: str) -> bool:
    return not LINE_BREAKS.isdisjoint(path)


class LineBreaksUnrouted:
    """ASGI middleware: an HTTP request whose path has a line break gets the app's own 404."""

    def __init__(self, app: ASGIApp, unrouted: Unrouted) -> None:
        self._app, self._unrouted = app, unrouted

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and has_line_break(scope["path"]):
            response = self._unrouted(Request(scope, receive), HTTPException(404))
            await response(scope, receive, send)
            return
        await self._app(scope, receive, send)
