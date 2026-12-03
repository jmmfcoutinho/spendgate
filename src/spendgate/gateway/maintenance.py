"""The server's background upkeep of the ledger: the sweeper and daily retention.

The sweeper is the money backstop: a hold whose owner died is charged in full and released only
by `sweep_expired`, so a server that never calls it leaves budgets blocked for good. Retention
deletes whole UTC days of old calls once a day. Neither may take the server down: every pass
catches its errors, logs one event and tries again at the next interval.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

from spendgate.config import Settings
from spendgate.gateway.logs import log_event
from spendgate.gateway.metrics import Metrics
from spendgate.ledger.port import SweepResult, SweepStopped
from spendgate.ledger.usage import RetentionResult
from spendgate.pipeline.alerts import log_sweep
from spendgate.pipeline.model import Clock

_DAY_MS = 86_400_000
_SWEEP_BATCH = 100
_LOGGED_ROWS = 10  # of the rows a sweep could not process; the next pass names them again


class MaintainedLedger(Protocol):
    """The two ledger calls upkeep makes; `AdminLedger` has both."""

    async def sweep_expired(self, now: int, batch: int = 100) -> SweepResult: ...

    async def delete_calls_older_than(
        self, days: int, now: int, batch: int = 1_000
    ) -> RetentionResult: ...


class StuckRows(Exception):
    """A sweep went through, but left rows it could not process."""


class Maintenance:
    def __init__(
        self,
        ledger: MaintainedLedger,
        settings: Settings,
        now: Clock,
        logger: logging.Logger,
        metrics: Metrics | None = None,
    ) -> None:
        self._ledger, self._settings, self._now, self._logger = ledger, settings, now, logger
        self._metrics = metrics
        self._retention_due = 0  # epoch ms; the first pass runs it, then once a day

    async def tick(self) -> None:
        """One pass: sweep every expired hold, then retention if a day has passed."""
        await self._guarded("sweep_failed", "sweep", self._sweep)
        if self._now() >= self._retention_due:
            await self._guarded("retention_failed", "retention", self._retain)

    async def run(self, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        """Tick every `ledger.sweep_seconds` until cancelled."""
        interval = self._settings.sweep_ms / 1000
        while True:
            await self.tick()
            await sleep(interval)

    async def _sweep(self) -> None:
        while True:
            try:
                done = await self._ledger.sweep_expired(self._now(), _SWEEP_BATCH)
            except SweepStopped as stopped:  # what it committed is never due again: report it now
                self._report(stopped.done)
                self._report_failed(stopped.done)
                raise stopped.error from None
            self._report(done)
            if len(done.expired) < _SWEEP_BATCH:  # a full batch means more may be waiting
                break
        self._report_failed(done)
        if done.failed:  # the rest of the sweep is done: these stay held and are tried again
            raise StuckRows(f"{len(done.failed)} could not be processed")

    def _report(self, done: SweepResult) -> None:
        log_sweep(done, self._settings.ledger_currency)
        if self._metrics is not None:
            self._metrics.sweeper_expired.inc(len(done.expired))  # each one charged in full

    def _report_failed(self, done: SweepResult) -> None:
        for row in done.failed[:_LOGGED_ROWS]:
            named = {"budget_id" if row.budget else "request_id": row.id}
            log_event(
                self._logger, "sweep_row_failed", logging.ERROR, error_class=row.error, **named
            )

    async def _retain(self) -> None:
        now = self._now()
        await self._ledger.delete_calls_older_than(self._settings.config.ledger.retention_days, now)
        self._retention_due = now + _DAY_MS  # set after success: a failure retries next tick

    async def _guarded(self, event: str, op: str, step: Callable[[], Awaitable[None]]) -> None:
        try:
            await step()
        except Exception as exc:  # the server keeps serving; the next tick tries again
            log_event(self._logger, event, logging.ERROR, reason=type(exc).__name__)
            if self._metrics is not None:
                self._metrics.ledger_errors.inc(op=op)
