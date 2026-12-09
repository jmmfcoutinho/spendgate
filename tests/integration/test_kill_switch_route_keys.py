"""A model kill switch named the way the client names the model stops it (M-49, ADR-0059).

A LiteLLM app sends `anthropic/claude-sonnet-5-5`; the route of that key is priced as
`openai/anthropic/claude-sonnet-5-5` (ADR-0057). `anthropic/claude-sonnet-5-5` is also a bundled
catalog id, so the admin API accepts a model switch on it. It stops every call of the model that
route serves, under any of its names, and the calls already in flight, streamed or buffered (M-31).
"""

import asyncio
from pathlib import Path

import httpx

from spendgate.core.outcomes import Outcome
from spendgate.core.policy import KillTarget
from tests.integration.harness import CHAT, async_test, open_stack, wait_until
from tests.integration.stream_rig import AsgiCall, chat_chunk
from tests.integration.test_admin_spend_room import BASE
from tests.integration.test_admin_support import Admin, open_admin
from tests.integration.test_gateway_stream_stops import beat, engage
from tests.integration.test_gateway_streaming import gated, settled_once
from tests.integration.test_kill_in_flight import Held
from tests.integration.test_route_names import LITELLM, PRICES, ROUTES

ROUTE_KEY = "anthropic/claude-sonnet-5-5"
CATALOG_ID = "openai/anthropic/claude-sonnet-5-5"
# A second route key to the same model, as an operator may add.
MODELS = (
    ROUTES
    + f"""\
  sonnet:
    catalog_id: {CATALOG_ID}
    deployments: [{{provider: openai, base_url: "{LITELLM}"}}]
"""
)
NAMES = (ROUTE_KEY, "sonnet", CATALOG_ID)  # every name a client can send for the model
# A route of two deployments: a stop shows as the failover that never happens (M-31).
SECOND = "https://litellm-b.upstream.test"
PAIRED = (
    MODELS
    + f"""\
  pair:
    catalog_id: {CATALOG_ID}
    deployments:
      - {{provider: openai, base_url: "{LITELLM}"}}
      - {{provider: openai, base_url: "{SECOND}"}}
"""
)


async def chat(a: Admin, model: str) -> int:
    body = {"model": model, "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
    return (await a.stack.post(CHAT, body)).status_code


@async_test
async def test_t_kil_15_m49_a_model_switch_on_the_route_key_a_client_sends_stops_the_model(
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path, models=MODELS, catalog_override=PRICES) as a:
        assert await chat(a, ROUTE_KEY) == 200
        body = {"target_kind": "model", "target_ref": ROUTE_KEY, "reason": "runaway"}
        made = await a.ok("POST", f"{BASE}/kill-switches", 201, json=body)
        sent = len(a.stack.fake.requests)
        for name in NAMES:
            assert await chat(a, name) == 503, name
        assert len(a.stack.fake.requests) == sent  # nothing reached the proxy
        assert await chat(a, "gemini/gemini-3.1-pro-preview") == 200  # another model goes on
        await a.ok("DELETE", f"{BASE}/kill-switches/{made['id']}", 204)
        for name in NAMES:
            assert await chat(a, name) == 200, name


@async_test
async def test_t_kil_15_m49_m31_a_model_switch_on_the_route_key_ends_an_open_stream(
    tmp_path: Path,
) -> None:
    async with gated(tmp_path, models=MODELS, catalog_override=PRICES) as (s, up):
        body = {
            "model": "sonnet", "max_tokens": 100, "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        }  # fmt: skip
        call = await AsgiCall(s.app, CHAT, body, s.secret).start()
        up.streams[0].put(chat_chunk("a"))
        assert await call.chunk() == chat_chunk("a")
        await engage(s, KillTarget.MODEL, ROUTE_KEY)
        await beat(s)
        text = (await call.read_all()).decode()
        assert "kill switch" in text and '"error"' in text
        await call.finish()
        assert up.streams[0].closed
        await settled_once(s, Outcome.STREAM_BROKEN, s.observer.held[0].hold.nano)


@async_test
async def test_t_kil_15_m49_m31_a_model_switch_on_the_route_key_stops_a_buffered_call_in_flight(
    tmp_path: Path,
) -> None:
    """The call, sent as `pair`, is with the proxy when the switch on another name of its model is
    engaged: it finishes from what comes back (a 429, free) and tries no other deployment."""
    up = Held(first=429)
    sender = httpx.AsyncClient(transport=up)
    kwargs: dict[str, object] = {"sender": sender}
    async with open_stack(
        tmp_path, models=PAIRED, catalog_override=PRICES, pipeline_kwargs=kwargs
    ) as s:
        task = asyncio.ensure_future(s.chat("pair"))
        await wait_until(lambda: len(up.hosts) == 1)
        await engage(s, KillTarget.MODEL, ROUTE_KEY)
        await beat(s)
        assert not task.done()
        up.go.set()
        r = await asyncio.wait_for(task, 5)
        assert r.status_code == 503 and r.json()["error"]["code"] == "kill_switch"
        assert up.hosts == ["litellm.upstream.test"]  # the second deployment is never asked
        assert await s.totals() == (0, 0)
