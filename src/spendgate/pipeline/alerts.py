"""Budget warnings: one WARNING record on `spendgate.budget` per transition the ledger reports.

The ledger reports a soft-threshold crossing (once per period), a cap breach (once per crossing)
or a block (once per review flag) in the transaction that made it, so logging what `hold` and
`settle` return needs no deduplication here. The record
carries only budget facts (ids, path, period, amounts): nothing from the request, the key or the
user. The gateway formats `spendgate_fields` as JSON through its allowlist; library mode gets the
same facts in the plain message.
"""

import logging
from collections.abc import Iterable
from datetime import UTC, datetime

from spendgate.core.budgets import BudgetAlert, Period
from spendgate.core.money import Money
from spendgate.ledger.port import SweepResult
from spendgate.pipeline.settle import log_full

BUDGET_LOGGER = "spendgate.budget"
FIELDS_ATTR = "spendgate_fields"  # the record attribute the gateway's JSON formatter reads
_log = logging.getLogger(BUDGET_LOGGER)


def _amount(nano: int, currency: str) -> str:
    return Money(nano, currency).format().rsplit(" ", 1)[0]


def alert_fields(alert: BudgetAlert, currency: str) -> dict[str, object]:
    """The structured fields of one alert; every name is in the gateway's log allowlist."""
    fields: dict[str, object] = {
        "event": alert.kind.value,
        "logger": BUDGET_LOGGER,
        "budget_id": alert.budget_id,
        "scope_path": alert.scope_path,
        "period": alert.period.value,
        "spent": _amount(alert.spent_nano, currency),
        "cap": _amount(alert.cap_nano, currency),
        "currency": currency,
    }
    if alert.session:  # the path is the session's parent: never the key or session id
        fields["scope_kind"] = "session"
    if alert.period is not Period.NONE:  # a lifetime budget has a single period, no start
        start = datetime.fromtimestamp(alert.period_start / 1000, UTC)
        fields["period_start"] = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    return fields


def log_alerts(alerts: Iterable[BudgetAlert], currency: str, logger: logging.Logger = _log) -> None:
    """Emit one WARNING per alert. Never raises: a logging fault must not touch money handling."""
    for alert in alerts:
        try:
            fields = alert_fields(alert, currency)
            text = " ".join(f"{k}={v}" for k, v in fields.items())
            logger.warning("budget %s", text, extra={FIELDS_ATTR: fields})
        except Exception:  # noqa: S112 - the next alert may still log
            continue


def log_sweep(done: SweepResult, currency: str) -> None:
    """What a sweep did to budgets: no request is there to report it. A budget it blocked, and the
    holds that filled a period, as a settlement reports them (M-22)."""
    log_alerts(done.alerts, currency)
    for request_id in done.full:
        log_full(request_id)
