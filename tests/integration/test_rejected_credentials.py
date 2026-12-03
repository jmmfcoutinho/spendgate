"""One key's 401 and 403 answers never cost another key's Azure call (ADR-0038).

The whole gateway over the real `DefaultAzureCredential` (HTTP faked). In 0.6.0 each 401 or 403
emptied the token cache, and a call that had just waited for a token found none and got a 500.
"""

import asyncio
import json
import threading
from pathlib import Path

import pytest

from spendgate.core.outcomes import Outcome
from spendgate.providers.azure_openai import AzureOpenAIProvider
from spendgate.providers.port import UpstreamResponse
from tests.fakes import Script, identity
from tests.fakes.identity import TOKEN, Idp
from tests.integration.harness import CHAT, MODELS, Stack, async_test, open_stack
from tests.integration.uploads import second_key

# Azure's own host: a 401 from any other may follow billed work and costs the hold (M-28).
AZURE = """\
  azure:
    catalog_id: azure_openai/gpt-6-luna
    deployments:
      - {provider: azure_openai, base_url: "https://a.openai.azure.com", auth: bearer_token,
         credential: entra}
"""
DENIED = Script(status=403, body=json.dumps({"error": {"code": "x", "message": "no"}}).encode())
REVOKED = Script(status=401, body=json.dumps({"error": {"code": "401", "message": "x"}}).encode())


async def call(s: Stack, key: str) -> int:
    body = {"model": "azure", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}
    return (await s.post(CHAT, body, key=key)).status_code


def azure(mp: pytest.MonkeyPatch, tmp: Path) -> Idp:
    idp = Idp()
    identity.clean_env(mp, tmp)
    identity.set_env(mp, identity.azure_env("client_secret", tmp))
    identity.use_azure(mp, idp)
    return idp


async def settled(provider: AzureOpenAIProvider) -> None:
    while flights := set(provider._tokens._refreshes._flights.values()):
        await asyncio.wait(flights)
        await asyncio.sleep(0)


@pytest.mark.parametrize("status", [401, 403])
@async_test
async def test_t_idn_06_one_keys_rejections_never_cost_another_keys_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """A rejection arrives on every turn of the loop while another key's calls are served."""
    idp = azure(monkeypatch, tmp_path)
    provider = AzureOpenAIProvider()
    async with open_stack(
        tmp_path, models=MODELS + AZURE, providers={"azure_openai": provider}
    ) as s:
        victim = await second_key(s)
        calls = [asyncio.create_task(call(s, victim)) for _ in range(8)]
        while not all(c.done() for c in calls):
            provider.error(UpstreamResponse(status, {}, b"{}"))
            # Not `sleep(0)`: a loop that never waits can starve the ledger's thread past the hold's
            # deadline on a slow machine, and the call is then refused for that.
            await asyncio.to_thread(int)
        assert [c.result() for c in calls] == [200] * 8
        assert idp.issued <= 2
        await settled(provider)


@async_test
async def test_a_403_of_one_key_leaves_the_token_and_the_breaker_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idp = azure(monkeypatch, tmp_path)
    async with open_stack(tmp_path, models=MODELS + AZURE) as s:
        victim = await second_key(s)
        for _ in range(10):
            s.fake.enqueue(DENIED)
            assert await call(s, s.secret) == 502
            assert await call(s, victim) == 200
        assert idp.issued == 1
        sent = {r.headers["authorization"] for r in s.fake.requests}
        assert sent == {f"Bearer {TOKEN}-1"}


@async_test
async def test_a_revoked_token_is_replaced_and_calls_recover_without_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    azure(monkeypatch, tmp_path)
    provider = AzureOpenAIProvider()
    async with open_stack(
        tmp_path, models=MODELS + AZURE, providers={"azure_openai": provider}
    ) as s:
        s.fake.enqueue(REVOKED)
        assert await call(s, s.secret) == 502
        await settled(provider)
        assert await call(s, s.secret) == 200
        sent = [r.headers["authorization"] for r in s.fake.requests]
        assert sent == [f"Bearer {TOKEN}-1", f"Bearer {TOKEN}-2"]
        assert [a.outcome for a in s.observer.attempts] == [Outcome.CLIENT_ERROR, Outcome.OK]


@async_test
async def test_m13_a_401_stays_free_when_no_replacement_thread_can_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process at its thread limit. Raised while the answer is mapped, it booked the full hold."""
    azure(monkeypatch, tmp_path)
    real = threading.Thread.start

    def start(self: threading.Thread) -> None:
        if self.name == "spendgate-replace":
            raise RuntimeError("can't start new thread")
        real(self)

    async with open_stack(tmp_path, models=MODELS + AZURE) as s:
        monkeypatch.setattr(threading.Thread, "start", start)
        s.fake.enqueue(REVOKED)
        assert await call(s, s.secret) == 502
        assert await s.totals() == (0, 0)
        assert [a.outcome for a in s.observer.attempts] == [Outcome.CLIENT_ERROR]
        assert await call(s, s.secret) == 200
