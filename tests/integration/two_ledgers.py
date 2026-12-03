"""The in-process stack on either ledger, behind a test's own wrapper of the money path."""

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from spendgate.core.budgets import Period, ScopeKind
from spendgate.ledger.key_types import KeySpec
from spendgate.ledger.keys import KeyService
from spendgate.ledger.postgres import PostgresLedger
from tests.contract.rig import POSTGRES_URL_ENV, workdir_location
from tests.integration.harness import NOW_MS, PEPPER, Stack, open_stack, usd

BOTH = [
    pytest.param("sqlite", id="sqlite"),
    pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
]
type Wrap = Callable[[Any], Any]


@asynccontextmanager
async def open_on(
    kind: str,
    tmp_path: Path,
    wrap: Wrap,
    *,
    max_concurrent: int | None = None,
    pipeline_kwargs: dict[str, object] | None = None,
) -> AsyncIterator[Stack]:
    """A stack whose pipeline, key, ledger and totals are all on the ledger named by `kind`."""
    knobs = pipeline_kwargs or {}
    if kind == "sqlite":
        async with open_stack(
            tmp_path, wrap_ledger=wrap, max_concurrent=max_concurrent, pipeline_kwargs=knobs
        ) as s:
            yield s
        return
    if not os.environ.get(POSTGRES_URL_ENV):
        pytest.skip(f"{POSTGRES_URL_ENV} is not set")
    ledger = await PostgresLedger.open(workdir_location("postgres", tmp_path), currency="USD")
    try:
        keys = KeyService(ledger, PEPPER)
        org = await ledger.create_scope(ScopeKind.ORG, "acme", None, now=NOW_MS)
        scope = await ledger.create_scope(ScopeKind.USER, "u1", org.id, now=NOW_MS)
        budget = await ledger.create_budget(scope.id, Period.NONE, usd("10"), now=NOW_MS)
        spec = KeySpec(scope.id, "key", max_concurrent=max_concurrent)
        made = await keys.create_key(spec, actor="test", now=NOW_MS)
        swap: dict[str, object] = {"ledger": ledger, "keys": keys, "money": wrap(ledger)}
        async with open_stack(tmp_path, pipeline_kwargs=knobs | swap) as s:
            on: Any = ledger
            yield replace(s, ledger=on, keys=keys, secret=made.secret, scope=scope, budget=budget)
    finally:
        await ledger.aclose()
