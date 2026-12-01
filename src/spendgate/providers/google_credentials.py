"""Vertex AI credentials (service account or ADC): a cached token per deployment credential.

google-auth is an optional extra, imported only where it is used. A refresh is a blocking network
call, so `prepare` makes it in a worker thread (`providers.refresh`) and `ready` only reads what it
left. A token leaves the cache only when a newer one takes its place (ADR-0038).
"""

import hashlib
import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import Final, Protocol

from spendgate.providers.port import Deployment
from spendgate.providers.refresh import Refreshes

RETIRED_SECONDS: Final = 900  # longer than a call lasts: a key not used since is retired
_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


class Credentials(Protocol):
    @property
    def token(self) -> str | None: ...

    @property
    def project_id(self) -> str | None: ...

    @property
    def valid(self) -> bool: ...

    def refresh(self, request: object) -> None: ...


def service_account(deployment: Deployment) -> Credentials:
    """Service-account JSON from the deployment credential (the gateway holds it, nobody else)."""
    from google.oauth2 import service_account as sa  # noqa: PLC0415 - optional extra, Vertex only

    if not deployment.credential:
        raise ValueError("a Vertex deployment needs service-account credentials")
    info = json.loads(deployment.credential)
    creds: Credentials = sa.Credentials.from_service_account_info(  # type: ignore[no-untyped-call]
        info, scopes=[_SCOPE]
    )
    return creds


class _Token(Protocol):
    """What ADC objects share: a token and its refresh (`project_id` is optional on them)."""

    @property
    def token(self) -> str | None: ...

    @property
    def valid(self) -> bool: ...

    def refresh(self, request: object) -> None: ...


class _Ambient:
    """`google.auth.default()` credentials plus the project it found.

    Only service-account credentials carry a `project_id`; workload identity, the metadata server
    and a developer login do not, so the project `default()` returned is kept beside them.
    """

    def __init__(self, creds: _Token, project: str | None) -> None:
        self._creds = creds
        self._project = project

    @property
    def inner(self) -> _Token:
        return self._creds

    @property
    def token(self) -> str | None:
        return self._creds.token

    @property
    def project_id(self) -> str | None:
        return getattr(self._creds, "project_id", None) or self._project

    @property
    def valid(self) -> bool:
        return self._creds.valid

    @property
    def expiry(self) -> datetime | None:
        return getattr(self._creds, "expiry", None)

    def refresh(self, request: object) -> None:
        self._creds.refresh(request)


def application_default() -> Credentials:
    """Application default credentials (workload identity, metadata server, `gcloud` login).

    `default()` may ask the metadata server for the project, a blocking call; it runs where the
    token refresh does, in `prepare`'s worker thread.
    """
    import google.auth  # noqa: PLC0415 - optional extra, Vertex only

    creds, project = google.auth.default(scopes=[_SCOPE])
    return _Ambient(creds, project)


def digest(deployment: Deployment) -> str:
    if deployment.ambient:
        return "adc"  # one identity per process: every ADC deployment shares its token
    return hashlib.sha256(deployment.credential.encode()).hexdigest()


def _who(creds: Credentials) -> tuple[object, ...]:
    """The identity, as far as google-auth's public attributes tell: its kind and its names."""
    inner = creds.inner if isinstance(creds, _Ambient) else creds
    info = getattr(inner, "info", None)  # an external account's configuration
    audience = info.get("audience") if isinstance(info, dict) else None
    names = ("service_account_email", "account", "client_id")
    return (type(inner), audience, *(getattr(inner, name, None) for name in names))


def _takes_over(made: Credentials, held: Credentials) -> bool:
    """`made` does the job `held` does: as fresh a token, for the same identity and project."""
    same_project = held.project_id in (None, made.project_id)
    return made.valid and same_project and _who(made) == _who(held)


def _sendable(creds: Credentials) -> bool:
    """A token that has not expired. google-auth's `valid` is False minutes before that."""
    expiry = getattr(creds, "expiry", None)  # naive UTC; None never expires
    return bool(creds.token) and (expiry is None or datetime.now(UTC).replace(tzinfo=None) < expiry)


class VertexTokens:
    """google-auth credentials objects per credential, refreshed off the event loop."""

    def __init__(
        self,
        source: Callable[[Deployment], Credentials],
        ambient: Callable[[], Credentials],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._source = source
        self._ambient = ambient
        self._cache: dict[str, Credentials] = {}  # keyed by a digest, never by the secret
        # What each key is loaded from again, and when a call last used it.
        self._prepared: dict[str, tuple[Deployment, float]] = {}
        self._clock = clock
        self._refreshes = Refreshes(clock)
        self._write = threading.Lock()  # a replacement stores from its own thread

    async def prepare(self, d: Deployment) -> None:
        """Load and refresh the token in a worker thread when there is none, or it is ending."""
        key = digest(d)
        self._prepared[key] = (d, self._clock())

        def stale() -> bool:
            creds = self._cache.get(key)
            return creds is None or not creds.valid

        def usable() -> bool:
            creds = self._cache.get(key)
            return creds is not None and _sendable(creds)

        if stale():  # a new key (perhaps a rotation) or a token that ends: rare enough to look
            self._forget_retired()
        await self._refreshes.ensure(key, stale, lambda: self._load(d), usable)
        self._prepared[key] = (d, self._clock())  # used now, however long that took

    def ready(self, d: Deployment) -> Credentials:
        """What `prepare` readied, without asking `valid` again: a token google-auth marks
        invalid is still minutes from expiry (its refresh threshold), so it is safe to sign
        with, and a refresh here would block the loop. An expired one is refused (fail closed,
        nothing sent). A direct caller that never called `prepare` loads inline."""
        key = digest(d)
        creds = self._cache.get(key)
        if creds is not None and _sendable(creds):
            return creds
        if key in self._prepared:
            raise ValueError("no Vertex token is ready; prepare fetches one")
        return self._load(d)

    def rejected(self) -> None:
        """The provider rejected a token (401; which one it does not say): replace what is held,
        in the background and at a bounded rate. Every token stays usable meanwhile."""
        self._forget_retired()
        for key in self._in_use():
            d, _ = self._prepared[key]
            self._refreshes.replace(key, partial(self._replace, key, d))

    def _replace(self, key: str, d: Deployment) -> None:
        """A new credentials object (its key file or environment read again), swapped in once it
        has a token and can do the same job: the one in use is never touched."""
        held = self._cache.get(key)
        if held is None:
            return
        made = self._ambient() if d.ambient else self._source(d)
        _refresh(made)
        if not _takes_over(made, held):
            raise ValueError("the replacement cannot take the place of the credentials in hand")
        with self._write:
            if self._cache.get(key) is held:  # else forgotten meanwhile: not put back
                self._cache[key] = made

    def _forget_retired(self) -> None:
        """Drop the keys no call has used lately (rotated out, perhaps), secret included, once
        their token has expired: never a token a call could still send or is waiting for, nor ADC,
        whose deployment holds no secret and which, looked up again, could be another identity."""
        stored = {key for key, (d, _) in self._prepared.items() if not d.ambient}
        for key in stored - set(self._in_use()):
            with self._write:
                creds = self._cache.get(key)
                sendable = creds is not None and _sendable(creds)
                if not sendable and not self._refreshes.refreshing(key):
                    self._prepared.pop(key, None)
                    self._cache.pop(key, None)

    def _in_use(self) -> list[str]:
        now = self._clock()
        return [k for k, (_, used) in self._prepared.items() if now - used < RETIRED_SECONDS]

    def _load(self, d: Deployment) -> Credentials:
        key = digest(d)
        if (creds := self._cache.get(key)) is None:
            made = self._ambient() if d.ambient else self._source(d)
            creds = self._cache.setdefault(key, made)
        if not creds.valid:  # google-auth treats a token near expiry as invalid (network refresh)
            _refresh(creds)
        return creds


def _refresh(creds: Credentials) -> None:
    from google.auth.transport import requests  # noqa: PLC0415 - optional extra

    creds.refresh(requests.Request())
    if not creds.token:
        raise ValueError("Vertex credentials produced no token")
