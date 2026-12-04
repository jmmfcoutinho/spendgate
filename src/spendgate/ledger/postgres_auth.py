"""Short-lived Postgres passwords from a cloud identity: RDS IAM, Entra ID, Cloud SQL IAM.

With `ledger.backend.auth` the DSN carries no password: every new pooled connection asks
`DbTokens.password()` for one. A token lives 15 minutes (RDS) to an hour (Entra, Google) and is
needed only to log in, so one token serves every connection opened until shortly before it
expires. Getting one blocks (a signature over credentials the AWS chain may first fetch, or an
HTTP call to Entra or Google), so it runs in a worker thread, one fetch at a time.

The identity libraries keep caches of their own, so after a failed login asking the same client
again could return the rejected token. The next fetch makes the client anew (ADR-0038), at most
once per `REPLACE_SECONDS`: a failed connect is mostly the database, not the token.

Each identity library is an optional extra, imported only when its kind is configured: `rds_iam`
uses botocore (the `bedrock` extra), `entra` azure-identity (`azure`), `cloudsql_iam` google-auth
(`google`); `db_tokens` refuses a kind whose extra is missing. A failure is `LedgerUnavailable`,
naming the kind and the error class only.
"""

import asyncio
import importlib.util
import time
from collections.abc import Callable
from datetime import UTC
from typing import Any, Final, Protocol, Self, cast

import psycopg
from psycopg import AsyncConnection
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import DictRow

from spendgate.ledger.port import LedgerUnavailable

REFRESH_MARGIN_SECONDS: Final = 300  # a token this close to expiry is replaced before use
RDS_TOKEN_SECONDS: Final = 900  # the lifetime AWS documents for an RDS auth token
UNKNOWN_EXPIRY_SECONDS: Final = REFRESH_MARGIN_SECONDS + 60  # no expiry given: reuse ~1 minute
REPLACE_SECONDS: Final = 30  # failed connects make the identity client anew at most this often
CLOUDSQL_SCOPE: Final = "https://www.googleapis.com/auth/sqlservice.login"
KINDS: Final = ("rds_iam", "entra", "cloudsql_iam")
# The extra each kind needs, and the modules that must be importable for it.
EXTRAS: Final = {
    "rds_iam": ("bedrock", ("botocore",)),
    "entra": ("azure", ("azure.identity",)),
    "cloudsql_iam": ("google", ("google.auth", "requests")),
}

type Clock = Callable[[], float]  # Unix seconds
# Blocking: (token, expires at in Unix seconds); True makes the identity client anew first.
type Fetch = Callable[[bool], tuple[str, float]]
type Conn = AsyncConnection[DictRow]


class Login(Protocol):
    """What the ledger asks of a token source: a password per login, and to forget a bad one."""

    async def password(self) -> str: ...

    def invalidate(self) -> None: ...


def _unusable(token: str, expires: float, now: float) -> str:
    if not token:
        return "empty"
    return "expired" if expires <= now else ""


class _Client[T]:
    """The identity client a fetch asks. One made anew takes over only once it has given a usable
    token, and for the identity (`who`) of the one it replaces: a file missing for an instant must
    not move the ledger login to another identity."""

    def __init__(self, given: T | None, make: Callable[[], T], clock: Clock) -> None:
        self._given, self._make, self._clock = given, make, clock
        self._held: T | None = given
        self._who: object = None

    def fetch(
        self, anew: bool, ask: Callable[[T], tuple[str, float]], who: Callable[[T], object]
    ) -> tuple[str, float]:
        client = self._held
        replacing = anew and client is not None and self._given is None
        if client is None or replacing:
            client = self._make()
        token, expires = ask(client)
        if replacing and self._who is not None:
            problem = _unusable(token, expires, self._clock())
            if problem or who(client) != self._who:
                raise ValueError("the new identity client cannot take the place of the one in use")
        self._held = client
        if not _unusable(token, expires, self._clock()):
            self._who = who(client)
        return token, expires


class DbTokens:
    """The password for the next new connection: a cached token, fetched off the event loop."""

    def __init__(self, kind: str, fetch: Fetch, *, clock: Clock = time.time) -> None:
        self._kind, self._fetch, self._clock = kind, fetch, clock
        self._token: tuple[str, float] | None = None
        self._fetching: asyncio.Task[str] | None = None
        self._rejected = False  # a login failed: the next fetch makes the client anew
        self._invalidated: float | None = None

    def _held(self, margin: float) -> str | None:
        token = self._token
        if token is None or token[1] - self._clock() <= margin:
            return None
        return token[0]

    async def password(self) -> str:
        """A token with more than `REFRESH_MARGIN_SECONDS` left; fetched when there is none.

        After a failed login a new one is fetched even so. When a fetch fails, the token in hand
        is used until it expires."""
        ready = self._held(REFRESH_MARGIN_SECONDS)
        if ready is not None and not self._rejected:
            return ready
        loop = asyncio.get_running_loop()
        task = self._fetching
        # One fetch at a time: callers share the task in flight. A task belongs to one loop, and
        # `open` may run on another loop than the pool does.
        if task is None or task.done() or task.get_loop() is not loop:
            task = self._fetching = loop.create_task(self._fetch_one())
            task.add_done_callback(_retrieve)
        # Shielded: a cancelled caller leaves the fetch running for the others, instead of
        # letting the next caller start a second one beside the thread still at work.
        return await asyncio.shield(task)

    async def _fetch_one(self) -> str:
        failed = ""
        rejected, self._rejected = self._rejected, False
        try:
            token, expires = await asyncio.to_thread(self._fetch, rejected)
        except Exception as exc:  # any identity library error is the same refusal
            failed = f"cannot get a {self._kind} database token ({type(exc).__name__})"
        else:
            if problem := _unusable(token, expires, self._clock()):
                failed = f"the {self._kind} identity returned an {problem} token"
        if failed and (held := self._held(0)) is not None:
            return held
        if failed:  # raised here, not in the handler: the message keeps only the class name, and
            # no cause or context is kept for a traceback to print
            raise LedgerUnavailable(failed)
        self._token = (token, expires)
        return token

    def invalidate(self) -> None:
        """A login failed, maybe because the server rejected the token: fetch another."""
        now, before = self._clock(), self._invalidated
        if before is None or not 0 <= now - before < REPLACE_SECONDS:
            self._invalidated, self._rejected = now, True

    def __repr__(self) -> str:  # the token lives only in `_token`; never print it
        return f"DbTokens({self._kind})"


def _retrieve(task: "asyncio.Task[str]") -> None:
    # Every caller may have been cancelled: read the outcome so asyncio does not log it as lost.
    if not task.cancelled():
        task.exception()


def connect_failure(conninfo: str, exc: psycopg.Error) -> str:
    """Fixed text for a failed connect: libpq's own message quotes host, port and option values.

    An unencoded `@` in a URL password puts part of the password into the host, port or database
    name, and libpq then quotes it; hence the class name only, plus a hint when one has an `@`.
    """
    try:
        params = conninfo_to_dict(conninfo)
    except psycopg.Error:
        params = {}
    text = f"cannot connect to the ledger database ({type(exc).__name__}"
    text += f", SQLSTATE {exc.sqlstate})" if exc.sqlstate else ")"
    if any("@" in str(params.get(k) or "") for k in ("host", "port", "dbname")):
        text += "; the host, port or database name contains '@': percent-encode '@' in the "
        text += "password as %40"
    return text


def connection_class(login: Login | None) -> type[Conn]:
    """The connection class for the pool and `open`: fixed error text, and a bad token forgotten.

    A failed connect raises `OperationalError` with `connect_failure` text and no cause or context
    (psycopg_pool logs it as it retries). libpq reports a rejected login (SQLSTATE 28P01 or 28000)
    as an error that often carries no SQLSTATE, so any failed connect has `login` fetch a new
    token for the next login (at a bounded rate).
    """

    class LedgerConnection(AsyncConnection[DictRow]):
        @classmethod
        async def connect(cls, conninfo: str = "", **kwargs: Any) -> Self:  # noqa: ANN401
            failed = ""
            try:
                return await super().connect(conninfo, **kwargs)
            except psycopg.Error as exc:
                failed = connect_failure(conninfo, exc)
            if login is not None:
                login.invalidate()
            raise psycopg.OperationalError(failed)  # outside the handler: no context kept

    return LedgerConnection


class RdsClient(Protocol):
    def generate_db_auth_token(  # botocore's own parameter names
        self, DBHostname: str, Port: int, DBUsername: str
    ) -> str: ...


class TokenCredential(Protocol):  # azure.core.credentials.TokenCredential, as far as used
    def get_token(self, *scopes: str) -> Any: ...  # noqa: ANN401 - an AccessToken


class GoogleCredentials(Protocol):  # google.auth.credentials.Credentials, as far as used
    token: str | None
    expiry: Any  # a naive UTC datetime, or None

    def refresh(self, request: object) -> None: ...


def _login(dsn: str) -> tuple[str, int, str]:
    """Host, port and user of the DSN, which must name the user and carry no password."""
    params: dict[str, Any] = {}
    try:
        params = conninfo_to_dict(dsn)
        port = int(str(params.get("port") or 5432))
    except (psycopg.Error, ValueError):  # psycopg's message may quote the DSN, password included
        params = {}
    if not params:  # raised outside the handler: no context that quotes the DSN
        raise ValueError("ledger.backend.dsn is not a valid connection string")
    if params.get("password"):
        raise ValueError(
            "ledger.backend.dsn must not carry a password when ledger.backend.auth is set"
        )
    user = str(params.get("user") or "")
    if not user:
        raise ValueError("ledger.backend.dsn must name the database user for token auth")
    return str(params.get("host") or ""), port, user


def rds_fetch(
    dsn: str, region: str | None, *, client: RdsClient | None = None, clock: Clock = time.time
) -> Fetch:
    """An RDS IAM token: a SigV4 presigned URL, signed locally with the AWS credential chain."""
    host, port, user = _login(dsn)
    if not host or host.startswith("/"):
        raise ValueError("rds_iam needs the database host name in ledger.backend.dsn")

    loader: list[object] = []  # botocore's data loader, from the first session made here

    def make() -> tuple[RdsClient, str | None]:
        import botocore.session  # noqa: PLC0415 - optional extra, checked by `db_tokens`

        # Each client made anew is a new session: config files read again, credentials resolved
        # from nothing. The sessions share one data loader, so botocore's service and endpoint
        # files (RDS, and STS for a role or a web identity) are parsed once, not once per
        # replacement: parsed again, they stayed in memory. As `providers.bedrock.Chain` does;
        # fetches run one at a time (`DbTokens`), so the loader is never used by two at once.
        session = botocore.session.get_session()
        if loader:
            session.register_component("data_loader", loader[0])
        else:
            loader.append(session.get_component("data_loader"))
        rds = session.create_client("rds", region_name=region)
        found = session.get_credentials()  # where the chain found the credentials it signs with
        # The method is added at client creation.
        return cast("RdsClient", rds), found.method if found is not None else None

    given = (client, None) if client is not None else None
    asked = _Client[tuple[RdsClient, str | None]](given, make, clock)

    def sign(made: tuple[RdsClient, str | None]) -> tuple[str, float]:
        token = made[0].generate_db_auth_token(DBHostname=host, Port=port, DBUsername=user)
        return token, clock() + RDS_TOKEN_SECONDS

    return lambda anew: asked.fetch(anew, sign, lambda made: ("rds", made[1]))


def entra_fetch(
    dsn: str, scope: str, *, credential: TokenCredential | None = None, clock: Clock = time.time
) -> Fetch:
    """An Entra ID access token for Azure Database for PostgreSQL (`DefaultAzureCredential`)."""
    _login(dsn)

    def make() -> TokenCredential:
        from azure.identity import DefaultAzureCredential  # noqa: PLC0415 - optional extra

        made: TokenCredential = DefaultAzureCredential()
        return made

    def ask(credential: TokenCredential) -> tuple[str, float]:
        got = credential.get_token(scope)
        return str(got.token), float(got.expires_on)

    asked = _Client[TokenCredential](credential, make, clock)
    # azure-identity does not say which identity of its chain answered: nothing to compare.
    return lambda anew: asked.fetch(anew, ask, lambda _: "entra")


def _default_google() -> GoogleCredentials:
    import google.auth  # noqa: PLC0415 - optional extra, checked by `db_tokens`

    creds, _ = google.auth.default(scopes=[CLOUDSQL_SCOPE])
    found: GoogleCredentials = creds
    return found


def cloudsql_fetch(
    dsn: str, *, credentials: GoogleCredentials | None = None, clock: Clock = time.time
) -> Fetch:
    """A Google OAuth access token for Cloud SQL IAM database sign-in (application default)."""
    _login(dsn)

    def ask(creds: GoogleCredentials) -> tuple[str, float]:
        from google.auth.transport.requests import Request  # noqa: PLC0415 - optional extra

        creds.refresh(Request())  # a refresh is a new token: the cache above makes it rare
        if creds.expiry is None:
            return creds.token or "", clock() + UNKNOWN_EXPIRY_SECONDS
        return creds.token or "", float(creds.expiry.replace(tzinfo=UTC).timestamp())

    asked = _Client[GoogleCredentials](credentials, _default_google, clock)
    return lambda anew: asked.fetch(anew, ask, _google_identity)


def _google_identity(creds: GoogleCredentials) -> tuple[object, ...]:
    """As `providers.google_credentials` reads it: google-auth's public attributes."""
    info = getattr(creds, "info", None)  # an external account's configuration
    audience = info.get("audience") if isinstance(info, dict) else None
    names = ("service_account_email", "account", "client_id")
    return (type(creds), audience, *(getattr(creds, name, None) for name in names))


def _installed(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:  # a parent package (`azure`, `google`) is missing
        return False


def db_tokens(kind: str, dsn: str, *, region: str | None = None, scope: str = "") -> DbTokens:
    """The token source for `ledger.backend.auth`.

    ValueError when the DSN does not fit it or the kind's optional extra is not installed: both
    are configuration problems, found at start rather than at the first login.
    """
    extra, modules = EXTRAS.get(kind, ("", ()))
    if missing := [m for m in modules if not _installed(m)]:
        raise ValueError(
            f"ledger.backend.auth kind {kind} needs the optional extra spendgate[{extra}] "
            f"({', '.join(missing)} is not installed)"
        )
    if kind == "rds_iam":
        return DbTokens(kind, rds_fetch(dsn, region))
    if kind == "entra":
        return DbTokens(kind, entra_fetch(dsn, scope))
    if kind == "cloudsql_iam":
        return DbTokens(kind, cloudsql_fetch(dsn))
    raise ValueError(f"unknown ledger auth kind {kind!r}")
