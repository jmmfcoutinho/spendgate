"""T-LOG-06 at the unit level: the bound of `admin_refused` lines, the count of those left out,
and a 403 line when the key's id cannot be read."""

import asyncio
import io
import json
import logging

from starlette.requests import Request

from spendgate.core.errors import ErrorCode, Refusal
from spendgate.gateway.admin_refusals import SUPPRESSED_EVENT, RefusalLog
from spendgate.gateway.logs import JsonFormatter
from spendgate.ledger.key_types import AdminScope, Principal
from spendgate.ledger.port import LedgerUnavailable
from tests.conftest import FakeClock

KEY = "sga-0123456789ab-" + "f" * 48
FORBIDDEN = Refusal(ErrorCode.FORBIDDEN, "This key may not do that.")
UNAUTHORIZED = Refusal(ErrorCode.UNAUTHORIZED, "Invalid or missing admin key.")
WHERE = ("/admin/v1/status", "sg_adm_x", AdminScope.USAGE_READ)


class Keys:
    """Counts lookups; `down` makes them fail as the ledger would."""

    def __init__(self, *, down: bool = False) -> None:
        self.lookups, self.down = 0, down

    async def identify_admin(self, raw: str, now: int) -> Principal | Refusal:
        self.lookups += 1
        if self.down:
            raise LedgerUnavailable("down")
        return UNAUTHORIZED


def request(token: str = KEY) -> Request:
    headers = [(b"authorization", f"Bearer {token}".encode())]
    scope = {"type": "http", "method": "GET", "headers": headers, "client": ("10.0.0.7", 4242)}
    return Request(scope)


def rig(lines: int = 3) -> tuple[RefusalLog, FakeClock, io.StringIO]:
    sink = io.StringIO()
    handler = logging.StreamHandler(sink)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("tests.admin_refusals")  # not the gateway's, which others share
    logger.handlers, logger.propagate = [handler], False
    clock = FakeClock()
    return RefusalLog(clock.now, logger, lines=lines, window_ms=1_000), clock, sink


def events(sink: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in sink.getvalue().splitlines()]


def refuse(log: RefusalLog, keys: Keys, refusal: Refusal, times: int = 1) -> None:
    async def run() -> None:
        for _ in range(times):
            await log.at_the_door(keys, request(), WHERE, refusal)  # type: ignore[arg-type]

    asyncio.run(run())


def test_t_log_06_a_403_flood_looks_up_its_key_only_for_the_lines_it_writes() -> None:
    log, clock, sink = rig()
    keys = Keys()
    refuse(log, keys, FORBIDDEN, times=50)
    assert keys.lookups == 3 and len(events(sink)) == 3
    clock.advance(1_000)
    refuse(log, keys, FORBIDDEN)
    summary, line = events(sink)[3:]
    assert summary["event"] == SUPPRESSED_EVENT and summary["suppressed"] == 47
    assert line["client"] == "10.0.0.7" and line["reason"] == "missing_scope"


def test_t_log_06_a_403_line_is_written_when_the_key_id_cannot_be_read() -> None:
    log, _, sink = rig()
    refuse(log, Keys(down=True), FORBIDDEN)
    (line,) = events(sink)
    assert line["http_status"] == 403 and "key_id" not in line


def test_t_log_06_a_clock_set_back_starts_a_new_window() -> None:
    log, clock, sink = rig(lines=1)
    clock.set(10_000)
    refuse(log, Keys(), UNAUTHORIZED, times=2)
    clock.set(5_000)
    refuse(log, Keys(), UNAUTHORIZED)
    first, summary, again = events(sink)
    assert first["presented_prefix"] == "0123456789ab" and first["reason"] == "rejected"
    assert summary["suppressed"] == 1 and again["event"] == "admin_refused"
    assert KEY not in sink.getvalue() and "f" * 48 not in sink.getvalue()
