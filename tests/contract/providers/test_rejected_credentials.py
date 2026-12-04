"""A rejected credential is replaced, never dropped (ADR-0038), with the real SDKs.

T-IDN-01 and T-IDN-08: after the provider rejects a token or a key, the identity provider is really
asked again, by the real azure-identity, botocore and google-auth, whose own caches would otherwise
hand out the rejected one. T-IDN-06: a call keeps the credential it has until it is sent, whatever
other calls are answered. T-IDN-07: no call waits for a replacement or fails with it, and error
answers cannot make one more often than every `PAUSE_SECONDS`.

Only HTTP is faked (tests/fakes/identity.py); no network, no sleep (`sleep(0)` is a bare yield).
"""

import asyncio
import json
import threading
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import NamedTuple

import google.auth.exceptions
import google.auth.transport.requests
import pytest
from azure.core.exceptions import ServiceRequestError
from botocore.credentials import RefreshableCredentials
from botocore.loaders import JSONFileLoader

from spendgate.providers import google_credentials
from spendgate.providers.azure_openai import AzureOpenAIProvider
from spendgate.providers.azure_speech import AzureSpeech
from spendgate.providers.bedrock import AwsCredentials, Bedrock, Chain
from spendgate.providers.google import GoogleProvider
from spendgate.providers.port import (
    AuthMode,
    CleanRequest,
    Deployment,
    Provider,
    UpstreamResponse,
)
from spendgate.providers.refresh import Refreshes
from tests.contract.providers.azure_speech.helpers import deployment as speech_deployment
from tests.contract.providers.azure_speech.helpers import request as speech_request
from tests.contract.providers.google.helpers import FakeCredentials
from tests.fakes import BASE_URL, identity
from tests.fakes.gate import GATE_TIMEOUT_S, Gate
from tests.fakes.identity import ADC_KINDS, AWS_KINDS, AZURE_KINDS, TOKEN, Idp

pytestmark = pytest.mark.anyio

RETIRED_SECONDS = 900  # `google_credentials.RETIRED_SECONDS`
PAUSE_SECONDS = 30  # `refresh.PAUSE_SECONDS`: the documented bound
CHAT = CleanRequest(
    "/v1/chat/completions",
    "gateway-name",
    {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 5},
    output_ceiling=5,
)


class Wall:
    """The wall clock the SDKs also read, plus what the test moves it by."""

    def __init__(self) -> None:
        self.moved = 0.0

    def __call__(self) -> float:
        return time.time() + self.moved


class Rig:
    """One adapter, a deployment of it and the request; the identity provider behind it."""

    def __init__(self, idp: Idp, provider: Provider, dep: Deployment, req: CleanRequest) -> None:
        self.idp, self.provider, self.dep, self.req = idp, provider, dep, req

    async def sent(self) -> str:
        """The number of the token (or access key) a call made now is sent with."""
        await self.provider.prepare(self.dep)
        return self.built()

    def built(self) -> str:
        """The same for a call already prepared: nothing may come between the two steps."""
        headers = {
            k.lower(): v for k, v in self.provider.translate(self.req, self.dep).headers.items()
        }
        return headers["authorization"].partition(f"{TOKEN}-")[2].partition("/")[0]

    def refreshes(self) -> Refreshes:
        own = vars(self.provider)
        held = [*own.values(), *(vars(own["_tokens"]).values() if "_tokens" in own else ())]
        return next(v for v in held if isinstance(v, Refreshes))

    async def settled(self) -> None:
        """Every refresh and replacement in flight has finished (a wait, never a sleep)."""
        refreshes = self.refreshes()
        while flights := set(refreshes._flights.values()):
            await asyncio.wait(flights)
            await asyncio.sleep(0)  # their callbacks run

    def answer(self, status: int, kind: str = "") -> None:
        headers = {"x-amzn-ErrorType": kind} if kind else {}
        self.provider.error(UpstreamResponse(status, headers, b"{}"))

    def answer_as_each_flight_lands(
        self, mp: pytest.MonkeyPatch, status: int, kind: str = ""
    ) -> None:
        """One error answer between the end of a refresh and the callers that waited for it: the
        gap that a loop can step over while it is in its thread round trip (see `turn`)."""
        refreshes = self.refreshes()
        land = refreshes._land

        def landed(key: str, done: asyncio.Future[object]) -> None:
            land(key, done)
            if not key.startswith("replace:"):  # no caller waits for a replacement
                self.answer(status, kind)

        mp.setattr(refreshes, "_land", landed)


type Build = Callable[[pytest.MonkeyPatch, Path, str], Rig]
clock = Wall()


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    identity.clean_env(monkeypatch, tmp_path)
    clock.moved = 0


def azure_openai(mp: pytest.MonkeyPatch, tmp: Path, kind: str) -> Rig:
    idp = Idp()
    identity.set_env(mp, identity.azure_env(kind, tmp))
    identity.use_azure(mp, idp)
    dep = Deployment("azure_openai", BASE_URL, "prod", AuthMode.BEARER_TOKEN, ambient=True)
    return Rig(idp, AzureOpenAIProvider(clock=clock), dep, CHAT)


def azure_speech(mp: pytest.MonkeyPatch, tmp: Path, kind: str) -> Rig:
    rig = azure_openai(mp, tmp, kind)
    dep = speech_deployment(auth=AuthMode.BEARER_TOKEN)
    return Rig(rig.idp, AzureSpeech(clock=clock), dep, speech_request())


def bedrock(mp: pytest.MonkeyPatch, tmp: Path, kind: str) -> Rig:
    idp = Idp()
    identity.set_env(mp, identity.aws_env(kind, tmp))
    identity.use_aws(mp, idp)
    dep = Deployment("bedrock", BASE_URL, "eu.model-v1:0", AuthMode.SIGV4, region="eu-west-1")
    return Rig(idp, Bedrock(clock=clock), dep, CHAT)


def vertex(mp: pytest.MonkeyPatch, tmp: Path, kind: str) -> Rig:
    idp = Idp()
    identity.use_google(mp, idp)
    if kind == "service_account_key":
        dep = Deployment(
            "google", BASE_URL, "gemini-4-carbon", AuthMode.BEARER_TOKEN, "europe-west4",
            credential=identity.google_key("service_account", tmp),
        )  # fmt: skip
    else:
        identity.set_env(mp, identity.adc_env(kind, tmp))
        dep = Deployment(
            "google", BASE_URL, "gemini-4-carbon", AuthMode.BEARER_TOKEN, "europe-west4",
            ambient=True,
        )  # fmt: skip
    return Rig(idp, GoogleProvider(clock=clock), dep, CHAT)


class Case(NamedTuple):
    """An adapter with a refreshable credential, one identity kind, and its rejection answer."""

    build: Build
    kind: str
    status: int
    code: str = ""

    def rig(self, mp: pytest.MonkeyPatch, tmp: Path) -> Rig:
        return self.build(mp, tmp, self.kind)


ALL = [
    Case(azure_openai, "client_secret", 401),
    Case(azure_speech, "client_secret", 401),
    Case(bedrock, "assume_role_profile", 403, "ExpiredTokenException"),
    Case(vertex, "service_account_key", 401),
]
every_adapter = pytest.mark.parametrize("case", ALL, ids=[c.build.__name__ for c in ALL])


@pytest.mark.parametrize("kind", AZURE_KINDS)
@pytest.mark.parametrize("build", [azure_openai, azure_speech], ids=lambda b: b.__name__)
async def test_t_idn_01_a_401_really_replaces_the_entra_token_of_every_identity_kind(
    build: Build, kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = build(monkeypatch, tmp_path, kind)
    assert await rig.sent() == "1"
    assert await rig.sent() == "1" and rig.idp.issued == 1  # cached
    rig.answer(401)
    await rig.settled()
    assert rig.idp.issued == 2  # the identity provider was asked, not azure-identity's cache
    assert await rig.sent() == "2"
    clock.moved += PAUSE_SECONDS
    rig.answer(401)  # and again: the replacement is no less replaceable
    await rig.settled()
    assert await rig.sent() == "3"


@pytest.mark.parametrize("status", [401, 403])
async def test_t_idn_01_azure_speech_replaces_a_token_it_rejects_with_401_or_403(
    status: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#159: the Speech service rejects a request without a valid token "with a status of 403 or
    401". A 403 that persists (an identity without its role) still asks Entra once per pause."""
    rig = azure_speech(monkeypatch, tmp_path, "client_secret")
    assert await rig.sent() == "1"
    rig.answer(status)
    await rig.settled()
    assert rig.idp.issued == 2
    assert await rig.sent() == "2"
    for _ in range(50):
        rig.answer(403)
        await rig.settled()
    assert rig.idp.issued == 2
    clock.moved += PAUSE_SECONDS
    rig.answer(403)
    await rig.settled()
    assert await rig.sent() == "3"


async def test_t_idn_01_the_azure_cli_is_asked_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "n").write_text("0")
    az = tmp_path / "az"
    az.write_text(
        f"#!/bin/sh\nn=$(($(cat {tmp_path}/n) + 1)); echo $n > {tmp_path}/n\n"
        f'echo "{{\\"accessToken\\": \\"{TOKEN}-$n\\", \\"expires_on\\": 4070908800}}"\n'
    )
    az.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("AZURE_TOKEN_CREDENTIALS", "AzureCliCredential")
    dep = Deployment("azure_openai", BASE_URL, "prod", AuthMode.BEARER_TOKEN, ambient=True)
    rig = Rig(Idp(), AzureOpenAIProvider(clock=clock), dep, CHAT)
    assert await rig.sent() == "1" and await rig.sent() == "1"
    rig.answer(401)
    await rig.settled()
    assert await rig.sent() == "2"


@pytest.mark.parametrize(
    ("status", "code"),
    [(403, "ExpiredTokenException"), (403, "AccessDeniedException"), (401, "")],
)
@pytest.mark.parametrize("kind", AWS_KINDS)
async def test_t_idn_08_a_rejection_really_replaces_the_aws_credentials_of_every_kind(
    kind: str, status: int, code: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = bedrock(monkeypatch, tmp_path, kind)
    assert await rig.sent() == "1"
    clock.moved += PAUSE_SECONDS  # a new snapshot, the same credentials: botocore's own cache
    assert await rig.sent() == "1" and rig.idp.issued == 1
    rig.answer(status, code)
    await rig.settled()
    assert rig.idp.issued == 2
    assert await rig.sent() == "2"
    clock.moved += PAUSE_SECONDS
    assert await rig.sent() == "2"  # later snapshots come from the new chain


async def test_t_idn_08_a_credential_process_is_run_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = bedrock(monkeypatch, tmp_path, "credential_process")
    assert await rig.sent() == "1"
    rig.answer(403, "ExpiredTokenException")
    await rig.settled()
    assert await rig.sent() == "2"


async def test_t_idn_08_the_shared_credentials_file_is_read_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def write(number: int) -> None:
        (tmp_path / "keys").write_text(
            f"[default]\naws_access_key_id = {TOKEN}-{number}\naws_secret_access_key = fake\n"
        )

    write(1)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "keys"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    dep = Deployment("bedrock", BASE_URL, "eu.model-v1:0", AuthMode.SIGV4, region="eu-west-1")
    rig = Rig(Idp(), Bedrock(clock=clock), dep, CHAT)
    assert await rig.sent() == "1"
    write(2)  # rotated on disk
    clock.moved += PAUSE_SECONDS
    assert await rig.sent() == "1"  # botocore read it once
    rig.answer(403, "UnrecognizedClientException")
    await rig.settled()
    assert await rig.sent() == "2"


@pytest.mark.parametrize("kind", ["assume_role_profile", "web_identity"])
def test_t_idn_08_each_aws_chain_is_asked_anew_on_botocore_data_parsed_once(
    kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#175: a replacement reuses botocore's parsed data, never the credentials it resolved."""
    rig = bedrock(monkeypatch, tmp_path, kind)
    chain = Chain()
    first = chain()
    assert first().access_key == f"{TOKEN}-1"  # the STS client is made: botocore loads its data
    real = JSONFileLoader.load_file
    loaded: list[str] = []

    def load_file(self: JSONFileLoader, path: str) -> object:
        loaded.append(path)
        return real(self, path)

    monkeypatch.setattr(JSONFileLoader, "load_file", load_file)
    second = chain()
    assert second().access_key == f"{TOKEN}-2"  # asked again, not botocore's cached answer
    assert first().access_key == f"{TOKEN}-1" and rig.idp.issued == 2
    assert loaded == []  # and no data file read again


async def test_t_idn_08_an_aws_replacement_reads_the_config_file_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = bedrock(monkeypatch, tmp_path, "credential_process")
    assert await rig.sent() == "1"
    other = tmp_path / "other.sh"
    other.write_text(
        f'#!/bin/sh\necho "{{\\"Version\\": 1, \\"AccessKeyId\\": \\"{TOKEN}-77\\", '
        '\\"SecretAccessKey\\": \\"fake\\", \\"Expiration\\": \\"2099-01-01T00:00:00Z\\"}"\n'
    )
    other.chmod(0o700)
    (tmp_path / "aws-config").write_text(f"[default]\ncredential_process = {other}\n")
    rig.answer(403, "ExpiredTokenException")
    await rig.settled()
    assert await rig.sent() == "77"


@pytest.mark.parametrize("kind", [*ADC_KINDS, "service_account_key"])
async def test_t_idn_08_a_401_really_replaces_the_vertex_token_of_every_kind(
    kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = vertex(monkeypatch, tmp_path, kind)
    assert await rig.sent() == "1" and await rig.sent() == "1"
    issued = rig.idp.issued  # an external account exchanges its subject token on the way
    rig.answer(401)
    await rig.settled()
    assert rig.idp.issued > issued
    assert await rig.sent() == str(rig.idp.issued)


@pytest.mark.parametrize(
    ("build", "kind", "status"),
    [
        (azure_openai, "managed_identity_vm", 401),
        (azure_openai, "managed_identity_app_service", 401),
        (bedrock, "instance_role", 403),
        (bedrock, "task_role", 403),
        (vertex, "metadata_server", 401),
    ],
)
async def test_t_idn_08_an_endpoint_that_caches_is_asked_again_but_not_stormed(
    build: Build, kind: str, status: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """What the gateway cannot do: the endpoint itself still hands out the rejected credential.
    The documents say so; the gateway asks at a bounded rate until the endpoint rotates it."""
    rig = build(monkeypatch, tmp_path, kind)
    rig.idp.sticky = True
    assert await rig.sent() == "1"
    for _ in range(20):
        rig.answer(status)
        await rig.settled()
        assert await rig.sent() == "1"
    assert rig.idp.issued == 2
    rig.idp.sticky = False  # rotated at last
    clock.moved += PAUSE_SECONDS
    rig.answer(status)
    await rig.settled()
    assert await rig.sent() == "3"


async def turn(n: int) -> None:
    """One turn of the event loop, and one thread round trip in ten.

    A loop that never waits starves the thread that fetches the token (it needs the interpreter
    lock), and the test can then take minutes. Callers can resume during the round trip: what a
    test needs in that gap it delivers with `answer_as_each_flight_lands`."""
    if n % 10:
        await asyncio.sleep(0)
    else:
        await asyncio.to_thread(int)


# --- what other calls rely on --------------------------------------------------------------------


@pytest.mark.parametrize("flood", [401, 403])
@every_adapter
async def test_t_idn_06_a_call_keeps_its_token_until_it_is_sent_whatever_other_calls_are_answered(
    case: Case, flood: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Error answers land in every gap there is: as each fetch ends, before its callers resume,
    and in the turns of the loop, where `prepare` and `translate` would be apart."""
    rig = case.rig(monkeypatch, tmp_path)
    rig.answer_as_each_flight_lands(monkeypatch, flood, case.code)
    calls: list[asyncio.Task[str]] = []
    for _ in range(20):
        calls += [asyncio.create_task(rig.sent()) for _ in range(10)]
        n = 0
        while not all(call.done() for call in calls):
            rig.answer(flood, case.code)
            await turn(n)
            n += 1
    await rig.settled()
    assert [c.exception() for c in calls] == [None] * 200
    assert {c.result() for c in calls} <= {"1", "2"}
    assert rig.idp.issued <= 2  # one fetch, and one replacement at most
    assert threading.get_ident() not in rig.idp.threads  # never asked on the event loop


async def test_t_idn_06_error_answers_never_put_the_aws_chain_on_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """In 0.6.0 a 403 between `prepare` and `translate` made `translate` ask botocore inline: a
    blocking STS or metadata call on the loop whenever the credentials were due for refresh."""
    rig = bedrock(monkeypatch, tmp_path, "assume_role_profile")
    real = RefreshableCredentials.get_frozen_credentials
    threads: list[int] = []

    def asked(self: RefreshableCredentials) -> object:
        threads.append(threading.get_ident())
        return real(self)

    monkeypatch.setattr(RefreshableCredentials, "get_frozen_credentials", asked)
    rig.answer_as_each_flight_lands(monkeypatch, 403, "AccessDeniedException")
    calls = [asyncio.create_task(rig.sent()) for _ in range(10)]
    n = 0
    while not all(call.done() for call in calls):
        rig.answer(403, "AccessDeniedException")
        await turn(n)
        n += 1
    await rig.settled()
    assert threads and threading.get_ident() not in threads


@every_adapter
async def test_t_idn_06_a_bare_403_replaces_nothing_unless_the_provider_rejects_tokens_with_it(
    case: Case, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = case.rig(monkeypatch, tmp_path)
    await rig.sent()
    for _ in range(50):
        rig.answer(403)
        await rig.settled()
    assert rig.idp.issued == (2 if case.build in (bedrock, azure_speech) else 1)


@every_adapter
async def test_t_idn_07_no_call_waits_for_a_replacement(
    case: Case, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = case.rig(monkeypatch, tmp_path)
    assert await rig.sent() == "1"
    gate = Gate()
    rig.idp.on_issue = gate.refresh  # the identity provider hangs
    rig.answer(case.status, case.code)
    assert await asyncio.to_thread(gate.entered.wait, GATE_TIMEOUT_S)
    for _ in range(10):
        assert rig.built() == "1"  # while the replacement is still blocked
        assert await rig.sent() == "1"
    clock.moved += PAUSE_SECONDS
    rig.answer(case.status, case.code)  # a hung replacement is not joined by a second one
    await asyncio.sleep(0)
    assert gate.calls == 1 and not gate.opened.is_set() and not gate.timed_out
    gate.opened.set()
    await rig.settled()
    assert await rig.sent() == "2"


@every_adapter
async def test_t_idn_07_a_failed_replacement_costs_no_call_anything(
    case: Case, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = case.rig(monkeypatch, tmp_path)
    assert await rig.sent() == "1"

    def refuse() -> None:
        raise RuntimeError("the identity provider is down")

    rig.idp.on_issue = refuse
    for _ in range(5):
        rig.answer(case.status, case.code)
        await rig.settled()
        assert await rig.sent() == "1"  # still the token in hand: it may be fine
    assert rig.idp.issued == 1
    asked = len(rig.idp.threads)
    rig.answer(case.status, case.code)
    await rig.settled()
    assert len(rig.idp.threads) == asked  # not asked again within the pause


@every_adapter
async def test_t_idn_07_error_answers_replace_at_most_once_per_pause(
    case: Case, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = case.rig(monkeypatch, tmp_path)
    await rig.sent()
    for _ in range(500):
        rig.answer(case.status, case.code)
        await rig.settled()
    assert rig.idp.issued == 2


def test_a_direct_caller_maps_an_error_without_a_running_loop() -> None:
    def prepared(provider: Provider, dep: Deployment) -> Coroutine[None, None, None]:
        return provider.prepare(dep)

    adapter = Bedrock(clock=clock)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("AWS_ACCESS_KEY_ID", f"{TOKEN}-1")
        mp.setenv("AWS_SECRET_ACCESS_KEY", "fake")
        dep = Deployment("bedrock", BASE_URL, "m", AuthMode.SIGV4, region="eu-west-1")
        asyncio.run(prepared(adapter, dep))
    mapped = adapter.error(
        UpstreamResponse(403, {"x-amzn-ErrorType": "ExpiredTokenException"}, b"")
    )
    assert mapped.deployment_fault  # nothing raised, nothing started


# --- a replacement that cannot do the job of what is in hand --------------------------------------


def google_answers(
    mp: pytest.MonkeyPatch, answer: Callable[[str], object | None]
) -> None:  # over the fake
    under: Callable[..., object] = google.auth.transport.requests.Request()

    class Request:
        def __call__(self, url: str, *args: object, **kwargs: object) -> object:
            given = answer(url)
            return under(url, *args, **kwargs) if given is None else given

    mp.setattr(google.auth.transport.requests, "Request", Request)


@pytest.mark.parametrize("life", [0, 60])
async def test_t_idn_06_a_vertex_replacement_without_life_does_not_take_over(
    life: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = vertex(monkeypatch, tmp_path, "service_account_key")
    assert await rig.sent() == "1"
    short = {"access_token": f"{TOKEN}-9", "expires_in": life}
    google_answers(monkeypatch, lambda url: identity._GoogleResponse(short, "application/json"))
    rig.answer(401)
    await rig.settled()
    assert await rig.sent() == "1"


@pytest.mark.parametrize("kind", ["metadata_server", "external_account"])
async def test_t_idn_06_a_replacement_that_found_no_project_does_not_take_over(
    kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`google.auth.default()` gives no project when the lookup of it fails for an instant."""
    monkeypatch.setattr("google.auth._exponential_backoff.time.sleep", lambda seconds: None)
    rig = vertex(monkeypatch, tmp_path, kind)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")
    down = [False]

    def project(url: str) -> object | None:
        if "project/project-id" in url and down[0]:
            raise google.auth.exceptions.TransportError("down")  # type: ignore[no-untyped-call]
        if "cloudresourcemanager" in url:
            found = identity._GoogleResponse({"projectId": "demo-project"}, "application/json")
            found.status = 503 if down[0] else 200
            return found
        return None

    google_answers(monkeypatch, project)
    first = await rig.sent()
    down[0] = True
    rig.answer(401)
    await rig.settled()
    assert await rig.sent() == first
    down[0] = False  # and the next replacement, whole again, does take over
    clock.moved += PAUSE_SECONDS
    rig.answer(401)
    await rig.settled()
    assert await rig.sent() != first


async def test_t_idn_06_a_replacement_for_another_google_identity_does_not_take_over(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The gcloud login file missing for an instant: ADC would go on to the metadata server."""
    rig = vertex(monkeypatch, tmp_path, "authorized_user")
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS")
    login = tmp_path / "gcloud" / "application_default_credentials.json"
    login.parent.mkdir()
    login.write_text((tmp_path / "adc.json").read_text())
    assert await rig.sent() == "1"
    login.rename(tmp_path / "moved")
    rig.answer(401)
    await rig.settled()
    assert rig.idp.issued == 2  # the metadata server did give a token
    assert await rig.sent() == "1"


@pytest.mark.parametrize(
    "field", ["client_id", "client_email", "account", "project_id", "audience"]
)
async def test_t_idn_06_a_credentials_file_of_another_identity_does_not_take_over(
    field: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kind = identity.google_kind_with(field)
    rig = vertex(monkeypatch, tmp_path, kind)
    if field == "project_id":
        monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")
    first = await rig.sent()
    file = tmp_path / "adc.json"
    file.write_text(identity.other_identity(file.read_text(), field))
    rig.answer(401)
    await rig.settled()
    assert await rig.sent() == first


def test_t_idn_06_another_kind_of_google_credentials_is_another_identity() -> None:
    class Held(FakeCredentials):
        """The same names (none), another kind."""

    assert google_credentials._who(Held()) != google_credentials._who(FakeCredentials())
    assert google_credentials._who(Held()) == google_credentials._who(Held())


async def test_t_idn_06_with_one_azure_credential_kind_a_replacement_cannot_leave_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The documented advice: `AZURE_TOKEN_CREDENTIALS` names one kind, so a metadata endpoint
    that times out at the moment of a 401 does not hand the gateway to the host's `az login`."""
    rig = azure_openai(monkeypatch, tmp_path, "managed_identity_vm")
    az = tmp_path / "az"
    az.write_text(
        f'#!/bin/sh\necho "{{\\"accessToken\\": \\"{TOKEN}-DEV\\", '
        '\\"expires_on\\": 4070908800}"\n'
    )
    az.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("AZURE_TOKEN_CREDENTIALS", "ManagedIdentityCredential")
    monkeypatch.setattr(identity.AzureTransport, "sleep", lambda *_: None, raising=False)
    assert await rig.sent() == "1"

    def timeout() -> None:
        raise ServiceRequestError("timed out")

    rig.idp.on_issue = timeout
    rig.answer(401)
    await rig.settled()
    assert len(rig.idp.threads) > 1  # it was asked again, and failed
    assert await rig.sent() == "1"


async def test_t_idn_06_an_aws_replacement_from_elsewhere_in_the_chain_does_not_take_over(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The credentials file missing while it is rewritten: the chain goes on to the instance
    role, perhaps of another account."""
    file = tmp_path / "keys"
    text = f"[default]\naws_access_key_id = {TOKEN}-0\naws_secret_access_key = fake\n"
    file.write_text(text)
    rig = bedrock(monkeypatch, tmp_path, "instance_role")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(file))
    assert await rig.sent() == "0"
    file.unlink()
    rig.answer(403, "AccessDeniedException")
    await rig.settled()
    assert rig.idp.issued == 1  # the instance role did give keys
    clock.moved += 3600
    assert await rig.sent() == "0"
    file.write_text(text.replace(f"{TOKEN}-0", f"{TOKEN}-7"))  # back, and rotated
    rig.answer(403, "AccessDeniedException")
    await rig.settled()
    assert await rig.sent() == "7"


async def test_t_idn_06_an_aws_replacement_of_another_account_does_not_take_over() -> None:
    given = [AwsCredentials(f"{TOKEN}-1", "fake", None, "assume-role", "000000000000")]
    adapter = Bedrock(lambda: given[-1], clock=clock)
    dep = Deployment("bedrock", BASE_URL, "m", AuthMode.SIGV4, region="eu-west-1")
    rig = Rig(Idp(), adapter, dep, CHAT)
    assert await rig.sent() == "1"
    given.append(AwsCredentials(f"{TOKEN}-2", "fake", None, "assume-role", "111111111111"))
    rig.answer(403)
    await rig.settled()
    assert rig.built() == "1"
    given.append(AwsCredentials(f"{TOKEN}-3", "fake", None, "assume-role", None))
    clock.moved += PAUSE_SECONDS  # an account botocore does not know is not another one
    rig.answer(403)
    await rig.settled()
    assert rig.built() == "3"


@pytest.mark.parametrize(("account", "sent"), [("000000000000", "2"), ("111111111111", "1")])
async def test_t_idn_06_the_account_botocore_read_from_the_file_must_stay_the_same(
    account: str, sent: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def write(number: int, account: str) -> None:
        (tmp_path / "keys").write_text(
            f"[default]\naws_access_key_id = {TOKEN}-{number}\naws_secret_access_key = fake\n"
            f"aws_account_id = {account}\n"
        )

    write(1, "000000000000")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "keys"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    dep = Deployment("bedrock", BASE_URL, "m", AuthMode.SIGV4, region="eu-west-1")
    rig = Rig(Idp(), Bedrock(clock=clock), dep, CHAT)
    assert await rig.sent() == "1"
    write(2, account)
    rig.answer(403, "UnrecognizedClientException")
    await rig.settled()
    assert rig.built() == sent


async def test_t_idn_01_every_scope_is_replaced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = azure_openai(monkeypatch, tmp_path, "client_secret")
    classic = Rig(rig.idp, rig.provider, replace(rig.dep, api_version="2024-10-21"), CHAT)
    assert await rig.sent() == "1" and await classic.sent() == "2"
    rig.answer(401)
    await rig.settled()
    assert {await rig.sent(), await classic.sent()} == {"3", "4"}


async def test_t_idn_08_every_vertex_key_in_use_is_replaced_and_a_retired_one_is_dropped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = vertex(monkeypatch, tmp_path, "service_account_key")
    other = Rig(
        rig.idp, rig.provider,
        replace(rig.dep, credential=identity.google_key("service_account", tmp_path)), CHAT,
    )  # fmt: skip
    assert await rig.sent() == "1" and await other.sent() == "2"
    rig.answer(401)
    await rig.settled()
    assert {await rig.sent(), await other.sent()} == {"3", "4"}
    clock.moved += RETIRED_SECONDS  # `rig`'s key was rotated out
    assert await other.sent() in {"3", "4"}
    other.answer(401)
    await other.settled()
    assert rig.idp.issued == 5  # nobody signs in with the old key any more
    assert isinstance(rig.provider, GoogleProvider)
    tokens = rig.provider._tokens
    assert len(tokens._cache) == 2  # kept while its token could be sent: no answer drops one
    later = datetime.now(UTC) + timedelta(hours=7)
    with_later = type("Later", (datetime,), {"now": classmethod(lambda cls, tz: later)})
    monkeypatch.setattr(google_credentials, "datetime", with_later)
    other.answer(401)
    await other.settled()
    assert len(tokens._cache) == len(tokens._prepared) == 1  # expired: gone, secret included


def expire(rig: Rig) -> None:
    """Every token the adapter holds has expired."""
    assert isinstance(rig.provider, GoogleProvider)
    for creds in rig.provider._tokens._cache.values():
        real = getattr(creds, "inner", creds)  # ADC objects are kept with their project
        vars(real)["expiry"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)


def rotated(rig: Rig, tmp: Path) -> Rig:
    key = identity.google_key("service_account", tmp)
    return Rig(rig.idp, rig.provider, replace(rig.dep, credential=key), CHAT)


async def test_a_vertex_key_is_in_use_for_fifteen_minutes_after_its_last_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = vertex(monkeypatch, tmp_path, "service_account_key")
    other = rotated(rig, tmp_path)
    await rig.sent()
    await other.sent()
    clock.moved += RETIRED_SECONDS - 1
    rig.answer(401)
    await rig.settled()
    assert rig.idp.issued == 4  # both


@pytest.mark.parametrize("when", ["on_a_new_key", "on_a_refresh"])
async def test_a_retired_vertex_key_is_forgotten_without_a_401(
    when: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = vertex(monkeypatch, tmp_path, "service_account_key")
    await rig.sent()
    new = rotated(rig, tmp_path)
    if when == "on_a_refresh":
        await new.sent()
    expire(rig)
    clock.moved += RETIRED_SECONDS
    await new.sent()
    assert isinstance(rig.provider, GoogleProvider)
    tokens = rig.provider._tokens
    assert len(tokens._cache) == len(tokens._prepared) == 1


async def test_idle_application_default_credentials_are_not_looked_up_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Forgotten, they could come back as another identity, for one answer to another key."""
    rig = vertex(monkeypatch, tmp_path, "authorized_user")
    await rig.sent()
    assert isinstance(rig.provider, GoogleProvider)
    (held,) = rig.provider._tokens._cache.values()
    expire(rig)
    clock.moved += RETIRED_SECONDS
    rig.answer(401)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS")  # only the metadata server is left
    await rig.sent()
    assert list(rig.provider._tokens._cache.values()) == [held]


async def test_a_vertex_key_is_not_forgotten_while_a_call_waits_for_its_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = vertex(monkeypatch, tmp_path, "service_account_key")
    gate = Gate()
    rig.idp.on_issue = gate.refresh
    waiting = asyncio.create_task(rig.sent())  # as if it took over 15 minutes
    assert await asyncio.to_thread(gate.entered.wait, GATE_TIMEOUT_S)
    clock.moved += RETIRED_SECONDS
    rig.answer(401)
    gate.opened.set()
    assert await waiting == "1"
    assert threading.get_ident() not in rig.idp.threads  # nothing asked on the event loop


async def test_a_key_whose_refresh_outlasted_it_is_used_not_retired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The refresh ended with nothing to send, and another's 401 came before its caller went on:
    refused, not loaded anew on the event loop."""
    rig = vertex(monkeypatch, tmp_path, "service_account_key")
    gate = Gate()
    rig.idp.on_issue = gate.refresh
    none = {"access_token": f"{TOKEN}-9", "expires_in": -1}

    def late(url: str) -> object:
        gate.refresh()
        return identity._GoogleResponse(none, "application/json")

    google_answers(monkeypatch, late)
    rig.answer_as_each_flight_lands(monkeypatch, 401)  # in the gap after the flight has landed
    waiting = asyncio.create_task(rig.sent())
    assert await asyncio.to_thread(gate.entered.wait, GATE_TIMEOUT_S)
    clock.moved += RETIRED_SECONDS
    gate.opened.set()
    n = 0
    while not waiting.done():
        rig.answer(401)
        await turn(n)
        n += 1
    with pytest.raises(ValueError, match="no Vertex token is ready"):
        await waiting
    assert threading.get_ident() not in gate.threads


async def test_a_replacement_that_lands_after_its_key_was_forgotten_does_not_bring_it_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = vertex(monkeypatch, tmp_path, "service_account_key")
    await rig.sent()
    gate = Gate()
    rig.idp.on_issue = gate.refresh
    rig.answer(401)
    assert await asyncio.to_thread(gate.entered.wait, GATE_TIMEOUT_S)
    rig.idp.on_issue = lambda: None
    expire(rig)
    clock.moved += RETIRED_SECONDS
    new = rotated(rig, tmp_path)
    await new.sent()
    assert isinstance(rig.provider, GoogleProvider)
    tokens = rig.provider._tokens
    assert len(tokens._cache) == 1  # forgotten while the replacement is still under way
    gate.opened.set()
    await rig.settled()
    assert len(tokens._cache) == len(tokens._prepared) == 1


async def test_an_expired_vertex_token_is_refused_and_a_failed_refresh_keeps_one_that_is_not(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T-IDN-09 for Vertex AI, on google-auth's own clock and expiry."""
    rig = vertex(monkeypatch, tmp_path, "service_account_key")
    assert await rig.sent() == "1"
    assert isinstance(rig.provider, GoogleProvider)
    (creds,) = rig.provider._tokens._cache.values()
    now = datetime.now(UTC).replace(tzinfo=None)

    def down() -> None:
        raise ConnectionError("the identity provider is down")

    rig.idp.on_issue = down
    vars(creds)["expiry"] = now + timedelta(minutes=2)  # due for refresh, still good
    assert not creds.valid
    for _ in range(5):
        assert await rig.sent() == "1"
    assert len(rig.idp.threads) == 2  # tried once, not on every call
    vars(creds)["expiry"] = now - timedelta(seconds=1)
    with pytest.raises(ValueError, match="no Vertex token is ready"):
        rig.built()  # never sent, and never fetched on the event loop
    assert len(rig.idp.threads) == 2
    with pytest.raises(ConnectionError):
        await rig.sent()


# --- a hung identity endpoint ---------------------------------------------------------------------


async def test_t_idn_07_hung_replacements_leave_the_worker_threads_to_the_ledger_and_dns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One answer, seven keys, a default executor of two workers and an endpoint that hangs."""
    rig = vertex(monkeypatch, tmp_path, "service_account_key")
    key = json.loads(rig.dep.credential)
    for n in range(7):
        credential = json.dumps(key | {"client_email": f"fake{n}@example.test"})
        rig.dep = replace(rig.dep, credential=credential)
        await rig.sent()
    gate = Gate()
    rig.idp.on_issue = gate.refresh
    with ThreadPoolExecutor(2) as pool:
        # As asyncio.to_thread picks it: the executor the SQLite ledger shares.
        monkeypatch.setattr(asyncio, "to_thread", partial(in_pool, pool))
        rig.answer(401)
        entered = asyncio.get_running_loop().run_in_executor(
            None, gate.entered.wait, GATE_TIMEOUT_S
        )
        assert await entered
        for _ in range(4):
            assert await asyncio.to_thread(lambda: "ran") == "ran"
        assert not gate.opened.is_set() and not gate.timed_out
        gate.opened.set()
        await rig.settled()
    assert gate.calls == 7  # one at a time, and all of them


async def in_pool[R](pool: ThreadPoolExecutor, work: Callable[[], R]) -> R:
    return await asyncio.get_running_loop().run_in_executor(pool, work)


def test_t_idn_07_a_hung_replacement_does_not_hold_the_process_at_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gate = Gate()

    async def main() -> None:
        rig = azure_openai(monkeypatch, tmp_path, "client_secret")
        await rig.sent()
        rig.idp.on_issue = gate.refresh
        rig.answer(401)
        assert await asyncio.to_thread(gate.entered.wait, GATE_TIMEOUT_S)

    died: list[object] = []
    monkeypatch.setattr(threading, "excepthook", died.append)
    asyncio.run(main())  # returns while the replacement is still blocked
    assert not gate.opened.is_set() and not gate.timed_out
    hung = [t for t in threading.enumerate() if t.name == "spendgate-replace"]
    assert hung and all(t.daemon for t in hung)  # nor does the interpreter wait for it
    gate.opened.set()
    for thread in hung:
        thread.join(GATE_TIMEOUT_S)  # its loop is closed: it ends without a word
        assert not thread.is_alive()
    assert not died
