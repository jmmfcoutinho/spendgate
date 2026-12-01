"""Database tokens for `ledger.backend.auth` and DSN rotation: fake identities, no network."""

import asyncio
import importlib.util
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

import azure.identity
import psycopg
import pytest

from spendgate.ledger.port import LedgerUnavailable
from spendgate.ledger.postgres import PostgresLedger, same_but_password
from spendgate.ledger.postgres_auth import (
    CLOUDSQL_SCOPE,
    RDS_TOKEN_SECONDS,
    REFRESH_MARGIN_SECONDS,
    REPLACE_SECONDS,
    UNKNOWN_EXPIRY_SECONDS,
    DbTokens,
    cloudsql_fetch,
    connect_failure,
    connection_class,
    db_tokens,
    entra_fetch,
    rds_fetch,
)
from tests.fakes import identity

# Also `postgres`: these need no server, but `make test-postgres` gates `ledger/postgres*` coverage
# on the Postgres run alone, and the token code is exercised only here.
pytestmark = [pytest.mark.anyio, pytest.mark.postgres]

DSN = "postgresql://spendgate@db.example.test:6432/spendgate?sslmode=verify-full"
NOW = 1_800_000_000.0
TOKEN = "fake-db-token-0000"  # noqa: S105  # pragma: allowlist secret


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


class Fetches:
    """A fake token generator: numbered tokens, each valid for `lifetime` seconds."""

    def __init__(self, clock: Clock, lifetime: float = 3600) -> None:
        self.clock, self.lifetime, self.count = clock, lifetime, 0
        self.anew: list[bool] = []
        self.down = False

    def __call__(self, anew: bool) -> tuple[str, float]:
        self.anew.append(anew)
        if self.down:
            raise ConnectionError("the identity endpoint is down")
        self.count += 1
        return f"{TOKEN}-{self.count}", self.clock() + self.lifetime


async def test_a_token_is_reused_until_it_nears_expiry_then_fetched_again() -> None:
    clock = Clock()
    fetch = Fetches(clock)
    tokens = DbTokens("entra", fetch, clock=clock)
    assert await tokens.password() == f"{TOKEN}-1"
    clock.now += 3600 - REFRESH_MARGIN_SECONDS - 1
    assert await tokens.password() == f"{TOKEN}-1" and fetch.count == 1
    clock.now += 1  # inside the margin: replaced before any connection logs in with it
    assert await tokens.password() == f"{TOKEN}-2" and fetch.count == 2


async def test_concurrent_connections_share_one_fetch() -> None:
    clock = Clock()
    fetch = Fetches(clock)
    tokens = DbTokens("rds_iam", fetch, clock=clock)
    got = await asyncio.gather(*(tokens.password() for _ in range(8)))
    assert set(got) == {f"{TOKEN}-1"} and fetch.count == 1


async def test_a_failed_fetch_is_ledger_unavailable_naming_only_the_class() -> None:
    def broken(anew: bool) -> tuple[str, float]:
        raise RuntimeError("https://db/?X-Amz-Signature=secret-ish")

    with pytest.raises(LedgerUnavailable) as info:
        await DbTokens("rds_iam", broken).password()
    assert "RuntimeError" in str(info.value) and "Signature" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__context__ is None
    with pytest.raises(LedgerUnavailable, match="empty token"):
        await DbTokens("entra", lambda anew: ("", NOW + 3600), clock=Clock()).password()


async def test_the_token_never_shows_in_the_repr() -> None:
    clock = Clock()
    tokens = DbTokens("entra", Fetches(clock), clock=clock)
    await tokens.password()
    assert TOKEN not in repr(tokens) and repr(tokens) == "DbTokens(entra)"


class FakeRds:
    def __init__(self) -> None:
        self.asked: list[tuple[str, int, str]] = []

    def generate_db_auth_token(self, DBHostname: str, Port: int, DBUsername: str) -> str:
        self.asked.append((DBHostname, Port, DBUsername))
        return TOKEN


def test_rds_tokens_are_signed_for_the_dsn_host_port_and_user() -> None:
    client = FakeRds()
    token, expires = rds_fetch(DSN, "eu-west-1", client=client, clock=Clock())(False)
    assert token == TOKEN and expires == NOW + RDS_TOKEN_SECONDS
    assert client.asked == [("db.example.test", 6432, "spendgate")]


@pytest.mark.parametrize(
    ("dsn", "problem"),
    [
        ("postgresql://spendgate:pw@db/x", "must not carry a password"),  # pragma: allowlist secret
        ("postgresql://db/x", "must name the database user"),
        ("host=/run/postgresql user=spendgate dbname=x", "database host name"),
    ],
)
def test_token_auth_refuses_a_dsn_that_cannot_use_it(dsn: str, problem: str) -> None:
    with pytest.raises(ValueError, match=problem):
        rds_fetch(dsn, None, client=FakeRds())


@dataclass(frozen=True)
class AccessToken:
    token: str
    expires_on: int


def test_entra_tokens_come_from_the_credential_for_the_configured_scope() -> None:
    asked: list[str] = []

    class Credential:
        def get_token(self, *scopes: str) -> AccessToken:
            asked.extend(scopes)
            return AccessToken(TOKEN, int(NOW) + 3600)

    fetch = entra_fetch(DSN, "https://example.test/.default", credential=Credential())
    assert fetch(False) == (TOKEN, NOW + 3600) and asked == ["https://example.test/.default"]


class GoogleCreds:
    def __init__(self, expiry: datetime | None) -> None:
        self.token: str | None = None
        self.expiry = expiry
        self.refreshes = 0

    def refresh(self, request: object) -> None:
        self.refreshes += 1
        self.token = TOKEN


def test_cloud_sql_tokens_are_refreshed_google_access_tokens() -> None:
    expiry = datetime.fromtimestamp(NOW + 3600, UTC).replace(tzinfo=None)  # google-auth: naive UTC
    creds = GoogleCreds(expiry)
    assert cloudsql_fetch(DSN, credentials=creds)(False) == (TOKEN, NOW + 3600)
    no_expiry = GoogleCreds(None)
    token, expires = cloudsql_fetch(DSN, credentials=no_expiry, clock=Clock())(False)
    assert token == TOKEN and expires == NOW + UNKNOWN_EXPIRY_SECONDS
    assert CLOUDSQL_SCOPE.endswith("sqlservice.login")


def test_cloud_sql_uses_application_default_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    import google.auth  # noqa: PLC0415 - the google extra is installed for tests

    creds = GoogleCreds(None)
    monkeypatch.setattr(google.auth, "default", lambda scopes: (creds, "p"))
    assert cloudsql_fetch(DSN)(False)[0] == TOKEN and creds.refreshes == 1


def test_db_tokens_builds_each_kind_and_refuses_others() -> None:
    for kind in ("rds_iam", "entra", "cloudsql_iam"):
        assert repr(db_tokens(kind, DSN, region="eu-west-1", scope="s")) == f"DbTokens({kind})"
    with pytest.raises(ValueError, match="unknown"):
        db_tokens("kerberos", DSN)


# --- the ledger side: a password per connection, DSN rotation ------------------------------------


def test_only_a_password_change_is_a_rotation() -> None:
    old = "postgresql://u:old@db:5432/spend?sslmode=verify-full"  # pragma: allowlist secret
    assert same_but_password(old, old.replace(":old@", ":new@"))
    assert not same_but_password(old, old.replace("@db:", "@other:"))
    assert not same_but_password(old, old.replace("/spend", "/other"))


def test_rotate_dsn_takes_a_new_password_and_refuses_a_new_target() -> None:
    old = "postgresql://u:old@db/spend"  # pragma: allowlist secret
    ledger = PostgresLedger(old, "USD", lambda: "id")
    assert ledger.rotate_dsn("postgresql://u:new@db/spend") is True  # pragma: allowlist secret
    assert ledger.rotate_dsn("postgresql://u:new@db/spend") is False  # pragma: allowlist secret
    with pytest.raises(ValueError, match="restart"):
        ledger.rotate_dsn("postgresql://u:new@elsewhere/spend")  # pragma: allowlist secret


class FakeLogin:
    def __init__(self) -> None:
        self.asked = self.invalidated = 0

    async def password(self) -> str:
        self.asked += 1
        return TOKEN

    def invalidate(self) -> None:
        self.invalidated += 1


async def test_every_new_connection_asks_for_the_current_password() -> None:
    login = FakeLogin()
    ledger = PostgresLedger(DSN, "USD", lambda: "id", login=login)
    first = await ledger._connect_kwargs()
    second = await ledger._connect_kwargs()
    assert first["password"] == second["password"] == TOKEN and login.asked == 2
    assert first["autocommit"] is True and first["keepalives"] == "1"
    plain = await PostgresLedger(DSN, "USD", lambda: "id")._connect_kwargs()
    assert "password" not in plain


# --- a rejected token is not reused; a malformed DSN is never quoted ----------------------------

MALFORMED = "postgresql://spendgate:pw-fragment-0000@[db/spend"  # pragma: allowlist secret


async def test_an_invalidated_token_is_fetched_again_before_it_expires() -> None:
    clock = Clock()
    fetch = Fetches(clock)
    tokens = DbTokens("rds_iam", fetch, clock=clock)
    assert await tokens.password() == f"{TOKEN}-1"
    tokens.invalidate()  # the server refused it: do not wait out its lifetime
    assert await tokens.password() == f"{TOKEN}-2" and fetch.count == 2
    assert fetch.anew == [False, True]  # from a client made anew, past the SDK's own cache


async def test_failed_connects_fetch_at_most_one_token_per_pause() -> None:
    clock = Clock()
    fetch = Fetches(clock)
    tokens = DbTokens("entra", fetch, clock=clock)
    for _ in range(100):  # the database is down: no token is at fault
        await tokens.password()
        tokens.invalidate()
    assert fetch.count == 2
    clock.now += REPLACE_SECONDS
    tokens.invalidate()
    assert await tokens.password() == f"{TOKEN}-3"


async def test_t_idn_09_a_failed_fetch_costs_no_login_a_token_that_has_not_expired() -> None:
    clock = Clock()
    fetch = Fetches(clock)
    tokens = DbTokens("entra", fetch, clock=clock)
    await tokens.password()
    fetch.down = True
    tokens.invalidate()  # the connect failed; so does the replacement
    assert await tokens.password() == f"{TOKEN}-1"
    clock.now += 3600
    with pytest.raises(LedgerUnavailable):  # expired: fail closed
        await tokens.password()
    fetch.down, fetch.lifetime = False, -1
    with pytest.raises(LedgerUnavailable, match="expired"):
        await tokens.password()


@pytest.mark.parametrize("answer", [("", NOW + 3600), (f"{TOKEN}-late", NOW)])
async def test_t_idn_09_an_empty_or_expired_answer_costs_no_login_the_token_in_hand(
    answer: tuple[str, float],
) -> None:
    answers = [(f"{TOKEN}-1", NOW + 3600), answer]
    tokens = DbTokens("entra", lambda anew: answers.pop(0), clock=Clock())
    assert await tokens.password() == f"{TOKEN}-1"
    tokens.invalidate()
    assert await tokens.password() == f"{TOKEN}-1"
    tokens.invalidate()
    assert await tokens.password() == f"{TOKEN}-1" and not answers  # and no storm


async def test_a_clock_set_back_does_not_block_the_next_replacement() -> None:
    clock = Clock()
    fetch = Fetches(clock)
    tokens = DbTokens("entra", fetch, clock=clock)
    await tokens.password()
    tokens.invalidate()
    await tokens.password()
    clock.now -= 1
    tokens.invalidate()
    assert await tokens.password() == f"{TOKEN}-3"


def test_an_injected_identity_client_is_asked_again_never_remade() -> None:
    creds = GoogleCreds(None)
    fetch = cloudsql_fetch(DSN, credentials=creds)
    for anew in (False, True, True):
        assert fetch(anew)[0] == TOKEN
    assert creds.refreshes == 3


@pytest.mark.parametrize("fault", ["raises", "empty", "expired"])
def test_t_idn_06_a_database_client_made_anew_takes_over_only_with_a_usable_token(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Credential:
        def __init__(self, token: str, life: int) -> None:
            self.token, self.life = token, life

        def get_token(self, scope: str) -> AccessToken:
            if not self.life:
                raise ConnectionError
            return AccessToken(self.token, int(NOW) + self.life)

    broken = {"raises": (TOKEN, 0), "empty": ("", 3600), "expired": (f"{TOKEN}-2", -1)}[fault]
    made = [Credential(f"{TOKEN}-1", 3600), Credential(*broken)]
    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", lambda: made.pop(0))
    fetch = entra_fetch(DSN, "s", clock=Clock())
    assert fetch(False)[0] == f"{TOKEN}-1"
    with pytest.raises((ConnectionError, ValueError)):
        fetch(True)
    assert fetch(False)[0] == f"{TOKEN}-1"  # the client that works is still the one asked


async def test_t_idn_06_a_missing_credentials_file_does_not_move_the_rds_login_elsewhere(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    idp = identity.Idp()
    identity.clean_env(monkeypatch, tmp_path)
    identity.use_aws(monkeypatch, idp)
    file = tmp_path / "keys"
    file.write_text("[default]\naws_access_key_id = AKIDFILE\naws_secret_access_key = fake\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(file))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    tokens = db_tokens("rds_iam", DSN, region="eu-west-1")
    assert "AKIDFILE" in await tokens.password()
    file.unlink()
    tokens.invalidate()
    assert "AKIDFILE" in await tokens.password()
    assert idp.issued == 1  # the instance role did give keys


@pytest.mark.parametrize("field", ["client_email", "account", "client_id", "audience"])
async def test_t_idn_06_a_credentials_file_of_another_identity_does_not_take_the_login_over(
    field: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    idp = identity.Idp()
    identity.clean_env(monkeypatch, tmp_path)
    identity.use_google(monkeypatch, idp)
    identity.set_env(monkeypatch, identity.adc_env(identity.google_kind_with(field), tmp_path))
    tokens = db_tokens("cloudsql_iam", DSN)
    first = await tokens.password()
    issued, file = idp.issued, tmp_path / "adc.json"
    file.write_text(identity.other_identity(file.read_text(), field))
    tokens.invalidate()
    assert await tokens.password() == first
    assert idp.issued > issued  # it did give a token


def test_t_idn_06_another_kind_of_google_credentials_does_not_take_the_login_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Another(GoogleCreds):
        """The same names (none), another kind."""

    made = [GoogleCreds(None), Another(None), GoogleCreds(None)]
    monkeypatch.setattr("google.auth.default", lambda scopes: (made.pop(0), "p"))
    fetch = cloudsql_fetch(DSN)
    fetch(False)
    with pytest.raises(ValueError, match="cannot take the place"):
        fetch(True)
    assert fetch(True)[0] == TOKEN


async def test_t_idn_06_a_missing_login_file_does_not_move_the_cloud_sql_login_elsewhere(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    idp = identity.Idp()
    identity.clean_env(monkeypatch, tmp_path)
    identity.use_google(monkeypatch, idp)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project")
    login = tmp_path / "gcloud" / "application_default_credentials.json"
    login.parent.mkdir()
    login.write_text(identity.google_key("authorized_user", tmp_path))
    tokens = db_tokens("cloudsql_iam", DSN)
    first = await tokens.password()
    login.unlink()
    tokens.invalidate()
    assert await tokens.password() == first and idp.issued == 2


@pytest.mark.parametrize(
    ("kind", "identity_kind"),
    [("entra", k) for k in identity.AZURE_KINDS]
    + [("rds_iam", k) for k in identity.AWS_KINDS]
    + [("cloudsql_iam", k) for k in identity.ADC_KINDS],
)
async def test_t_idn_08_a_rejected_database_login_really_asks_the_identity_provider_again(
    kind: str, identity_kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real azure-identity, botocore and google-auth: only their HTTP is faked."""
    idp = identity.Idp()
    identity.clean_env(monkeypatch, tmp_path)
    env = {"entra": identity.azure_env, "rds_iam": identity.aws_env}.get(kind, identity.adc_env)
    identity.set_env(monkeypatch, env(identity_kind, tmp_path))
    identity.use_azure(monkeypatch, idp)
    identity.use_aws(monkeypatch, idp)
    identity.use_google(monkeypatch, idp)
    tokens = db_tokens(kind, DSN, region="eu-west-1", scope="https://example.test/.default")
    await tokens.password()
    issued = idp.issued
    tokens.invalidate()
    password = await tokens.password()
    assert idp.issued > issued and f"{identity.TOKEN}-{idp.issued}" in password


async def test_a_cancelled_caller_does_not_start_a_second_concurrent_fetch() -> None:
    started, release = threading.Event(), threading.Event()
    clock, calls = Clock(), [0]

    def slow(anew: bool) -> tuple[str, float]:
        calls[0] += 1
        started.set()
        assert release.wait(timeout=10)
        return TOKEN, clock() + 3600

    tokens = DbTokens("entra", slow, clock=clock)
    first = asyncio.ensure_future(tokens.password())
    assert await asyncio.to_thread(started.wait, 10)
    first.cancel()  # the caller holding the fetch gives up; the thread keeps running
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.ensure_future(tokens.password())
    release.set()
    assert await second == TOKEN and calls[0] == 1


async def test_a_failed_connect_forgets_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    login = FakeLogin()

    async def refused(*args: object, **kwargs: object) -> NoReturn:
        raise psycopg.OperationalError("password authentication failed")

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", classmethod(refused))
    with pytest.raises(psycopg.OperationalError):
        await connection_class(login).connect("host=db.example.test")
    assert login.invalidated == 1


# libpq quotes the host it could not resolve; with an unencoded `@` in the password, that host
# holds the rest of the password.
UNENCODED = (
    "postgresql://spendgate:pw@fragment-0000@127.0.0.1:5432/spend"  # pragma: allowlist secret
)


async def _libpq_refuses(*args: object, **kwargs: object) -> NoReturn:
    raise psycopg.OperationalError('failed to resolve host "fragment-0000@127.0.0.1"')


async def test_a_failed_connect_never_quotes_the_connection_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", classmethod(_libpq_refuses))
    with pytest.raises(psycopg.OperationalError) as info:
        await connection_class(None).connect(UNENCODED)
    text = str(info.value)
    assert text.startswith("cannot connect to the ledger database (OperationalError)")
    assert "percent-encode '@' in the" in text and "%40" in text and "fragment" not in text
    assert info.value.__cause__ is None and info.value.__context__ is None
    with pytest.raises(LedgerUnavailable) as opened:
        await PostgresLedger.open(UNENCODED, currency="USD")
    assert "fragment" not in str(opened.value) and "%40" in str(opened.value)
    assert opened.value.__cause__ is None and opened.value.__context__ is None


@pytest.mark.parametrize(
    "dsn",
    [
        # the rest lands in the port, then in the database name
        "postgresql://u:pw@frag-one:frag-two@db:5432/spend",  # pragma: allowlist secret
        "postgresql://u:pw@frag-one/frag-two@db:5432/spend",  # pragma: allowlist secret
    ],
)
def test_the_percent_encoding_hint_covers_port_and_database_name(dsn: str) -> None:
    text = connect_failure(dsn, psycopg.OperationalError("refused"))
    assert "%40" in text and "frag-" not in text
    assert "%40" not in connect_failure(DSN, psycopg.OperationalError("refused"))


@pytest.mark.parametrize(
    ("kind", "module", "extra"),
    [
        ("rds_iam", "botocore", "bedrock"),
        ("entra", "azure.identity", "azure"),
        ("cloudsql_iam", "requests", "google"),
    ],
)
def test_a_kind_whose_extra_is_missing_is_refused_naming_the_extra(
    monkeypatch: pytest.MonkeyPatch, kind: str, module: str, extra: str
) -> None:
    real = importlib.util.find_spec

    def find_spec(name: str) -> object:
        if name == module:
            raise ModuleNotFoundError(name)  # as when a parent package is missing
        return real(name)

    monkeypatch.setattr(importlib.util, "find_spec", find_spec)
    with pytest.raises(ValueError, match=rf"needs the optional extra spendgate\[{extra}\]"):
        db_tokens(kind, DSN)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    with pytest.raises(ValueError, match=module):
        db_tokens(kind, DSN)


def test_a_malformed_dsn_is_refused_without_quoting_it() -> None:
    with pytest.raises(ValueError, match="not a valid connection string") as info:
        rds_fetch(MALFORMED, None, client=FakeRds())
    assert "pw-fragment" not in str(info.value) and info.value.__context__ is None
    with pytest.raises(ValueError, match="not a valid connection string") as info:
        same_but_password("postgresql://u:old@db/spend", MALFORMED)  # pragma: allowlist secret
    assert "pw-fragment" not in str(info.value) and info.value.__context__ is None
    with pytest.raises(ValueError, match="not a valid connection string"):
        entra_fetch("postgresql://spendgate@db:notaport/spend", "s")


async def test_open_with_a_malformed_dsn_never_quotes_it() -> None:
    with pytest.raises(LedgerUnavailable) as info:
        await PostgresLedger.open(MALFORMED, currency="USD")
    assert "not a valid connection string" in str(info.value)
    assert "pw-fragment" not in str(info.value) and info.value.__context__ is None
