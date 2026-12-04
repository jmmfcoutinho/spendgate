"""One log line per admin request refused as `unauthorized` (401) or `forbidden` (403), bounded.

Anyone who can reach the admin port can send requests without a valid key, so the lines are
bounded: at most `LINES_PER_WINDOW` per fixed window of `WINDOW_MS` for each (status, reason).
The refusals past the bound are counted, and the count is written as one
`admin_refused_suppressed` line by the first refusal of any kind after that window has ended (no
timer). The reasons are a fixed set, so the counters cannot grow with what callers send.

A line names a presented key by its public prefix only, when the token has the shape of a key,
and a key that was let in by its id; never the token. The client is the TCP peer, not a header a
caller writes, so behind a proxy it is the proxy's address.
"""

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from starlette.requests import Request

from spendgate.core.errors import ErrorCode, Refusal
from spendgate.gateway.logs import LOGGER_NAME, log_event
from spendgate.ledger.key_types import AdminScope, KeyKind
from spendgate.ledger.keys import KeyService, parse_key
from spendgate.ledger.port import LedgerError
from spendgate.pipeline.model import Clock

LINES_PER_WINDOW: Final = 10
WINDOW_MS: Final = 60_000
REFUSED_EVENT: Final = "admin_refused"
SUPPRESSED_EVENT: Final = "admin_refused_suppressed"
_BEARER: Final = "bearer "


class Reason(StrEnum):
    MISSING = "missing"  # no bearer token
    MALFORMED = "malformed"  # not shaped like any spendgate key
    NOT_ADMIN_KEY = "not_admin_key"  # shaped like a data-plane key
    REJECTED = "rejected"  # shaped like an admin key: unknown, wrong secret, revoked or expired
    NO_LONGER_ACTIVE = "no_longer_active"  # let in, then revoked or expired before it ran
    MISSING_SCOPE = "missing_scope"  # the key lacks the scope of the operation
    NOT_PERMITTED = "not_permitted"  # the operation's own rule refused the key (ADR-0030)


@dataclass(frozen=True, slots=True)
class Refused:
    status: int
    reason: Reason
    presented_prefix: str | None = None
    key_id: str | None = None
    required_scope: str | None = None


@dataclass(slots=True)
class _Window:
    start: int
    written: int = 0
    suppressed: int = 0


def bearer_token(request: Request) -> str:
    """The token of an `Authorization: Bearer` header, or "" when there is none."""
    header = request.headers.get("authorization", "")
    return header[len(_BEARER) :].strip() if header.lower().startswith(_BEARER) else ""


def _unauthorized(raw: str) -> Refused:
    if not raw:
        return Refused(401, Reason.MISSING)
    parsed = parse_key(raw)
    if parsed is None:
        return Refused(401, Reason.MALFORMED)
    reason = Reason.REJECTED if parsed.kind is KeyKind.ADMIN else Reason.NOT_ADMIN_KEY
    return Refused(401, reason, presented_prefix=parsed.prefix)


_INSIDE: Final = {
    ErrorCode.UNAUTHORIZED: Reason.NO_LONGER_ACTIVE,
    ErrorCode.FORBIDDEN: Reason.NOT_PERMITTED,
}


async def _key_id(keys: KeyService, raw: str, now: int) -> str | None:
    """The id of the admin key `raw`; None if it cannot be read now (the line is written anyway)."""
    try:
        found = await keys.identify_admin(raw, now)
    except LedgerError:
        return None
    return None if isinstance(found, Refusal) else found.key_id


class RefusalLog:
    """The bounded writer of `admin_refused` lines; one per admin app, single event loop."""

    def __init__(
        self,
        now: Clock,
        logger: logging.Logger | None = None,
        *,
        lines: int = LINES_PER_WINDOW,
        window_ms: int = WINDOW_MS,
    ) -> None:
        self._now, self._lines, self._window_ms = now, lines, window_ms
        self._logger = logger or logging.getLogger(LOGGER_NAME)
        self._windows: dict[tuple[int, Reason], _Window] = {}

    async def at_the_door(
        self,
        keys: KeyService,
        request: Request,
        where: tuple[str, str, AdminScope],
        refusal: Refusal,
    ) -> None:
        """A refusal by the key check; `where` is (route template, request id, scope needed)."""
        route, request_id, scope = where
        raw = bearer_token(request)
        if refusal.code is ErrorCode.UNAUTHORIZED:
            self.write(request, route, request_id, _unauthorized(raw))
        elif refusal.code is ErrorCode.FORBIDDEN and self._admit(403, Reason.MISSING_SCOPE):
            key_id = await _key_id(keys, raw, self._now())  # only for a line that is written
            refused = Refused(403, Reason.MISSING_SCOPE, key_id=key_id, required_scope=scope.value)
            self._emit(request, route, request_id, refused)

    def inside(
        self, request: Request, route: str, request_id: str, refusal: Refusal, key_id: str
    ) -> None:
        """A refusal after the key check let the request in: its key, re-checked, or a rule."""
        reason = _INSIDE.get(refusal.code)
        if reason is not None:
            status = 401 if reason is Reason.NO_LONGER_ACTIVE else 403
            self.write(request, route, request_id, Refused(status, reason, key_id=key_id))

    def _admit(self, status: int, reason: Reason) -> bool:
        """Count one refusal of this kind: True if its line is within the bound."""
        now = self._now()
        self._close_ended(now)
        window = self._windows.setdefault((status, reason), _Window(now))
        if window.written >= self._lines:
            window.suppressed += 1
            return False
        window.written += 1
        return True

    def write(self, request: Request, route: str, request_id: str, refused: Refused) -> None:
        if self._admit(refused.status, refused.reason):
            self._emit(request, route, request_id, refused)

    def _emit(self, request: Request, route: str, request_id: str, refused: Refused) -> None:
        fields = {
            "request_id": request_id,
            "http_status": refused.status,
            "reason": refused.reason.value,
            "method": request.method,
            "route": route,
            "client": request.client.host if request.client is not None else None,
            "presented_prefix": refused.presented_prefix,
            "key_id": refused.key_id,
            "required_scope": refused.required_scope,
        }
        present = {name: value for name, value in fields.items() if value is not None}
        log_event(self._logger, REFUSED_EVENT, logging.WARNING, **present)

    def _close_ended(self, now: int) -> None:
        """Drop every window that has ended (or that a clock set back left in the future),
        writing the count of what each left out."""
        for (status, reason), window in list(self._windows.items()):
            if window.start <= now < window.start + self._window_ms:
                continue
            del self._windows[status, reason]
            if window.suppressed:
                log_event(
                    self._logger,
                    SUPPRESSED_EVENT,
                    logging.WARNING,
                    http_status=status,
                    reason=reason.value,
                    suppressed=window.suppressed,
                )
