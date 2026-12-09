"""Amounts near and past int64, end to end: the proxy on both ledgers, the admin API and library
mode (M-21, M-22, M-23; T-INT-01 to T-INT-04)."""

import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from spendgate.core.budgets import ScopeKind
from spendgate.gateway.maintenance import Maintenance
from spendgate.gateway.metrics import Metrics
from spendgate.ledger.port import FailedRow, SweepResult, SweepStopped
from spendgate.ledger.sqlite import SqliteLedger
from spendgate.local import transport
from tests.fakes import FakeUpstream, FakeUsage, Script
from tests.integration.harness import NOW_MS, Stack, async_test, open_stack
from tests.integration.test_admin_support import Admin, open_admin
from tests.integration.test_local_support import BODY, CHAT, error_code, settings_in
from tests.integration.test_local_support import now as local_now
from tests.integration.test_maintenance import Lines, logger_with
from tests.integration.test_sessions import Books, postgres_books, sqlite_books

TOP = 2**63 - 1
BASE = "/admin/v1"
PATH = "org:acme/user:u1"
MOST, OVER = "9223372036.854775807", "9223372036.854775808"
type Opened = Callable[[Path], AbstractAsyncContextManager[tuple[Stack, Books]]]
LEDGERS = [
    pytest.param(sqlite_books, id="sqlite"),
    pytest.param(postgres_books, id="postgres", marks=pytest.mark.postgres),
]


def most_tokens(s: Stack) -> int:
    """Output tokens whose price is the largest that still fits int64 on its own."""
    entry = next(e for e in s.settings.catalog.entries() if e.id == "openai/gpt-6-luna")
    price = entry.meters.output_per_mtok
    assert price is not None
    return int(TOP / (price * 1000)) - 1


def huge(s: Stack) -> Script:
    return Script(usage=FakeUsage(input_tokens=1, output_tokens=most_tokens(s)))


@pytest.fixture(autouse=True)
def postgres_only_when_configured(request: pytest.FixtureRequest) -> None:
    if request.node.get_closest_marker("postgres"):
        request.getfixturevalue("postgres_url")


@asynccontextmanager
async def spent_something(opened: Opened, tmp_path: Path) -> AsyncIterator[tuple[Stack, Books]]:
    async with opened(tmp_path) as (s, books):
        assert (await s.post(CHAT, dict(BODY), key=books.secret)).status_code == 200
        yield s, books


@pytest.mark.parametrize("opened", LEDGERS)
def test_t_int_01_m22_usage_that_does_not_fit_on_what_is_spent_is_booked_flagged_and_blocks(
    opened: Opened, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A first call, then one priced just under 2^63 nano."""

    async def run() -> None:
        async with spent_something(opened, tmp_path) as (s, books):
            s.fake.enqueue(huge(s))
            answer = await s.post(CHAT, dict(BODY), key=books.secret)
            assert answer.status_code == 200
            assert await books.totals() == (TOP, 0)  # booked, and no hold is left
            event = s.observer.settled[-1]
            assert event.review_required and event.charged.nano > TOP - 10**6
            assert f"filled a budget period, flagged for review request_id={event.request_id}" in (
                caplog.text
            )
            row = await books.ledger.get_call(event.request_id)
            assert row is not None and row["review_required_at"] is not None
            assert row["charged_nano"] == event.charged.nano  # the call keeps the exact charge
            contacted = s.fake.calls
            after = await s.post(CHAT, dict(BODY), key=books.secret)
            assert after.status_code == 402
            assert after.json()["error"]["details"]["reason"] == "overrun_review"
            assert s.fake.calls == contacted  # refused before any upstream contact
            views = await books.ledger.list_budgets(books.scope_id, NOW_MS)
            assert [v.totals.spent_nano for v in views] == [TOP]
            s.clock.advance(seconds=3600)
            done = await books.ledger.sweep_expired(s.clock.now())
            assert (done.expired, done.failed) == ((), ())

    caplog.set_level(logging.WARNING)
    async_test(run)()


@pytest.mark.parametrize("opened", LEDGERS)
def test_t_int_01_m22_a_full_period_still_refuses_after_the_operator_acknowledged_it(
    opened: Opened, tmp_path: Path
) -> None:
    async def run() -> None:
        async with spent_something(opened, tmp_path) as (s, books):
            s.fake.enqueue(huge(s))
            await s.post(CHAT, dict(BODY), key=books.secret)
            await books.ledger.ack_overrun(books.budget_id, actor="a", reason="r", now=NOW_MS)
            await books.ledger.update_budget(books.budget_id, actor="a", now=NOW_MS, cap_nano=TOP)
            contacted = s.fake.calls
            answer = await s.post(CHAT, dict(BODY), key=books.secret)
            assert answer.status_code == 402 and s.fake.calls == contacted

    async_test(run)()


@async_test
async def test_t_int_01_m22_streamed_usage_that_does_not_fit_is_booked_and_blocks(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path) as s:
        await s.chat()
        s.fake.enqueue(huge(s))
        assert (await s.chat(stream=True)).status_code == 200
        assert await s.totals() == (TOP, 0)
        assert (await s.chat()).status_code == 402


@async_test
async def test_t_int_01_m22_a_charge_only_the_ledger_found_too_big_is_flagged_in_the_event(
    tmp_path: Path,
) -> None:
    """Not absurd for its hold (C-22's factor), but more than the period can still take."""
    async with open_stack(tmp_path) as s:
        await s.chat()
        spent, _ = await s.totals()
        await s.ledger.update_budget(s.budget.id, actor="a", now=NOW_MS, cap_nano=TOP)
        with sqlite3.connect(tmp_path / "ledger.db") as conn:  # close to the top, with room
            conn.execute("UPDATE budget_periods SET spent_nano = ?", (TOP - 60_000,))
        conn.close()
        s.fake.enqueue(Script(usage=FakeUsage(input_tokens=1, output_tokens=200)))
        assert (await s.chat()).status_code == 200  # held 55,250, charged 100,100 or so
        assert spent < 60_000 and await s.totals() == (TOP, 0)
        assert s.observer.settled[-1].review_required
        assert not s.observer.settled[0].review_required
        assert (await s.chat()).status_code == 402


@async_test
async def test_t_int_02_m22_a_hold_that_does_not_fit_is_refused_before_any_contact(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path) as s:
        await s.ledger.update_budget(s.budget.id, actor="a", now=NOW_MS, cap_nano=TOP)
        await s.chat()
        with sqlite3.connect(tmp_path / "ledger.db") as conn:
            conn.execute("UPDATE budget_periods SET spent_nano = ?", (TOP - 10,))
            for n in range(2):  # grants that add up past int64, stored before that was refused
                row = (f"old-{n}", s.budget.id, 9 * 10**18, NOW_MS, 2 * NOW_MS, "a", NOW_MS, "r")
                conn.execute("INSERT INTO budget_grants VALUES (?, ?, ?, ?, ?, ?, ?, ?)", row)
        conn.close()
        contacted = s.fake.calls
        answer = await s.chat()
        assert answer.status_code == 402 and s.fake.calls == contacted
        assert await s.totals() == (TOP - 10, 0)


def test_t_int_01_m22_library_mode_books_and_blocks_alike(tmp_path: Path) -> None:
    fake = FakeUpstream()
    settings = settings_in(tmp_path)
    made = transport(
        settings, ledger_path=tmp_path / "local.db", cap="10 USD", client=fake.client(),
        now_ms=local_now,
    )  # fmt: skip
    entry = next(e for e in settings.catalog.entries() if e.id == "openai/gpt-6-luna")
    price = entry.meters.output_per_mtok
    assert price is not None
    tokens = int(TOP / (price * 1000)) - 1
    with httpx.Client(transport=made, base_url="http://spendgate.local") as client:
        assert client.post(CHAT, json=BODY).status_code == 200
        fake.enqueue(Script(usage=FakeUsage(input_tokens=1, output_tokens=tokens)))
        assert client.post(CHAT, json=BODY).status_code == 200
        contacted = fake.calls
        refused = client.post(CHAT, json=BODY)
        assert error_code(refused) == "budget_exhausted" and fake.calls == contacted


# --- the admin API ---------------------------------------------------------------------------


def money(text: str) -> dict[str, str]:
    return {"amount": text, "currency": "USD"}


def grant(text: str, until: str = "2031-01-01T00:00:00Z", **kw: object) -> dict[str, object]:
    return {"amount": money(text), "valid_until": until, "reason": "r"} | kw


async def invalid(a: Admin, method: str, path: str, body: object) -> str:
    err = await a.error(method, path, 400, json=body)
    assert err["code"] == "invalid_request" and "at most" in str(err["message"]), err
    return str(err["param"])


@async_test
async def test_t_int_03_m21_the_admin_api_refuses_amounts_that_do_not_fit(tmp_path: Path) -> None:
    async with open_admin(tmp_path) as a:
        budgets = f"{BASE}/scopes/{PATH}/budgets".replace("/user", "%2Fuser")
        one = f"{BASE}/budgets/{a.stack.budget.id}"
        for text in (OVER, "10000000000", "9" * 100, "9" * 5000, "1" + "0" * 900_000):
            assert await invalid(a, "POST", budgets, {"cap": money(text)}) == "cap.amount"
            assert await invalid(a, "PATCH", one, {"cap": money(text)}) == "cap.amount"
            assert await invalid(a, "POST", f"{one}/grants", grant(text)) == "amount.amount"
        await a.ok("POST", budgets, 201, json={"cap": money(MOST)})
        await a.ok("POST", budgets, 201, json={"cap": money("0" * 100 + "1")})


@async_test
async def test_t_int_03_m21_the_admin_api_bounds_the_effective_cap_now_and_later(
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path) as a:
        one = f"{BASE}/budgets/{a.stack.budget.id}"
        grants = f"{one}/grants"
        await a.ok("POST", grants, 201, json=grant("9000000000"))
        await invalid(a, "POST", grants, grant("9000000000"))
        later = {"valid_from": "2030-01-01T00:00:00Z"}
        await invalid(a, "POST", grants, grant("9000000000", "2032-01-01T00:00:00Z", **later))
        after = {"valid_from": "2031-01-01T00:00:00Z"}
        ok = grant("9000000000", "2032-01-01T00:00:00Z", **after)
        await a.ok("POST", grants, 201, json=ok)
        await invalid(a, "PATCH", one, {"cap": money(MOST)})
        await a.ok("PATCH", one, json={"cap": money("20")})


LIMITS = ("rpm", "tpm", "max_concurrent", "max_output_tokens", "per_call_ceiling_nano")
SESSION = (
    "budget_nano", "max_steps", "max_seconds", "idle_seconds", "max_new_sessions_per_hour",
)  # fmt: skip


@async_test
async def test_t_int_03_m21_the_admin_api_refuses_key_limits_that_do_not_fit(
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path) as a:
        made = await a.ok("POST", f"{BASE}/keys", 201, json={"scope_id": PATH})
        for group, names in (("limits", LIMITS), ("session_defaults", SESSION)):
            for name in names:
                body = {group: {name: 2**63}}
                await invalid(a, "POST", f"{BASE}/keys", {"scope_id": PATH} | body)
                await invalid(a, "PATCH", f"{BASE}/keys/{made['id']}", body)
                fits = {group: {name: TOP}}
                await a.ok("POST", f"{BASE}/keys", 201, json={"scope_id": PATH} | fits)


@async_test
async def test_t_int_03_m21_a_key_stored_with_limits_that_do_not_fit_can_be_read_patched_rotated_and_revoked(  # noqa: E501
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path) as a:
        made = await a.ok("POST", f"{BASE}/keys", 201, json={"scope_id": PATH})
        url = f"{BASE}/keys/{made['id']}"
        stored = {"rpm": 10**30, "per_call_ceiling_nano": 10**30}
        sessions = {"budget_nano": 10**30, "max_new_sessions_per_hour": 5}
        with sqlite3.connect(tmp_path / "ledger.db") as conn:
            conn.execute(
                "UPDATE keys SET limits = ?, session_defaults = ? WHERE id = ?",
                (json.dumps(stored), json.dumps(sessions), made["id"]),
            )
        conn.close()
        assert (await a.ok("GET", url))["limits"] == stored
        assert len((await a.ok("GET", f"{BASE}/keys"))["data"]) >= 1  # type: ignore[arg-type]
        await a.ok("PATCH", url, json={"name": "renamed"})
        await a.ok(
            "PATCH", url, json={"limits": stored | {"tpm": 500_000}}
        )  # what it has, and one more
        await invalid(a, "PATCH", url, {"limits": stored | {"rpm": 10**29}})
        rotated = await a.ok("POST", f"{url}/rotate", 201)
        again = f"{BASE}/keys/{rotated['id']}"
        secret = str(rotated["secret"])
        body = {"model": "alpha", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}
        s = a.stack
        with_session = await s.post(CHAT, body, key=secret, headers={"X-Spendgate-Session": "s"})
        assert with_session.json()["error"]["code"] == "session_limit_reached"
        assert s.fake.calls == 0
        assert (await s.post(CHAT, body, key=secret)).status_code == 200
        await a.ok("PATCH", again, json={"session_defaults": {"budget_nano": 10**9}})
        fixed = await s.post(CHAT, body, key=secret, headers={"X-Spendgate-Session": "s"})
        assert fixed.status_code == 200
        await a.ok("POST", f"{again}/revoke")


@async_test
async def test_m22_a_usage_cursor_past_int64_is_the_callers_error(tmp_path: Path) -> None:
    async with open_admin(tmp_path) as a:
        cursor = "WzkyMjMzNzIwMzY4NTQ3NzU4MDhd"  # [2^63]
        err = await a.error("GET", f"{BASE}/usage", 400, params={"by": "model", "cursor": cursor})
        assert err["code"] == "invalid_request"


# --- rows an earlier release damaged, and the sweeper ------------------------------------------


@async_test
async def test_t_int_05_m22_a_damaged_budget_hides_no_other_and_a_patch_repairs_it(
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path) as a:
        s = a.stack
        one = f"{BASE}/budgets/{s.budget.id}"
        await s.chat()
        with sqlite3.connect(tmp_path / "ledger.db") as conn:
            conn.execute("UPDATE budget_periods SET held_nano = 1.8e19")
        conn.close()
        assert (await s.chat()).status_code == 402  # unknown: closed, with the budget refusal
        assert s.fake.calls == 1
        scope = f"{BASE}/scopes/{PATH}/budgets".replace("/user", "%2Fuser")
        assert len((await a.ok("GET", scope))["data"]) == 1  # type: ignore[arg-type]
        await a.ok("GET", f"{BASE}/status")
        shown = await a.ok("PATCH", one, json={"note": "repaired"})
        assert shown["held"] == money("0.000000000")
        assert (await s.chat()).status_code == 200
        audit = await a.ok("GET", f"{BASE}/audit")
        actions = [row["action"] for row in audit["data"]]  # type: ignore[attr-defined]
        assert "budget.repair" in actions


@async_test
async def test_t_int_04_m23_the_server_reports_a_row_the_sweeper_cannot_charge(
    tmp_path: Path,
) -> None:
    metrics, lines = Metrics(), Lines()
    async with open_stack(tmp_path, metrics=metrics) as s:
        upkeep = Maintenance(s.ledger, s.settings, s.clock.now, logger_with(lines), metrics)
        await upkeep.tick()
        assert lines.lines == []

        async def hold(rid: str) -> None:
            await hold_like(s, rid)

        await hold("bad")
        await hold("good")
        with sqlite3.connect(tmp_path / "ledger.db") as conn:
            conn.execute("UPDATE reservations SET meta = '{' WHERE id = 'bad'")
        conn.close()
        s.clock.advance(seconds=3600)
        await upkeep.tick()
        assert metrics.sweeper_expired.value() == 1  # the good one is charged
        assert metrics.ledger_errors.value(op="sweep") == 1
        row, summary = (json.loads(line) for line in lines.lines)
        assert (row["event"], row["request_id"]) == ("sweep_row_failed", "bad")
        assert row["error_class"] == "JSONDecodeError"
        assert (summary["event"], summary["reason"]) == ("sweep_failed", "StuckRows")
        _, held = await s.totals()
        assert held == 1000  # the bad one still counts against the cap


async def hold_like(s: Stack, rid: str) -> None:
    from spendgate.core.policy import KeyPolicy  # noqa: PLC0415
    from spendgate.ledger.port import Candidate, Held, HoldMeta, HoldRequest  # noqa: PLC0415

    key = (await s.ledger.list_keys())[0]
    meta = HoldMeta("/v1/chat", "m", "sha", (Candidate("openai", "d", "p"),))
    policy = KeyPolicy(key.id, s.scope.id)
    request = HoldRequest(
        rid, "A", s.clock.now(), 60_000, 1000, policy, "m", ("openai",), meta, route_keys=()
    )
    assert isinstance(await s.ledger.hold(request), Held)


@async_test
async def test_t_int_04_m23_library_mode_reports_a_row_the_sweeper_cannot_charge(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spendgate.local.runtime import Runtime  # noqa: PLC0415

    runtime = Runtime(
        settings_in(tmp_path), tmp_path / "l.db", None, client=FakeUpstream().client()
    )

    async def stuck(self: SqliteLedger, now: int, batch: int = 100) -> SweepResult:
        return SweepResult((), (), tuple(FailedRow(f"r{n}", "TypeError") for n in range(12)))

    monkeypatch.setattr(SqliteLedger, "sweep_expired", stuck)
    with caplog.at_level(logging.ERROR, "spendgate.local"):
        await runtime._sweep()
    assert "sweep could not process rows=12" in caplog.text
    named = [r.getMessage() for r in caplog.records if " id=" in r.getMessage()]
    assert named[0] == "sweep could not process id=r0 error_class=TypeError" and len(named) == 10
    await runtime.aclose()


async def filled_by_a_sweep(s: Stack) -> None:
    """A strict budget whose room an acknowledged overrun took: the next expiry passes int64."""
    await s.ledger.update_budget(s.budget.id, actor="a", now=NOW_MS, cap_nano=TOP)
    await hold_like(s, "swept")
    with sqlite3.connect(s.settings.ledger_path or "") as conn:
        conn.execute("UPDATE budget_periods SET spent_nano = ?", (TOP - 10,))
    conn.close()
    s.clock.advance(seconds=3600)


@async_test
async def test_t_int_01_m22_a_budget_the_sweeper_blocks_is_logged_like_any_other(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with open_stack(tmp_path) as s:
        await filled_by_a_sweep(s)
        upkeep = Maintenance(s.ledger, s.settings, s.clock.now, logger_with(Lines()))
        with caplog.at_level(logging.WARNING):
            await upkeep.tick()
        assert (
            f"budget event=blocked logger=spendgate.budget budget_id={s.budget.id}" in caplog.text
        )
        assert "filled a budget period, flagged for review request_id=swept" in caplog.text
        assert (await s.chat()).status_code == 402


@async_test
async def test_t_int_01_m22_library_mode_logs_a_budget_the_sweeper_blocks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from spendgate.local.runtime import Runtime  # noqa: PLC0415

    async with open_stack(tmp_path) as s:
        await filled_by_a_sweep(s)
        runtime = Runtime(
            s.settings, s.settings.ledger_path, None, client=FakeUpstream().client(),
            now_ms=s.clock.now,
        )  # fmt: skip
        with caplog.at_level(logging.WARNING):
            await runtime._sweep()
        assert "budget event=blocked" in caplog.text and "request_id=swept" in caplog.text
        await runtime.aclose()


@async_test
async def test_t_int_01_m22_library_mode_reports_a_block_made_by_its_first_sweep(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The sweep at start charges what a crashed script left: its block is reported too."""
    from spendgate.core.budgets import Period  # noqa: PLC0415
    from spendgate.local.runtime import Runtime  # noqa: PLC0415
    from spendgate.local.setup import SCOPE_PATH  # noqa: PLC0415

    async with open_stack(tmp_path) as s:
        org = await s.ledger.create_scope(ScopeKind.ORG, "local", None, now=NOW_MS)
        assert org.path == SCOPE_PATH
        await s.ledger.create_budget(org.id, Period.NONE, 10**9, now=NOW_MS)
        await filled_by_a_sweep(s)
        runtime = Runtime(
            s.settings, s.settings.ledger_path, None, client=FakeUpstream().client(),
            now_ms=s.clock.now,
        )  # fmt: skip
        with caplog.at_level(logging.WARNING):
            await runtime.start()
        assert "budget event=blocked" in caplog.text and "request_id=swept" in caplog.text
        await runtime.aclose()


def stops_after(done: SweepResult) -> Callable[..., Awaitable[SweepResult]]:
    async def sweep(self: SqliteLedger, now: int, batch: int = 100) -> SweepResult:
        raise SweepStopped(done, TimeoutError("gone"))

    return sweep


@async_test
async def test_t_int_04_m23_a_sweep_that_stops_early_still_reports_what_it_did(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`serve` and library mode, on a ledger that stops answering in the grant step."""
    from spendgate.local.runtime import Runtime  # noqa: PLC0415

    metrics, lines = Metrics(), Lines()
    async with open_stack(tmp_path) as s:
        await filled_by_a_sweep(s)
        done = replace(
            await s.ledger.sweep_expired(s.clock.now()), failed=(FailedRow("bad", "KeyError"),)
        )
        assert len(done.alerts) == 1
        monkeypatch.setattr(SqliteLedger, "sweep_expired", stops_after(done))
        upkeep = Maintenance(s.ledger, s.settings, s.clock.now, logger_with(lines), metrics)
        with caplog.at_level(logging.WARNING):
            await upkeep.tick()
        assert "budget event=blocked" in caplog.text and "request_id=swept" in caplog.text
        assert metrics.sweeper_expired.value() == 1
        row, summary = (json.loads(line) for line in lines.lines)
        assert (row["request_id"], row["error_class"]) == ("bad", "KeyError")
        assert (summary["event"], summary["reason"]) == ("sweep_failed", "TimeoutError")
        caplog.clear()
        runtime = Runtime(
            s.settings, s.settings.ledger_path, None, client=FakeUpstream().client(),
            now_ms=s.clock.now,
        )  # fmt: skip
        with caplog.at_level(logging.WARNING), pytest.raises(TimeoutError):
            await runtime._sweep()
        assert "budget event=blocked" in caplog.text and "id=bad" in caplog.text
        await runtime.aclose()


@async_test
async def test_t_int_04_m23_the_server_names_ten_rows_by_what_they_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed = (
        FailedRow("b1", "TypeError", budget=True),
        *(FailedRow(f"r{n}", "TypeError") for n in range(11)),
    )

    async def stuck(self: SqliteLedger, now: int, batch: int = 100) -> SweepResult:
        return SweepResult((), (), failed)

    monkeypatch.setattr(SqliteLedger, "sweep_expired", stuck)
    lines = Lines()
    async with open_stack(tmp_path) as s:
        await Maintenance(s.ledger, s.settings, s.clock.now, logger_with(lines)).tick()
    *rows, summary = (json.loads(line) for line in lines.lines)
    assert summary["reason"] == "StuckRows" and len(rows) == 10
    assert rows[0]["budget_id"] == "b1" and "request_id" not in rows[0]
    assert [r["request_id"] for r in rows[1:]] == [f"r{n}" for n in range(9)]
    assert all("budget_id" not in r for r in rows[1:])
