"""Entra ID sign-in without `AZURE_TOKEN_CREDENTIALS` naming one kind is named once at start (serve,
library mode, check-config). A warning, never an error: the exit codes do not change (ADR-0038)."""

import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from azure.identity import DefaultAzureCredential

from spendgate.cli import main, serve
from spendgate.cli.client import EXIT_CONFIG, EXIT_OK
from spendgate.config import check_config, load
from spendgate.config.azure import ONE_KIND, VARIABLE
from spendgate.core.money import Money
from spendgate.local.runtime import Runtime
from tests.fakes import identity
from tests.integration.harness import async_test
from tests.unit.test_azure_entra_config import config
from tests.unit.test_config import BASE, ENV, write

VARS = ENV | {"AZURE_BEARER": "fake-static-bearer-0000"}  # pragma: allowlist secret
MOVES = (
    "{state}, so a sign-in replaced after a rejection can move to another identity found on this "
    "host"
)
AZ = ", such as a developer's az login"
UNSET = MOVES.format(state="is not set") + AZ
DEV = MOVES.format(state="names a group (dev or prod)") + AZ
PROD = MOVES.format(state="names a group (dev or prod)")  # its chain has no az in it
UNKNOWN = "has a value azure-identity does not know, so signing in fails"
STATIC = ', credential: "env:AZURE_BEARER"'
DB_ENTRA = BASE.replace(
    "backend: {kind: sqlite, path: ./l.db}",
    'backend: {kind: postgres, dsn: "env:DB", auth: {kind: entra}}',
)
CASES = [  # the variable, and what the warning says of it (None: no warning)
    (None, UNSET),
    ("", UNSET),
    ("  ", UNSET),
    ("dev", DEV),
    (" PROD ", PROD),
    ("ManagedIdentityCredential", None),
    (" managedidentitycredential ", None),
    ("WorkloadIdentityCredential", None),
    ("EnvironmentCredential", None),
    ("AzureCliCredential", None),
    ("managed_identity", UNKNOWN),
    ("ManagedIdentityCredential,EnvironmentCredential", UNKNOWN),
    ("ManagedIdentityCredential EnvironmentCredential", UNKNOWN),
    ("prod,dev", UNKNOWN),
]


def expected(problem: str, users: str = "models.luna, models.stt") -> str:
    return (
        f"Entra ID sign-in ({users}): AZURE_TOKEN_CREDENTIALS {problem}; set it to the one kind "
        "this host uses (ManagedIdentityCredential, WorkloadIdentityCredential or "
        "EnvironmentCredential)"
    )


def environment(mp: pytest.MonkeyPatch, value: str | None) -> None:
    for name, text in VARS.items():
        mp.setenv(name, text)
    mp.delenv(VARIABLE, raising=False)
    if value is not None:
        mp.setenv(VARIABLE, value)


def check(path: Path) -> int:
    return serve.run_check_config(str(path))


def start(path: Path) -> int:
    """What `serve` prints before it listens."""
    serve.print_start_warnings(load(path, env=VARS))
    return EXIT_OK


both = pytest.mark.parametrize("command", [check, start], ids=["check_config", "serve"])


def entra_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if "Entra ID" in line or VARIABLE in line]


@pytest.mark.parametrize("case", CASES)
@both
def test_entra_without_one_credential_kind_is_one_warning_and_the_exit_code_stays(
    command: Callable[[Path], int],
    case: tuple[str | None, str | None],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value, problem = case
    environment(monkeypatch, value)
    path = write(tmp_path, config())
    assert command(path) == EXIT_OK
    printed = entra_lines(capsys.readouterr().err)
    assert printed == ([] if problem is None else [f"warning: {expected(problem)}"])


@pytest.mark.parametrize("value", [None, "dev", "nonsense"])
@both
def test_a_config_without_entra_says_nothing_about_it(
    command: Callable[[Path], int],
    value: str | None,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment(monkeypatch, value)
    assert command(write(tmp_path, BASE)) == EXIT_OK
    entra = "auth: bearer_token, credential: entra"  # Azure with stored credentials only
    static = config(oai=STATIC).replace(entra, STATIC.removeprefix(", "))
    assert command(write(tmp_path, static)) == EXIT_OK
    assert entra_lines(capsys.readouterr().err) == []


@pytest.mark.parametrize("case", [(None, UNSET), ("prod", PROD)])
@both
def test_the_postgres_login_with_entra_is_named_too(
    command: Callable[[Path], int],
    case: tuple[str | None, str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value, problem = case
    environment(monkeypatch, value)
    monkeypatch.setenv("DB", "postgresql://u@db.example.test/spend")
    monkeypatch.setitem(VARS, "DB", "postgresql://u@db.example.test/spend")
    assert command(write(tmp_path, DB_ENTRA)) == EXIT_OK
    printed = entra_lines(capsys.readouterr().err)
    assert printed == [f"warning: {expected(problem, 'ledger.backend.auth')}"]


@pytest.mark.parametrize("auth", ["", ", auth: {kind: rds_iam}", ", auth: {kind: cloudsql_iam}"])
def test_another_postgres_login_says_nothing_about_it(tmp_path: Path, auth: str) -> None:
    env = VARS | {"DB": "postgresql://u@db.example.test/spend"}
    path = write(tmp_path, DB_ENTRA.replace(", auth: {kind: entra}", auth))
    report = check_config(path, env=env)
    assert report.ok and report.entra is None


def test_both_the_models_and_the_database_are_named_and_a_long_list_is_cut(tmp_path: Path) -> None:
    more = "".join(
        f"  a{n}: {{catalog_id: azure_openai/gpt-6-luna, "
        "deployments: [{provider: azure_openai}]}\n"
        for n in range(5)
    )
    many = config().replace("models:\n", f"models:\n{more}")
    text = many.replace(
        "backend: {kind: sqlite, path: ./l.db}",
        'backend: {kind: postgres, dsn: "env:DB", auth: {kind: entra}}',
    )
    report = check_config(
        write(tmp_path, text), env=VARS | {"DB": "postgresql://u@db.example.test/spend"}
    )
    users = "models.a0, models.a1, models.a2, models.a3, models.a4, 2 more, ledger.backend.auth"
    assert report.ok and report.entra == expected(UNSET, users)


@pytest.mark.parametrize("first", ["key", "entra"])
def test_a_route_with_one_entra_deployment_among_others_is_named(
    first: str, tmp_path: Path
) -> None:
    key = '{provider: azure_openai, auth: api_key, credential: "env:AZURE_BEARER"}'
    entra = "{provider: azure_openai}"
    both_kinds = f"[{key}, {entra}]" if first == "key" else f"[{entra}, {key}]"
    text = config().replace("[{provider: azure_openai}]", both_kinds)
    report = check_config(write(tmp_path, text), env=VARS)
    assert report.ok and report.entra == expected(UNSET)


def test_exactly_as_many_models_as_are_shown_is_not_cut(tmp_path: Path) -> None:
    more = "".join(
        f"  a{n}: {{catalog_id: azure_openai/gpt-6-luna, "
        "deployments: [{provider: azure_openai}]}\n"
        for n in range(3)
    )
    text = config().replace("models:\n", f"models:\n{more}")
    report = check_config(write(tmp_path, text), env=VARS)
    users = "models.a0, models.a1, models.a2, models.luna, models.stt"
    assert report.ok and report.entra == expected(UNSET, users)


def test_a_vertex_deployment_with_adc_is_not_entra(tmp_path: Path) -> None:
    google = (
        'google: {base_url: "https://aiplatform.googleapis.com", auth: bearer_token, '
        "credential: adc, region: global}"
    )
    text = BASE.replace("providers: {", f"providers: {{{google}, ") + (
        "  g: {catalog_id: google/gemini-4-carbon, deployments: [{provider: google}]}\n"
    )
    report = check_config(write(tmp_path, text), env=VARS)
    assert report.ok and report.entra is None


def test_a_config_with_errors_still_exits_with_the_config_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment(monkeypatch, None)
    broken = config().replace("azure_openai/gpt-6-luna", "azure_openai/unpriced")
    assert check(write(tmp_path, broken)) == EXIT_CONFIG


def test_the_value_of_the_variable_is_never_shown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    environment(monkeypatch, "pasted-by-mistake")
    assert check(write(tmp_path, config())) == EXIT_OK
    captured = capsys.readouterr()
    assert "pasted" not in captured.err + captured.out and UNKNOWN in captured.err


@pytest.mark.parametrize(("value", "problem"), [(None, UNSET), ("prod", PROD), ("x", UNKNOWN)])
def test_the_serve_command_prints_it_before_it_listens(
    value: str | None,
    problem: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The command itself, up to where it would open the upstream client and the listeners."""
    environment(monkeypatch, value)

    class Reached(Exception):
        pass

    @contextlib.asynccontextmanager
    async def upstream(settings: object) -> AsyncIterator[None]:
        raise Reached
        yield

    monkeypatch.setattr(serve, "upstream", upstream)
    with contextlib.suppress(Reached):
        main(["serve", "--config", str(write(tmp_path, config()))])
    assert entra_lines(capsys.readouterr().err) == [f"warning: {expected(problem)}"]


@pytest.mark.parametrize(
    ("value", "problem"), [(None, UNSET), ("dev", DEV), ("ManagedIdentityCredential", None)]
)
@async_test
async def test_library_mode_logs_it_once_at_start(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    value: str | None,
    problem: str | None,
) -> None:
    environment(monkeypatch, value)
    settings = load(write(tmp_path, config()), env=VARS)
    runtime = Runtime(settings, tmp_path / "local.db", Money.from_amount("10", "USD"))
    with caplog.at_level(logging.WARNING, logger="spendgate.local"):
        await runtime.start()
        await runtime.start()  # idempotent: still one warning
    await runtime.aclose()
    logged = [r.getMessage() for r in caplog.records if "Entra ID" in r.getMessage()]
    assert logged == ([] if problem is None else [expected(problem)])


@pytest.mark.parametrize("models", [True, False])
@async_test
async def test_library_mode_says_nothing_of_a_database_it_never_signs_in_to(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    models: bool,
) -> None:
    """Library mode keeps its own SQLite file, whatever ledger the config names."""
    environment(monkeypatch, None)
    text = (config() if models else BASE).replace(
        "backend: {kind: sqlite, path: ./l.db}",
        'backend: {kind: postgres, dsn: "env:DB", auth: {kind: entra}}',
    )
    env = VARS | {"DB": "postgresql://u@db.example.test/spend"}
    runtime = Runtime(
        load(write(tmp_path, text), env=env),
        tmp_path / "local.db",
        Money.from_amount("10", "USD"),
    )
    with caplog.at_level(logging.WARNING, logger="spendgate.local"):
        await runtime.start()
    await runtime.aclose()
    logged = [r.getMessage() for r in caplog.records if "Entra ID" in r.getMessage()]
    assert logged == ([expected(UNSET)] if models else [])


def test_the_values_that_mean_one_kind_are_azure_identitys_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Against the installed azure-identity: one kind is a chain of one, a group is not, and
    anything else is refused. Its error lists every value it knows."""
    identity.clean_env(monkeypatch, tmp_path)
    for value in ONE_KIND:
        monkeypatch.setenv(VARIABLE, f" {value.upper()} ")
        assert len(DefaultAzureCredential().credentials) == 1, value
    for group in ("dev", "prod", ""):
        monkeypatch.setenv(VARIABLE, group)
        chain = {type(c).__name__ for c in DefaultAzureCredential().credentials}
        assert len(chain) > 1, group
        assert ("AzureCliCredential" in chain) == (group != "prod")  # the warning's example
    for unknown in ("managedidentitycredential,environmentcredential", "x"):
        monkeypatch.setenv(VARIABLE, unknown)
        with pytest.raises(ValueError, match="Valid values are") as refused:
            DefaultAzureCredential()
        listed = str(refused.value).partition("Valid values are: ")[2].rstrip(".").split(", ")
        assert set(listed) == ONE_KIND | {"dev", "prod"}
