"""One bounded retry for the price-list downloads (maintainer scripts; the proxy never runs it).

A price list is many pages, and one passing 429 or 5xx used to fail the whole daily watch. Only
answers that can pass on their own are tried again; a page that still fails, or that ends before the
length its server announced, raises. The reason names the status and never the URL, which can carry
a page token.
"""

import http.client
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import IO
from urllib.parse import urlsplit

ATTEMPTS = 4
DELAYS = (2.0, 4.0, 8.0)  # seconds before the second, third and fourth attempt
MAX_WAIT = 30.0  # the most a server's Retry-After is honoured for
_PASSING = frozenset({408, 429})
_SERVER_ERROR = 500


class DownloadFailed(Exception):
    """The request failed for good; the message is safe to log."""


class Redirects(urllib.request.HTTPRedirectHandler):
    """A redirect to an address that cannot be read is an answer like any other, not a crash."""

    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
    ) -> object:
        try:
            return super().http_error_302(req, fp, code, msg, headers)
        except ValueError:
            raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp) from None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class SameHost(Redirects):
    """Follows a redirect only over https to the same host: a source speaks for itself only."""

    def redirect_request(  # noqa: PLR0913, PLR0917 - the urllib signature
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if (host := _https_host(newurl)) is None or host != _https_host(req.full_url):
            raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _https_host(url: str) -> str | None:
    """The lower-cased host of an https URL on the default port; None for any other URL."""
    try:
        parts = urlsplit(url)
        default = parts.scheme == "https" and parts.port in (None, 443) and "@" not in parts.netloc
    except ValueError:  # a port or an address that is not one
        return None
    return parts.hostname if default else None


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


def read_whole(response: http.client.HTTPResponse, limit: int) -> bytes:
    """At most `limit` + 1 bytes of the body. `read(n)` returns a body cut short as if it were whole
    when the peer closes early, so what the server announced and did not send is checked here."""
    body: bytes = response.read(limit + 1)
    missing = response.length
    if missing and len(body) <= limit:
        raise http.client.IncompleteRead(body, missing)
    return body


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
