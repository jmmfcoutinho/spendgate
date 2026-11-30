"""One bounded retry for the price-list downloads (maintainer scripts; the proxy never runs it).

A price list is many pages, and one passing 429 or 5xx used to fail the whole daily watch. Only
answers that can pass on their own are tried again; a page that still fails raises, so a partial
list is never used. The reason names the status and never the URL, which can carry a page token.
"""

import http.client
import ssl
import time
import urllib.error
from collections.abc import Callable

ATTEMPTS = 4
DELAYS = (2.0, 4.0, 8.0)  # seconds before the second, third and fourth attempt
MAX_WAIT = 30.0  # the most a server's Retry-After is honoured for
_PASSING = frozenset({408, 429})
_SERVER_ERROR = 500


class DownloadFailed(Exception):
    """The request failed for good; the message is safe to log."""


def get(read: Callable[[], bytes], *, sleep: Callable[[float], None] = time.sleep) -> bytes:
    """`read()`, tried again after a 408, a 429, a 5xx or a connection error."""
    for attempt in range(ATTEMPTS):
        try:
            return read()
        except (OSError, http.client.HTTPException) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            if attempt + 1 == ATTEMPTS or not _can_pass(exc):
                raise DownloadFailed(_reason(exc)) from None
            sleep(_wait(exc, DELAYS[attempt]))
    raise AssertionError("unreachable: the last attempt returns or raises")


def _can_pass(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _PASSING or exc.code >= _SERVER_ERROR
    cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return not isinstance(cause, ssl.SSLCertVerificationError)


def _reason(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return type(cause).__name__ if isinstance(cause, Exception) else type(exc).__name__


def _wait(exc: Exception, default: float) -> float:
    """The server's Retry-After in whole seconds, capped; a date or anything else is ignored."""
    headers = exc.headers if isinstance(exc, urllib.error.HTTPError) else None
    asked = (headers.get("Retry-After") or "").strip() if headers is not None else ""
    if asked.isascii() and asked.isdigit() and len(asked) <= 9:  # noqa: PLR2004 - far above the cap
        return min(max(float(asked), default), MAX_WAIT)
    return default
