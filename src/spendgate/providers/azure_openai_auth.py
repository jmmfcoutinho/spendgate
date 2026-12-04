"""Entra ID bearer tokens for the Azure adapters: a cached, injectable token source.

`azure-identity` is an optional extra, so it is imported only when no credential object was
injected, and only here. A fetch is a blocking network call to Entra (typically 100 ms to a few
seconds), so an adapter's async `prepare` makes it in a worker thread (`providers.refresh`) and
`translate` only reads the cache: with no usable token there it raises (nothing is sent), and
never fetches on the event loop. The cache makes fetches rare: about one per token lifetime.

A token leaves the cache only when a newer one takes its place or when it expires, never because
of an error answer: another call may be about to send it (ADR-0038).
"""

import threading
import time
from collections.abc import Callable
from functools import partial
from typing import Protocol

from spendgate.providers.refresh import PAUSE_SECONDS, Refreshes

# Refresh this long before expiry so a request never leaves with a token about to lapse. A token
# issued with less than twice this much life is refreshed half way through it instead, so a
# short-lived token is reused for a while rather than fetched again on every call.
REFRESH_MARGIN_SECONDS = 300
# The scope Microsoft documents for Azure OpenAI; `ai.azure.com` is its newer alias for the v1 path.
CLASSIC_SCOPE = "https://cognitiveservices.azure.com/.default"
V1_SCOPE = "https://ai.azure.com/.default"


class AccessToken(Protocol):
    """The shape of `azure.core.credentials.AccessToken`; tests pass a plain fake."""

    @property
    def token(self) -> str: ...

    @property
    def expires_on(self) -> int: ...  # Unix seconds


class TokenCredential(Protocol):
    def get_token(self, *scopes: str) -> AccessToken: ...


class ExpiredTokenError(ValueError):
    """The credential handed out a token whose expiry is not in the future (clock skew, a broken
    identity endpoint). It is refused and nothing is cached: the call fails closed and the next
    one asks again. The class name is what the internal-error log shows."""


class TokenNotReadyError(RuntimeError):
    """`translate` found no unexpired token: only `prepare` fetches one, off the event loop."""


def default_credential() -> TokenCredential:
    """`DefaultAzureCredential` (env, workload identity, managed identity, developer login)."""
    try:
        from azure.identity import DefaultAzureCredential  # noqa: PLC0415 - optional extra
    except ImportError as missing:  # pragma: no cover - the extra is installed in CI
        raise RuntimeError(
            "Entra ID auth needs the optional extra: pip install 'spendgate[azure]'"
        ) from missing
    return DefaultAzureCredential()


class EntraTokens:
    """Bearer tokens per scope, cached until shortly before they expire.

    azure-identity keeps a token cache of its own inside each credential object, so asking the
    same object again after a rejection returns the rejected token. A replacement therefore asks a
    new credential object (`make`). An injected `credential` cannot be made again: a replacement
    then asks that object once more.

    No lock is ever held across `get_token`: a slow fetch for one scope must not make a reader of
    another scope wait (a reader on the event loop would stall it).
    """

    def __init__(
        self,
        credential: TokenCredential | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._given = credential
        self._credential = credential  # else created on first use: a key-only setup never needs it
        self._clock = clock
        self._refreshes = Refreshes(clock)
        self._write = threading.Lock()  # a refresh and a replacement store from their own threads
        # scope -> (token, expires_on, refresh_at); never printed
        self._cache: dict[str, tuple[str, float, float]] = {}

    async def prepare(self, scope: str) -> None:
        """Fetch a token in a worker thread when none is cached outside the margin."""
        await self._refreshes.ensure(
            scope,
            lambda: not self.fresh(scope),
            lambda: self.fetch(scope),
            lambda: self.cached(scope) is not None,
        )

    def rejected(self) -> None:
        """The provider rejected a token (a 401; for Azure Speech also a 403; which token it does
        not say): replace what is held, in the background and at a bounded rate. Every token stays
        usable meanwhile."""
        for scope in list(self._cache):
            self._refreshes.replace(scope, partial(self.fetch, scope, replace=True))

    def cached(self, scope: str) -> str | None:
        """The cached token for `scope` while it has not expired; a lookup that never blocks."""
        entry = self._cache.get(scope)
        return entry[0] if entry is not None and entry[1] > self._clock() else None

    def ready(self, scope: str) -> str:
        """What `prepare` readied; raises (fail closed, nothing sent) rather than fetch inline."""
        token = self.cached(scope)
        if token is None:
            raise TokenNotReadyError("no Entra token is ready; prepare fetches one")
        return token

    def fresh(self, scope: str) -> bool:
        """A cached token for `scope` not yet due for refresh (a lookup: never blocks)."""
        entry = self._cache.get(scope)
        return entry is not None and self._clock() < entry[2]

    def fetch(self, scope: str, *, replace: bool = False) -> None:
        """Cache a new token for `scope` from Entra (blocking: run it in a worker thread); with
        `replace`, from a new credential object, which takes over once it has given a token."""
        before = self._cache.get(scope)
        credential = self._made() if replace else self._current()
        fetched = credential.get_token(scope)
        now = self._clock()
        if not fetched.token:
            raise ValueError("the Entra credential returned an empty token")
        life = fetched.expires_on - now
        # Treated as no token at all. A replacement must also outlive the pause before the next
        # one: what it would take the place of may be good for hours.
        if life <= (PAUSE_SECONDS if replace else 0):
            raise ExpiredTokenError("the Entra credential returned an expired token")
        margin = min(REFRESH_MARGIN_SECONDS, life / 2)
        with self._write:
            # A replacement landed while this refresh asked the credential it replaced.
            overtaken = self._cache.get(scope) is not before and self.cached(scope) is not None
            if not replace and overtaken:
                return
            if replace:
                self._credential = credential
            self._cache[scope] = (fetched.token, fetched.expires_on, fetched.expires_on - margin)

    def _made(self) -> TokenCredential:
        return default_credential() if self._given is None else self._given

    def _current(self) -> TokenCredential:
        with self._write:
            if self._credential is None:
                self._credential = self._made()
            return self._credential

    def __repr__(self) -> str:  # tokens live only in `_cache`; never print it
        return "EntraTokens()"
