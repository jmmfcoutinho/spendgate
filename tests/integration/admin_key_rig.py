"""Rig for the admin-key lifecycle tests (ADR-0040): a config, two gateways and the real CLI.

Each gateway is an admin app with its own ledger connection and its own key cache over one ledger
(SQLite file or Postgres schema), as two `spendgate serve` processes are. The CLI runs `main` in a
thread with its own ledger too, on the rig's clock.
"""

import asyncio
import io
import json
import os
import re
import sys
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from spendgate.cli import main
from spendgate.config import Settings, load
from spendgate.core.budgets import ScopeKind
from spendgate.gateway.admin import create_admin_app
from spendgate.gateway.admin_http import AdminContext
from spendgate.gateway.bootstrap import ADMIN_SCOPE_PATH, BootstrapReport, apply_bootstrap
from spendgate.ledger.admin_port import AdminLedger, AuditRow
from spendgate.ledger.engine import LedgerEngine
from spendgate.ledger.key_types import AdminScope, KeyKind, KeyRecord, KeySpec, NewKey
from spendgate.ledger.keys import CACHE_TTL_MS, KeyService
from spendgate.ledger.postgres import PostgresLedger
from spendgate.ledger.sql import Flow, Value, q
from spendgate.ledger.sqlite import SqliteLedger
from tests.conftest import FakeClock
from tests.contract.rig import POSTGRES_URL_ENV, workdir_location
from tests.integration.harness import CATALOG_OVERRIDE, CONFIG, ENV, MODELS, NOW_MS, PEPPER

BASE = "/admin/v1"
ALL = frozenset(AdminScope)
SECRET = re.compile(r"sga?-[0-9a-f]{12}-[0-9a-f]{48}")
ADAPTERS = [
    pytest.param("sqlite", id="sqlite"),
    pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
]
BOOTSTRAP = """\
bootstrap:
  scopes: ["org:acme"]
  keys:
    - {name: ops, admin_scopes: ["usage:read", "keys:write", "budgets:write"]}
    - {name: leaked, admin_scopes: ["usage:read", "keys:write", "budgets:write"]}
"""


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@dataclass(slots=True)
class Process:
    """One gateway: what a `spendgate serve` process holds."""

    ledger: AdminLedger
    keys: KeyService
    client: httpx.AsyncClient
    clock: FakeClock

    async def call(self, key: str, method: str, path: str, **kw: Any) -> httpx.Response:  # noqa: ANN401
        headers = {"Authorization": f"Bearer {key}"}
        return await self.client.request(method, BASE + path, headers=headers, **kw)

    async def use(self, key: str) -> int:
        return (await self.call(key, "GET", "/keys")).status_code


@dataclass(slots=True)
class Lab:
    settings: Settings
    config: Path
    clock: FakeClock
    gateways: tuple[Process, Process]
    ops: NewKey
    leaked: NewKey
    capsys: pytest.CaptureFixture[str]
    monkeypatch: pytest.MonkeyPatch
    dsn: str | None
    tmp_path: Path
    env: dict[str, str]
    outputs: list[str] = field(default_factory=list)

    @property
    def ledger(self) -> AdminLedger:
        return self.gateways[0].ledger

    async def cli(self, *argv: str, local: bool = True) -> tuple[int, str, str]:
        extra = ["--local"] if local else []
        code = await asyncio.to_thread(main, [*argv, *extra, "--config", str(self.config)])
        out = self.capsys.readouterr()
        self.outputs += [out.out, out.err]
        return code, out.out, out.err

    async def admin(self, *argv: str) -> dict[str, Any]:
        """An `admin-keys` command that must succeed, as its JSON."""
        code, out, err = await self.cli("admin-keys", *argv, "--json")
        assert code == 0, err
        loaded: dict[str, Any] = json.loads(out)
        return loaded

    async def rotate(self, key: str, *extra: str) -> tuple[dict[str, Any], str]:
        """Rotate into a secrets file; the new key's JSON and its secret."""
        path = self.tmp_path / f"new-{len(list(self.tmp_path.glob('new-*')))}.jsonl"
        made = await self.admin("rotate", key, "--secrets-file", str(path), *extra)
        assert path.stat().st_mode & 0o777 == 0o600
        (line,) = path.read_text().splitlines()
        return made, str(json.loads(line)["secret"])

    async def use(self, key: str) -> tuple[int, ...]:
        """The status each gateway answers this admin key with; also warms their caches."""
        return tuple([await g.use(key) for g in self.gateways])

    def context(self, gateway: Process) -> AdminContext:
        now = self.clock.now
        return AdminContext(gateway.ledger, gateway.keys, self.settings, now, now())

    async def sql(self, text: str, **params: Value) -> None:
        """Rows no release writes, or an old one did, put in the tables directly."""

        def flow() -> Flow[None]:
            yield q(text, **params)

        assert isinstance(self.ledger, LedgerEngine)
        await self.ledger._run(flow)

    async def session_scope(self, scope_id: str, closed_at: int | None = None) -> None:
        await self.virtual_key()  # makes org:acme
        org = await self.ledger.find_scope("org:acme")
        assert org is not None
        await self.sql(
            "INSERT INTO scopes (id, kind, parent_id, name, path, created_at, step_count, "
            "started_at, last_activity_at, closed_at) VALUES (:id, 'session', :org, :id, :id, 1, "
            "1, 1, 1, :closed)",
            id=scope_id, org=org.id, closed=closed_at,
        )  # fmt: skip

    def pass_ttl(self) -> None:
        self.clock.advance(CACHE_TTL_MS)

    async def record(self, key_id: str) -> KeyRecord:
        rec = await self.ledger.get_key(key_id)
        assert rec is not None
        return rec

    async def admin_keys(self) -> tuple[KeyRecord, ...]:
        return await self.ledger.list_keys(kind=KeyKind.ADMIN)

    async def audit(self, *key_ids: str) -> list[AuditRow]:
        """Rows about these keys; rows of one millisecond come in no set order."""
        rows = await self.ledger.list_audit(
            since=0, until=None, actor=None, before=None, limit=500
        )  # fmt: skip
        return [r for r in rows if r.target_id in key_ids]

    async def bootstrap(self) -> BootstrapReport:
        keys = KeyService(self.ledger, PEPPER)
        return await apply_bootstrap(self.settings, self.ledger, keys, self.clock.now())

    async def new_admin_key(self, name: str) -> NewKey:
        scope = self.leaked.record.scope_id
        return await self.ledger.create_admin_key(
            scope, name, ALL, pepper=PEPPER, actor="boot", now=self.clock.now()
        )

    async def virtual_key(self) -> NewKey:
        scope = await self.ledger.find_scope("org:acme")
        if scope is None:
            scope = await self.ledger.create_scope(ScopeKind.ORG, "acme", None, now=NOW_MS)
        spec = KeySpec(scope.id, "app")
        return await self.ledger.create_key(spec, pepper=PEPPER, actor="boot", now=NOW_MS)

    def assert_no_secret_was_printed(self) -> None:
        assert self.outputs
        for text in self.outputs:
            assert not SECRET.search(text)


async def _open(settings: Settings, dsn: str | None) -> AdminLedger:
    if dsn is not None:
        return await PostgresLedger.open(dsn, currency="USD")
    assert settings.ledger_path is not None
    return SqliteLedger.open(settings.ledger_path, currency="USD")


async def _close(ledger: AdminLedger) -> None:
    if isinstance(ledger, PostgresLedger):
        await ledger.aclose()
    elif isinstance(ledger, SqliteLedger):
        ledger.close()


def _process(ledger: AdminLedger, settings: Settings, clock: FakeClock) -> Process:
    keys = KeyService(ledger, PEPPER)
    ctx = AdminContext(ledger, keys, settings, clock.now, clock.now())
    app = create_admin_app(ctx, shared_port=True)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw.test")
    return Process(ledger, keys, http, clock)


@asynccontextmanager
async def open_lab(
    adapter: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> AsyncIterator[Lab]:
    text = CONFIG.format(
        max_body=1_000_000, max_json_body=1_000_000, concurrent=8, attempts=2, cooldown=5,
        models=MODELS,
    )  # fmt: skip
    env, dsn = dict(ENV), None
    if adapter == "postgres":
        env["TEST_LEDGER_DSN"] = dsn = workdir_location("postgres", tmp_path / "db")
        backend = 'auto_migrate: true, backend: {kind: postgres, dsn: "env:TEST_LEDGER_DSN"}'
        text = text.replace("backend: {kind: sqlite, path: ./ledger.db}", backend)
    config = tmp_path / "spendgate.yaml"
    config.write_text(text + BOOTSTRAP)
    (tmp_path / "catalog_override.yaml").write_text(CATALOG_OVERRIDE)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("SPENDGATE_ADMIN_KEY", raising=False)
    clock = FakeClock(NOW_MS)
    monkeypatch.setattr("spendgate.cli.runtime.system_ms", clock.now)
    settings = load(config, env=env)
    first, second = await _open(settings, dsn), await _open(settings, dsn)
    try:
        report = await apply_bootstrap(settings, first, KeyService(first, PEPPER), NOW_MS)
        made = {k.name: k.secret for k in report.keys}
        scope = await first.find_scope(ADMIN_SCOPE_PATH)
        assert scope is not None
        rows = {r.name: r for r in await first.list_keys(scope.id, kind=KeyKind.ADMIN)}
        gateways = (_process(first, settings, clock), _process(second, settings, clock))
        yield Lab(
            settings, config, clock, gateways, NewKey(rows["ops"], made["ops"]),
            NewKey(rows["leaked"], made["leaked"]), capsys, monkeypatch, dsn, tmp_path, env,
        )  # fmt: skip
        for gateway in gateways:
            await gateway.client.aclose()
    finally:
        await _close(first)
        await _close(second)


type Body = Callable[[Lab], Coroutine[Any, Any, None]]


def lab_test(body: Callable[[Lab], Coroutine[Any, Any, None]]) -> Callable[..., None]:
    """An async test body, run in a fresh lab on each ledger adapter."""

    @pytest.mark.parametrize("adapter", ADAPTERS)
    def test(
        adapter: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        if adapter == "postgres" and not os.environ.get(POSTGRES_URL_ENV):
            pytest.skip(f"{POSTGRES_URL_ENV} is not set")

        async def run() -> None:
            async with open_lab(adapter, tmp_path, monkeypatch, capsys) as lab:
                await body(lab)

        asyncio.run(run())

    test.__name__, test.__doc__ = body.__name__, body.__doc__
    return test


def terminal(monkeypatch: pytest.MonkeyPatch) -> Terminal:
    """Make stderr a terminal; the stream it became."""
    out = Terminal()
    monkeypatch.setattr(sys, "stderr", out)
    return out
