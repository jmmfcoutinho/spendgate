"""The half-open place (T-BRK, ADR-0043) where a call also meets a money or scope rule.

What a call is charged and what it tells the breaker are decided apart. Here both happen at once: a
stream whose hold was swept or whose period is full (M-04, M-22), speech held at its entry's ceiling
(M-26), and a key the ledger refuses (M-24), which must not touch the place it never had.
"""

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from spendgate.core.budgets import Period, ScopeKind
from spendgate.core.health import DeploymentHealth, HealthState
from spendgate.core.outcomes import Outcome, ReservationState
from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.key_types import KeySpec
from spendgate.ledger.port import MoneyLedger, ScopeRow
from spendgate.ledger.sql import Flow, Value, q
from tests.fakes import FakeUsage
from tests.fakes.ledger import MoneyLedgerProxy
from tests.integration.harness import (
    CHAT,
    MODELS,
    NOW_MS,
    Stack,
    async_test,
    open_stack,
    usd,
    wait_until,
)
from tests.integration.stream_rig import AsgiCall, GatedStream, chat_chunk, chat_usage
from tests.integration.test_breaker_streams import (
    BROKE,
    BUFFERED,
    KEPT,
    STREAMED,
    End,
    Upstream,
    client_leaves,
    close_bug,
    cut,
    half_open,
    over_a_limit,
    relay_bug,
    served,
)
from tests.integration.test_gateway_stream_stops import SESSION
from tests.integration.test_late_settle_cost import LEASE_MS
from tests.integration.test_output_ceiling import TTS_ROUTE
from tests.integration.test_output_ceiling import TTS_TOKENS as SPEECH_ENTRY

TOP = 2**63 - 1
SPEECH: dict[str, object] = {"model": "tts-tokens", "input": "hello", "voice": "alloy"}
CEILING_NANO = (
    2000 * 12_000
)  # the entry's limit at its price: what a key's own ceiling cannot lower


@asynccontextmanager
async def gateway(tmp_path: Path, **kw: object) -> AsyncIterator[tuple[Stack, Upstream, str]]:
    """A gateway and a second key on another org, so that a budget of the first cannot refuse it."""
    up = Upstream()
    client = httpx.AsyncClient(transport=up)
    async with open_stack(tmp_path, pipeline_kwargs={"sender": client}, **kw) as s:  # type: ignore[arg-type]
        org = await s.ledger.create_scope(ScopeKind.ORG, "other", None, now=NOW_MS)
        await s.ledger.create_budget(org.id, Period.NONE, usd("10"), now=NOW_MS)
        made = await s.keys.create_key(KeySpec(org.id, "victim"), actor="test", now=NOW_MS)
        yield s, up, made.secret
    await client.aclose()


def health_of(s: Stack, alias: str = "alpha-one") -> DeploymentHealth:
    (target,) = s.pipeline._router.targets(alias)
    return target.shared.health


def heard(s: Stack) -> tuple[int, int]:
    """(good, bad) results in the failure window."""
    health = health_of(s)
    return health._good, health._bad


def raw(tmp_path: Path, statement: str, *params: object) -> None:
    with sqlite3.connect(tmp_path / "ledger.db") as conn:
        conn.execute(statement, params)
    conn.close()


async def start(s: Stack, up: Upstream, key: str | None = None) -> tuple[AsgiCall, GatedStream]:
    call = await AsgiCall(s.app, CHAT, STREAMED, key or s.secret).start()
    assert call.status == 200
    up.streams[-1].put(chat_chunk("a"))
    assert await call.chunk() == chat_chunk("a")
    return call, up.streams[-1]


# --- a late or cut stream --------------------------------------------------------------------


# Endings that a swept hold cannot also have: they end it by its lease, or need a session.
LATE: list[End] = [
    e for e in KEPT + BROKE
    if e.__name__ not in {"lease_expiring", "session_time", "lease_lost", "renewal_failed"}
]  # fmt: skip


@pytest.mark.parametrize("end", LATE)
@async_test
async def test_t_brk_03_m04_m22_a_probes_stream_swept_into_a_full_period_is_one_result(
    tmp_path: Path, end: End
) -> None:
    """The probe is a stream; its hold is swept, and fills its period, while it runs."""
    async with gateway(tmp_path) as (s, up, victim):
        await half_open(s, up)
        call, stream = await start(s, up)
        assert health_of(s).state is HealthState.CLOSED and heard(s) == (1, 0)
        raw(tmp_path, "UPDATE budget_periods SET spent_nano = ?", TOP - 1)
        swept = await s.ledger.sweep_expired(s.clock.now() + LEASE_MS + 1)
        assert len(swept.expired) == len(swept.full) == 1
        await end(s, call, stream)
        await s.pipeline.drain()
        assert heard(s) == ((0, 1) if end in BROKE else (1, 0))
        assert health_of(s)._probe is None
        held = s.observer.held[-1]
        res = await s.ledger.get_reservation(held.request_id)
        assert res is not None and res.state is ReservationState.EXPIRED
        assert res.charged_nano == held.hold.nano == s.observer.settled[-1].charged.nano
        assert await s.totals() == (TOP, 0)
        assert (await s.post(CHAT, BUFFERED)).status_code == 402  # the full budget, no deployment
        assert await served(s, up, victim)


@pytest.mark.parametrize("end", [cut, over_a_limit, relay_bug, close_bug, client_leaves])
@async_test
async def test_t_brk_03_m22_a_cut_stream_whose_usage_fills_the_period_is_one_result(
    tmp_path: Path, end: End
) -> None:
    """Final usage was seen, so it is the charge (M-13); it does not fit, so the period is full and
    the call is flagged. The breaker hears of the ending only."""
    async with gateway(tmp_path) as (s, up, victim):
        await half_open(s, up)
        raw(tmp_path, "UPDATE budget_periods SET spent_nano = 10000000")
        call, stream = await start(s, up)
        entry = next(e for e in s.settings.catalog.entries() if e.id == "openai/gpt-6-luna")
        assert entry.meters.output_per_mtok is not None
        tokens = int(TOP / (entry.meters.output_per_mtok * 1000)) - 1
        stream.put(chat_usage(FakeUsage(input_tokens=1, output_tokens=tokens)))
        (body,) = s.pipeline._leases.open()
        await wait_until(lambda: body._live.relay.usage() is not None)  # type: ignore[attr-defined]
        await end(s, call, stream)
        await s.pipeline.drain()
        event = s.observer.settled[-1]
        assert event.charged.nano > TOP - 10**6 and event.review_required
        assert await s.totals() == (TOP, 0)
        assert heard(s) == ((0, 1) if end is cut else (1, 0))
        (row,) = await s.ledger.get_calls(event.request_id)
        assert row.charged_nano == event.charged.nano and row.review_required_at is not None
        assert row.outcome is (Outcome.CANCELLED if end is client_leaves else Outcome.STREAM_BROKEN)
        assert await served(s, up, victim)


@pytest.mark.parametrize("end", [cut, client_leaves])
@async_test
async def test_t_brk_03_m24_a_stream_whose_chain_is_damaged_meanwhile_still_tells_and_settles(
    tmp_path: Path, end: End
) -> None:
    """The room for the cost comment cannot be read any more: that is a number not shown, and
    neither the settlement nor what the breaker hears depends on it."""
    cuts: list[CutChain] = []

    def wrap(ledger: MoneyLedger) -> MoneyLedger:
        cuts.append(CutChain(ledger))
        return cuts[0]

    async with gateway(tmp_path, wrap_ledger=wrap) as (s, up, victim):
        await half_open(s, up)
        spent = (await s.totals())[0]
        call, stream = await start(s, up)
        cuts[0].on = True
        s.clock.advance(ms=1)
        s.pipeline._closer._chains.clear()
        await end(s, call, stream)
        await s.pipeline.drain()
        assert await s.totals() == (spent + s.observer.held[-1].hold.nano, 0)
        assert heard(s) == ((0, 1) if end is cut else (1, 0))
        cuts[0].on = False
        assert await served(s, up, victim)


# --- speech held at its entry's ceiling ------------------------------------------------------


@asynccontextmanager
async def speaking(tmp_path: Path, entry: str) -> AsyncIterator[tuple[Stack, Upstream, str, str]]:
    models = MODELS + TTS_ROUTE
    async with gateway(tmp_path, models=models, catalog_override=entry) as (s, up, victim):
        spec = KeySpec(s.scope.id, "capped", max_output_tokens=10)
        capped = (await s.keys.create_key(spec, actor="test", now=NOW_MS)).secret
        up.answer = b"\0"
        up.down = True
        for _ in range(5):
            assert (await s.post("/v1/audio/speech", SPEECH, key=victim)).status_code == 502
        up.down = False
        s.clock.advance(seconds=6)
        yield s, up, capped, victim


async def say(s: Stack, key: str) -> int:
    return (await s.post("/v1/audio/speech", SPEECH, key=key)).status_code


@pytest.mark.parametrize("end", ["oversize", "cancelled", "broken"])
@async_test
async def test_t_brk_02_m26_a_speech_probe_is_charged_its_ceiling_and_gives_its_place_back(
    tmp_path: Path, end: str
) -> None:
    async with speaking(tmp_path, SPEECH_ENTRY) as (s, up, capped, victim):
        health = health_of(s, "tts-tokens")
        if end == "oversize":
            up.answer = b"\0" * (64 * 1024 * 1024 + 1)
            assert await say(s, capped) == 502
        elif end == "broken":
            up.down = True
            assert await say(s, capped) == 502
        else:
            up.raises = asyncio.CancelledError()  # type: ignore[assignment]
            with pytest.raises(asyncio.CancelledError):
                await say(s, capped)
            await s.pipeline.drain()
        up.answer, up.down, up.raises = b"\0", False, None
        hold = s.observer.held[-1].hold.nano
        assert hold > CEILING_NANO and await s.totals() == (hold, 0)
        assert health._probe is None
        reopened = end == "broken"
        assert health.state is (HealthState.OPEN if reopened else HealthState.HALF_OPEN)
        assert await say(s, victim) == (503 if reopened else 200)


@async_test
async def test_t_brk_01_m22_m26_a_held_ceiling_that_does_not_fit_takes_no_place(
    tmp_path: Path,
) -> None:
    """Refused by the budget before a deployment is picked, so there is no probe to end."""
    async with speaking(tmp_path, SPEECH_ENTRY) as (s, up, capped, victim):
        raw(tmp_path, "UPDATE budgets SET cap_nano = ? WHERE id = ?", TOP, s.budget.id)
        raw(tmp_path, "INSERT INTO budget_periods (budget_id, period_start, spent_nano, held_nano, "
            "overrun_nano, excess_nano, calls_count) VALUES (?, 0, ?, 0, 0, 0, 0)",
            s.budget.id, TOP - CEILING_NANO)  # fmt: skip
        sent, health = up.calls, health_of(s, "tts-tokens")
        for _ in range(3):
            assert await say(s, capped) == 402
        assert up.calls == sent and health._probe is None and health._placed_at is None
        assert await say(s, victim) == 200 and health.state is HealthState.CLOSED


# --- a key the ledger refuses ----------------------------------------------------------------


class CutChain(MoneyLedgerProxy):
    """Once `on`, every scope read outside a transaction has a parent that is not there, and a
    session cannot be read at all (the clock its stream is watched with)."""

    def __init__(self, inner: MoneyLedger) -> None:
        super().__init__(inner)
        self.on = False

    async def get_scope(self, scope_id: str) -> ScopeRow | None:
        row = await self.inner.get_scope(scope_id)
        if self.on and row is not None and row.kind is ScopeKind.SESSION:
            return None
        return replace(row, parent_id="gone") if self.on and row is not None else row


async def sql(s: Stack, text: str, **params: Value) -> None:
    def flow() -> Flow[None]:
        yield q(text, **params)

    await s.ledger._run(flow)


async def ask(s: Stack, body: dict[str, object]) -> httpx.Response:
    """A call that must be refused: one that is let through would wait for its stream."""
    return await asyncio.wait_for(s.post(CHAT, body), 5)


async def on_a_session(s: Stack) -> None:
    """The key is on a session scope, as an earlier release allowed, below an org with a budget."""
    assert s.scope.parent_id is not None
    await s.ledger.create_budget(s.scope.parent_id, Period.NONE, usd("10"), now=NOW_MS)
    await sql(s, "UPDATE scopes SET kind = 'session' WHERE id = :id", id=s.scope.id)


async def cut_short(s: Stack) -> None:
    await sql(s, "UPDATE scopes SET parent_id = :id WHERE id = :id", id=s.scope.id)


async def revoked(s: Stack) -> None:
    key = (await s.ledger.list_keys())[0]
    await s.ledger.revoke_key(key.id, actor="a", now=NOW_MS)
    s.clock.advance(seconds=6)  # past the key cache


REFUSED = {on_a_session: 403, cut_short: 403, revoked: 401}


@pytest.mark.parametrize("damage", REFUSED, ids=lambda d: d.__name__)
@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "stream"])
@async_test
async def test_t_brk_01_m24_a_key_the_ledger_refuses_takes_no_probe(
    tmp_path: Path, damage: object, stream: bool
) -> None:
    async with gateway(tmp_path) as (s, up, victim):
        await half_open(s, up)
        await damage(s)  # type: ignore[operator]
        sent = up.calls
        for _ in range(3):
            answer = await ask(s, STREAMED if stream else BUFFERED)
            assert answer.status_code == REFUSED[damage], answer.text  # type: ignore[index]
        health = health_of(s)
        assert up.calls == sent and health._probe is None and health._placed_at is None
        assert await served(s, up, victim)  # the first call the ledger admits is the probe
        assert health.state is HealthState.CLOSED


@pytest.mark.parametrize("damage", REFUSED, ids=lambda d: d.__name__)
@async_test
async def test_t_brk_07_m24_refused_keys_use_up_no_place_beside_a_slow_probe(
    tmp_path: Path, damage: object
) -> None:
    """The probe hangs and a refused key keeps calling; another key is served at the cooldown."""
    async with gateway(tmp_path) as (s, up, victim):
        await half_open(s, up)
        await damage(s)  # type: ignore[operator]
        health = health_of(s)
        probe = health.allow(s.clock.now())  # a call that never ends
        assert probe is not None and health.state is HealthState.HALF_OPEN
        answers = []
        for _ in range(5):
            s.clock.advance(ms=900)
            for _ in range(5):
                answer = await ask(s, BUFFERED)
                assert answer.status_code == REFUSED[damage]  # type: ignore[index]
            s.clock.advance(ms=100)
            answers.append(await served(s, up, victim))
        assert answers == [False] * 4 + [True]
        assert health_of(s).state is HealthState.CLOSED


@async_test
async def test_t_brk_01_m24_a_stream_that_cannot_be_watched_takes_no_probe(tmp_path: Path) -> None:
    """Held, then refused because its chain cannot be read: never sent, given back, no place."""
    cuts: list[CutChain] = []

    def wrap(ledger: MoneyLedger) -> MoneyLedger:
        cuts.append(CutChain(ledger))
        return cuts[0]

    sessions = SessionDefaults(max_steps=50)
    async with gateway(tmp_path, wrap_ledger=wrap, session_defaults=sessions) as (s, up, victim):
        await half_open(s, up)
        spent, sent = await s.totals(), up.calls
        cuts[0].on = True
        s.pipeline._closer._chains.clear()
        answer = await asyncio.wait_for(s.post(CHAT, STREAMED, headers=SESSION), 5)
        assert answer.status_code == 503
        assert answer.json()["error"]["code"] == "ledger_unavailable"
        assert await s.totals() == spent and up.calls == sent
        health = health_of(s)
        assert health._probe is None and health._placed_at is None
        cuts[0].on = False
        assert await served(s, up, victim)


@async_test
async def test_t_brk_01_m22_a_key_whose_period_is_full_takes_no_probe(tmp_path: Path) -> None:
    async with gateway(tmp_path) as (s, up, victim):
        await half_open(s, up)
        raw(tmp_path, "UPDATE budget_periods SET spent_nano = ?", TOP)
        sent = up.calls
        for _ in range(3):
            assert (await ask(s, BUFFERED)).status_code == 402
        assert up.calls == sent and health_of(s)._placed_at is None
        assert await served(s, up, victim)
