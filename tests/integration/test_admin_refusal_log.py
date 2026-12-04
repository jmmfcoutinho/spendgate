"""T-LOG-06: an admin request refused as `unauthorized` (401) or `forbidden` (403) writes one
JSON line, never a key secret, and a flood of them writes a bounded number of lines plus a count
of the lines it left out."""

import io
import json
from pathlib import Path

import httpx

from spendgate.cli import serve
from spendgate.gateway.admin_refusals import (
    LINES_PER_WINDOW,
    REFUSED_EVENT,
    SUPPRESSED_EVENT,
    WINDOW_MS,
)
from spendgate.gateway.logs import secret_shaped
from spendgate.ledger.key_types import AdminScope
from tests.integration.harness import NOW_MS, PEPPER, async_test
from tests.integration.test_admin_support import Admin, open_admin
from tests.integration.test_internal_events import json_log
from tests.integration.test_logging import forged, secret_part

BASE = "/admin/v1"
FLOOD = 10_000


def lines(sink: io.StringIO) -> list[dict[str, object]]:
    found = [json.loads(line) for line in sink.getvalue().splitlines() if line]
    return [line for line in found if line["event"] in {REFUSED_EVENT, SUPPRESSED_EVENT}]


def assert_no_secret(sink: io.StringIO, *keys: str) -> None:
    text = sink.getvalue()
    for key in keys:
        assert key not in text and secret_part(key) not in text
    for line in text.splitlines():
        assert not any(secret_shaped(str(value)) for value in json.loads(line).values())


async def refused(a: Admin, method: str, path: str, status: int, key: str) -> httpx.Response:
    r = await a.call(method, BASE + path, key=key)
    assert r.status_code == status, r.text
    return r


@async_test
async def test_t_log_06_a_missing_admin_key_writes_one_line(tmp_path: Path) -> None:
    async with open_admin(tmp_path) as a:
        with json_log() as sink:
            r = await refused(a, "GET", "/status", 401, key="")
        (line,) = lines(sink)
        assert line["event"] == REFUSED_EVENT and line["level"] == "WARNING"
        assert line["http_status"] == 401 and line["reason"] == "missing"
        assert line["method"] == "GET" and line["route"] == f"{BASE}/status"
        assert line["client"] == "127.0.0.1"  # the peer httpx's ASGI transport reports
        assert line["request_id"] == r.headers["x-spendgate-request-id"]
        assert "presented_prefix" not in line and "key_id" not in line


@async_test
async def test_t_log_06_a_bad_admin_key_is_named_by_its_public_prefix_only(
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path) as a:
        wrong = forged(a.secret)
        with json_log() as sink:
            await refused(a, "GET", "/status", 401, key=wrong)
            await refused(a, "GET", "/status", 401, key="garbage-not-a-key")
            await refused(a, "GET", "/status", 401, key=a.stack.secret)  # a data-plane key
        rejected, malformed, data_plane = lines(sink)
        assert rejected["reason"] == "rejected"
        assert rejected["presented_prefix"] == a.secret.split("-")[1]
        assert malformed["reason"] == "malformed" and "presented_prefix" not in malformed
        assert data_plane["reason"] == "not_admin_key"
        assert data_plane["presented_prefix"] == a.stack.secret.split("-")[1]
        assert "garbage-not-a-key" not in sink.getvalue()
        assert_no_secret(sink, a.secret, wrong, a.stack.secret)


@async_test
async def test_t_log_06_a_key_without_the_scope_writes_one_line_with_its_key_id(
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path) as a:
        made = await a.stack.ledger.create_admin_key(
            a.stack.scope.id, "money", frozenset({AdminScope.BUDGETS_WRITE}), pepper=PEPPER,
            actor="boot", now=NOW_MS,
        )  # fmt: skip
        money, money_id = made.secret, made.record.id
        with json_log() as sink:
            r = await refused(a, "POST", f"/keys/{a.key_id}/revoke", 403, key=money)
        (line,) = lines(sink)
        assert line["http_status"] == 403 and line["reason"] == "missing_scope"
        assert line["key_id"] == money_id and line["required_scope"] == "keys:write"
        assert line["method"] == "POST" and line["route"] == f"{BASE}/keys/{{key_id}}/revoke"
        assert a.key_id not in sink.getvalue()  # the template, never the raw path
        assert line["request_id"] == r.headers["x-spendgate-request-id"]
        assert "presented_prefix" not in line
        assert_no_secret(sink, money, a.secret)


@async_test
async def test_t_log_06_metrics_on_a_shared_port_logs_its_refusals_too(tmp_path: Path) -> None:
    async with open_admin(tmp_path) as a:
        money = await a.admin_key(AdminScope.BUDGETS_WRITE)
        with json_log() as sink:
            assert (await a.call("GET", "/metrics", key="")).status_code == 401
            assert (await a.call("GET", "/metrics", key=money)).status_code == 403
        missing, scope = lines(sink)
        assert (missing["reason"], missing["route"]) == ("missing", "/metrics")
        assert (scope["reason"], scope["route"]) == ("missing_scope", "/metrics")
        assert_no_secret(sink, money)


@async_test
async def test_t_log_06_a_flood_of_401s_writes_the_bound_then_one_count(tmp_path: Path) -> None:
    async with open_admin(tmp_path) as a:
        wrong = forged(a.secret)
        with json_log() as sink:
            for _ in range(FLOOD):
                await refused(a, "GET", "/status", 401, key=wrong)
            assert len(lines(sink)) == LINES_PER_WINDOW
            a.stack.clock.advance(WINDOW_MS)
            await refused(a, "GET", "/status", 401, key=wrong)
        found = lines(sink)
        summaries = [line for line in found if line["event"] == SUPPRESSED_EVENT]
        assert len(found) == LINES_PER_WINDOW + 2  # the bound, the count, the next window's first
        (summary,) = summaries
        assert summary["suppressed"] == FLOOD - LINES_PER_WINDOW
        assert (summary["http_status"], summary["reason"]) == (401, "rejected")
        assert found[-1]["event"] == REFUSED_EVENT
        assert_no_secret(sink, a.secret, wrong)


@async_test
async def test_t_log_06_each_status_and_reason_has_its_own_bound(tmp_path: Path) -> None:
    async with open_admin(tmp_path) as a:
        money = await a.admin_key(AdminScope.BUDGETS_WRITE)
        with json_log() as sink:
            for _ in range(LINES_PER_WINDOW + 5):
                await refused(a, "GET", "/status", 401, key="")
            await refused(a, "GET", "/status", 403, key=money)  # not starved by the 401s
        found = lines(sink)
        assert len(found) == LINES_PER_WINDOW + 1
        assert found[-1]["reason"] == "missing_scope"


@async_test
async def test_t_log_06_refusals_after_the_key_check_name_the_key(tmp_path: Path) -> None:
    async with open_admin(tmp_path) as a:
        made = await a.stack.ledger.create_admin_key(
            a.stack.scope.id, "keys", frozenset({AdminScope.KEYS_WRITE}), pepper=PEPPER,
            actor="boot", now=NOW_MS,
        )  # fmt: skip
        room = {"scope_id": a.stack.scope.id, "session_defaults": {"budget_nano": 5}}
        with json_log() as sink:
            r = await a.call("POST", f"{BASE}/keys", key=made.secret, json=room)
            assert r.status_code == 403, r.text  # keys:write alone grants no spend room
            assert (await a.call("GET", f"{BASE}/status", key=made.secret)).status_code == 403
            await a.stack.ledger.revoke_key(made.record.id, actor="t", now=NOW_MS)  # cache kept
            r = await a.call("POST", f"{BASE}/scopes", key=made.secret, json={"path": "org:x"})
            assert r.status_code == 401, r.text
        rule, scope, gone = lines(sink)
        assert (rule["http_status"], rule["reason"]) == (403, "not_permitted")
        assert (rule["key_id"], rule["route"]) == (made.record.id, f"{BASE}/keys")
        assert (scope["reason"], scope["required_scope"]) == ("missing_scope", "usage:read")
        assert (gone["http_status"], gone["reason"]) == (401, "no_longer_active")
        assert gone["key_id"] == made.record.id
        assert_no_secret(sink, made.secret)


@async_test
async def test_t_log_06_a_provider_token_is_malformed_and_never_logged(tmp_path: Path) -> None:
    provider_token = "sk-" + "a1b2c3d4" * 6  # a pasted provider key, not a spendgate key
    async with open_admin(tmp_path) as a:
        with json_log() as sink:
            await refused(a, "GET", "/status", 401, key=provider_token)
        (line,) = lines(sink)
        assert line["reason"] == "malformed" and "presented_prefix" not in line
        assert provider_token not in sink.getvalue() and "a1b2c3d4" not in sink.getvalue()


@async_test
async def test_t_log_06_the_route_is_the_template_without_the_id_or_the_query(
    tmp_path: Path,
) -> None:
    async with open_admin(tmp_path) as a:
        with json_log() as sink:
            await refused(a, "POST", f"/keys/{a.key_id}/revoke?x=query-marker-4711", 401, key="")
        (line,) = lines(sink)
        assert line["route"] == f"{BASE}/keys/{{key_id}}/revoke"
        assert a.key_id not in sink.getvalue() and "query-marker-4711" not in sink.getvalue()


@async_test
async def test_t_log_06_serve_logs_the_connection_peer_not_a_forwarded_for_header(
    tmp_path: Path,
) -> None:
    """The admin app as `serve` hands it to uvicorn, reached from loopback, the address uvicorn
    would otherwise trust to rewrite the client from `X-Forwarded-For`."""
    async with open_admin(tmp_path) as a:
        server = a.stack.settings.config.server
        listen = serve.Listen("127.0.0.1", 0)
        config = serve.uvicorn_config(a.stack.gateway.admin_app, listen, server, lifespan="off")
        config.load()
        peer = httpx.ASGITransport(app=config.loaded_app, client=("127.0.0.1", 50123))
        async with httpx.AsyncClient(transport=peer, base_url="http://admin.test") as client:
            with json_log() as sink:
                forwarded = {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"}
                r = await client.get(f"{BASE}/status", headers=forwarded)
        assert r.status_code == 401
        (line,) = lines(sink)
        assert line["client"] == "127.0.0.1" and "203.0.113.9" not in sink.getvalue()
