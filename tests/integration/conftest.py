"""Fixtures shared by integration tests that run a real CLI process against an admin-key lab."""

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.contract.rig import POSTGRES_URL_ENV
from tests.integration.admin_key_rig import ADAPTERS, Body, open_lab


@pytest.fixture(params=ADAPTERS)
def in_lab(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Callable[[Body], None]:
    """Runs a test body in a fresh lab on each ledger adapter."""
    adapter = str(request.param)
    if adapter == "postgres" and not os.environ.get(POSTGRES_URL_ENV):
        pytest.skip(f"{POSTGRES_URL_ENV} is not set")

    def run(body: Body) -> None:
        async def go() -> None:
            async with open_lab(adapter, tmp_path, monkeypatch, capsys) as lab:
                await body(lab)

        asyncio.run(go())

    return run
