"""The Entra token cache shared by both Azure adapters (pen test SG-PT-15, issue #140).

T-IDN-02 `translate` never asks the token source; T-IDN-03 a token whose expiry is not in the future
is refused and nothing is sent; T-IDN-04 a short-lived token is reused for half its lifetime;
T-IDN-05 concurrent calls fetch once; T-IDN-09 a failed refresh costs no call a token that has not
expired. The clock is injected and the credential is a fake: no network, no sleep. What a 401 does
(T-IDN-01) is tested with the real azure-identity, in test_rejected_credentials.py.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

import pytest

from spendgate.providers import azure_openai_auth
from spendgate.providers.azure_openai import AzureOpenAIProvider
from spendgate.providers.azure_openai_auth import (
    REFRESH_MARGIN_SECONDS,
    EntraTokens,
    ExpiredTokenError,
    TokenNotReadyError,
)
from spendgate.providers.azure_speech import AzureSpeech
from spendgate.providers.port import (
    AuthMode,
    CleanRequest,
    Deployment,
    Provider,
    UpstreamResponse,
)
from spendgate.providers.refresh import PAUSE_SECONDS
from tests.contract.providers.azure_speech.helpers import deployment as speech_deployment
from tests.contract.providers.azure_speech.helpers import request as speech_request
from tests.fakes import BASE_URL
from tests.fakes.gate import GATE_TIMEOUT_S, Gate

pytestmark = pytest.mark.anyio

TOKEN = "fake-entra-token"  # noqa: S105  # pragma: allowlist secret
START = 1_000_000.0
SDK_RETRY_SECONDS = 30  # azure-identity's DEFAULT_TOKEN_REFRESH_RETRY_DELAY
CHAT = CleanRequest(
    "/v1/chat/completions",
    "gateway-name",
    {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 5},
    output_ceiling=5,
)


@dataclass(frozen=True)
class Token:
    token: str
    expires_on: int


@dataclass
class Source:
    """A fake Entra credential on the test's clock, with azure-identity's own cache rules: a token
    is handed out again until 5 minutes before it expires, and for 30 s after it was requested
    while it is unexpired. (A fake without a cache made T-IDN-01 pass for the wrong reason.)"""

    now: list[float] = field(default_factory=lambda: [START])
    lifetime: float = 3600
    gate: Gate | None = None
    calls: int = 0
    issued: int = 0
    requested: float = 0.0
    held: Token | None = None
    down: bool = False

    def clock(self) -> float:
        return self.now[0]

    def get_token(self, *scopes: str) -> Token:
        if self.gate is not None:
            self.gate.refresh()
        self.calls += 1
        held, now = self.held, self.now[0]
        if held is not None and (
            held.expires_on - now > REFRESH_MARGIN_SECONDS
            or (now - self.requested < SDK_RETRY_SECONDS and held.expires_on > now)
        ):
            return held
        if self.down:
            raise ConnectionError("the identity endpoint is down")
        self.issued, self.requested = self.issued + 1, now
        self.held = Token(f"{TOKEN}-{self.issued}", int(now + self.lifetime))
        return self.held


type Case = tuple[Provider, Deployment, CleanRequest]


def openai(src: Source) -> Case:
    dep = Deployment("azure_openai", BASE_URL, "prod-alpha", AuthMode.BEARER_TOKEN)
    return AzureOpenAIProvider(credential=src, clock=src.clock), dep, CHAT


def speech(src: Source) -> Case:
    adapter = AzureSpeech(src.get_token, clock=src.clock)
    return adapter, speech_deployment(auth=AuthMode.BEARER_TOKEN), speech_request()


CASES = [openai, speech]


def bearer(provider: Provider, dep: Deployment, req: CleanRequest) -> str:
    return provider.translate(req, dep).headers["Authorization"].removeprefix("Bearer ")


@pytest.mark.parametrize("build", CASES, ids=lambda b: b.__name__)
async def test_an_error_answer_keeps_the_token(build: Callable[[Source], Case]) -> None:
    src = Source()
    provider, dep, req = build(src)
    await provider.prepare(dep)
    for status in (400, 401, 403, 404, 429, 500):
        provider.error(UpstreamResponse(status, {}, b""))
        assert bearer(provider, dep, req) == f"{TOKEN}-1"  # no window between the two steps
    await provider.prepare(dep)
    assert bearer(provider, dep, req) == f"{TOKEN}-1"


@pytest.mark.parametrize("build", CASES, ids=lambda b: b.__name__)
async def test_t_idn_02_translate_never_calls_the_token_source(
    build: Callable[[Source], Case],
) -> None:
    src = Source()
    provider, dep, req = build(src)
    with pytest.raises(TokenNotReadyError):
        provider.translate(req, dep)  # no `prepare`: fail closed, not a fetch on the loop
    assert src.calls == 0
    await provider.prepare(dep)
    src.now[0] += src.lifetime  # expired, and no `prepare` since
    with pytest.raises(TokenNotReadyError):
        provider.translate(req, dep)
    assert src.calls == 1


@pytest.mark.parametrize("left", [0, -60])
@pytest.mark.parametrize("build", CASES, ids=lambda b: b.__name__)
async def test_t_idn_03_an_expired_token_from_the_source_is_refused_nothing_is_sent(
    build: Callable[[Source], Case], left: float
) -> None:
    src = Source(lifetime=left)  # clock skew or a broken identity endpoint
    provider, dep, req = build(src)
    with pytest.raises(ExpiredTokenError):
        await provider.prepare(dep)  # the pipeline answers internal_error and logs the class
    with pytest.raises(TokenNotReadyError):
        provider.translate(req, dep)  # never cached: no request is built, none is sent
    assert src.calls == 1  # refused once, not fetched again inline
    with pytest.raises(ExpiredTokenError):
        await provider.prepare(dep)  # the next call asks again
    src.lifetime = 3600
    await provider.prepare(dep)  # and recovers once the source is sound
    assert bearer(provider, dep, req) == f"{TOKEN}-3"


@pytest.mark.parametrize("build", CASES, ids=lambda b: b.__name__)
async def test_t_idn_04_a_short_lived_token_is_reused_for_half_its_lifetime(
    build: Callable[[Source], Case],
) -> None:
    src = Source(lifetime=200)  # under the 300 s margin: it used to be fetched on every call
    provider, dep, req = build(src)
    for _ in range(5):
        await provider.prepare(dep)
        bearer(provider, dep, req)
    src.now[0] = START + 99
    await provider.prepare(dep)
    assert bearer(provider, dep, req) == f"{TOKEN}-1"
    src.now[0] = START + 100  # half way: refreshed
    await provider.prepare(dep)
    assert bearer(provider, dep, req) == f"{TOKEN}-2"
    assert src.calls == 2


@pytest.mark.parametrize("build", CASES, ids=lambda b: b.__name__)
async def test_a_long_lived_token_is_refreshed_at_the_five_minute_margin(
    build: Callable[[Source], Case],
) -> None:
    src = Source(lifetime=3600)
    provider, dep, req = build(src)
    await provider.prepare(dep)
    src.now[0] = START + 3600 - REFRESH_MARGIN_SECONDS - 1
    await provider.prepare(dep)
    assert src.calls == 1
    src.now[0] = START + 3600 - REFRESH_MARGIN_SECONDS
    await provider.prepare(dep)
    assert bearer(provider, dep, req) == f"{TOKEN}-2"


@pytest.mark.parametrize("build", CASES, ids=lambda b: b.__name__)
async def test_t_idn_05_concurrent_calls_still_fetch_once(
    build: Callable[[Source], Case],
) -> None:
    gate = Gate()
    src = Source(lifetime=200, gate=gate)
    provider, dep, req = build(src)

    async def open_once_entered() -> None:
        assert await asyncio.to_thread(gate.entered.wait, GATE_TIMEOUT_S)
        gate.opened.set()

    await asyncio.gather(*(provider.prepare(dep) for _ in range(8)), open_once_entered())
    assert gate.calls == 1  # a short-lived token: one fetch for the burst
    assert {bearer(provider, dep, req) for _ in range(3)} == {f"{TOKEN}-1"}


@pytest.mark.parametrize("build", CASES, ids=lambda b: b.__name__)
async def test_t_idn_09_a_failed_refresh_costs_no_call_a_token_that_has_not_expired(
    build: Callable[[Source], Case],
) -> None:
    src = Source(lifetime=3600)
    provider, dep, req = build(src)
    await provider.prepare(dep)
    src.now[0] = START + 3600 - REFRESH_MARGIN_SECONDS  # due for refresh, 5 minutes left
    src.down = True
    for _ in range(50):
        await provider.prepare(dep)
        assert bearer(provider, dep, req) == f"{TOKEN}-1"
    assert src.calls == 2  # one failed fetch, not one per call
    src.now[0] += PAUSE_SECONDS
    await provider.prepare(dep)
    assert src.calls == 3
    src.now[0] = START + 3600  # expired: fail closed, never sent
    with pytest.raises(ConnectionError):
        await provider.prepare(dep)
    with pytest.raises(TokenNotReadyError):
        provider.translate(req, dep)
    src.down = False
    await provider.prepare(dep)  # with nothing to send, the next call asks at once
    assert bearer(provider, dep, req) == f"{TOKEN}-2"


@pytest.mark.parametrize("build", CASES, ids=lambda b: b.__name__)
async def test_t_idn_09_an_expired_token_from_the_source_costs_no_call_the_one_it_has(
    build: Callable[[Source], Case],
) -> None:
    src = Source(lifetime=3600)
    provider, dep, req = build(src)
    await provider.prepare(dep)
    src.now[0] = START + 3600 - REFRESH_MARGIN_SECONDS
    src.lifetime = -1  # the identity endpoint breaks inside the margin
    await provider.prepare(dep)
    assert bearer(provider, dep, req) == f"{TOKEN}-1"


async def test_t_idn_01_later_refreshes_ask_the_new_credential_not_the_one_it_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [START]
    made = [Source(now), Source(now, lifetime=200, issued=8)]
    monkeypatch.setattr(azure_openai_auth, "default_credential", lambda: made.pop(0))
    tokens = EntraTokens(clock=lambda: now[0])
    await tokens.prepare("s")
    await asyncio.to_thread(tokens.fetch, "s", replace=True)
    now[0] += 100  # due again; the replaced credential would still hand out the rejected token
    await tokens.prepare("s")
    assert tokens.ready("s") == f"{TOKEN}-10"


async def test_t_idn_04_an_ordinary_refresh_takes_a_token_a_replacement_would_refuse() -> None:
    src = Source(lifetime=PAUSE_SECONDS)
    tokens = EntraTokens(src, clock=src.clock)
    await tokens.prepare("s")
    assert tokens.ready("s") == f"{TOKEN}-1"


@pytest.mark.parametrize("fault", ["down", "expired", "short"])
async def test_t_idn_06_a_replacement_that_gave_no_lasting_token_takes_nothing_over(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [START]
    broken = Source(now, down=fault == "down", issued=8)
    broken.lifetime = {"expired": -1, "short": PAUSE_SECONDS}.get(fault, 3600)
    made = [Source(now), broken]
    monkeypatch.setattr(azure_openai_auth, "default_credential", lambda: made.pop(0))
    tokens = EntraTokens(clock=lambda: now[0])
    await tokens.prepare("s")
    with pytest.raises((ConnectionError, ExpiredTokenError)):
        await asyncio.to_thread(tokens.fetch, "s", replace=True)
    assert tokens.ready("s") == f"{TOKEN}-1"
    now[0] = START + 3600 - REFRESH_MARGIN_SECONDS
    await tokens.prepare("s")  # by the credential that works, not the one that does not
    assert tokens.ready("s") == f"{TOKEN}-2"


async def test_a_refresh_overtaken_by_a_replacement_does_not_put_the_old_token_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = Gate()
    old, new = Source(lifetime=200), Source(lifetime=3600, issued=8)
    made = [old, new]
    monkeypatch.setattr(azure_openai_auth, "default_credential", lambda: made.pop(0))
    tokens = EntraTokens(clock=lambda: old.now[0])
    await tokens.prepare("s")
    old.now[0] += 100  # due for refresh
    old.gate = gate
    refreshing = asyncio.create_task(tokens.prepare("s"))
    assert await asyncio.to_thread(gate.entered.wait, GATE_TIMEOUT_S)
    new.now = old.now
    await asyncio.to_thread(tokens.fetch, "s", replace=True)  # the replacement lands first
    gate.opened.set()
    await refreshing
    assert tokens.ready("s") == f"{TOKEN}-9"
