"""Structured JSON call logs with an allowlist redaction guard.

One JSON line per call. The guard is an allowlist, not a denylist: a field nobody has
reviewed (a prompt, a header, a secret pasted into an exception message) is dropped, not
scrubbed. String values are also checked for key-secret shapes as a second net.
"""

import json
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime

from spendgate.core.money import Money
from spendgate.core.outcomes import Outcome
from spendgate.ledger.port import AttemptRecord
from spendgate.pipeline.alerts import BUDGET_LOGGER, FIELDS_ATTR
from spendgate.pipeline.faults import InternalEvent

# The only fields that may reach a log line. Adding one is a reviewed change.
ALLOWED_FIELDS: frozenset[str] = frozenset(
    {
        "event", "request_id", "key_prefix", "scope_path", "model", "deployment", "outcome",
        "input_tokens", "output_tokens", "cached_tokens", "cost", "currency", "latency_ms",
        "ttft_ms", "status", "http_status", "reason", "level", "ts", "logger",
        "where", "error_class", "frames", "charged",
        # What an `upstream: litellm` deployment's headers said (ADR-0063), cleaned at read.
        "cache_hit", "upstream_model_id", "upstream_cost",
        "job",  # which background job failed (`background_job_failed`)
        "provider",  # a token count's deployment provider (`count`, M-53)
        # Budget warnings (pipeline.alerts): budget facts only, never request or key data.
        "budget_id", "period", "period_start", "spent", "cap", "scope_kind",
        # Secret reloads (SIGHUP): comma-separated config paths, never a value.
        "reloaded", "changed",
        # Refused admin requests (gateway.admin_refusals): a route template, never a raw path;
        # a presented key's public prefix or a key id, never a token.
        "method", "route", "client", "presented_prefix", "key_id", "required_scope",
        "suppressed",
    }
)  # fmt: skip

# Provider-style and spendgate-style secrets: sg-..., sk-..., Bearer tokens.
# Hyphen only: key secrets are sg-/sga-/sk-; request ids (sg_req_...) must stay in the logs.
_SECRET_SHAPE = re.compile(r"(?i)\b(?:sga?|sk)-[a-z0-9_-]{8,}|bearer\s+\S+")
KEY_PREFIX_LEN = 8
_EXTRA_ATTR = FIELDS_ATTR
LOGGER_NAME = "spendgate.call"
INTERNAL_EVENT = "spendgate.internal"


def secret_shaped(value: str) -> bool:
    """Whether `value` looks like a key secret or a bearer token (also used for span attributes)."""
    return _SECRET_SHAPE.search(value) is not None


def redact(fields: Mapping[str, object]) -> dict[str, object]:
    """Keep allowlisted, scalar, secret-free fields; drop everything else."""
    kept: dict[str, object] = {}
    for name, value in fields.items():
        if name not in ALLOWED_FIELDS:
            continue
        if not isinstance(value, str | int | float | bool | None):
            continue
        if isinstance(value, str) and secret_shaped(value):
            continue
        kept[name] = value
    return kept


class JsonFormatter(logging.Formatter):
    """Formats only the allowlisted structured fields; the free-text message is never used."""

    def format(self, record: logging.LogRecord) -> str:
        raw = getattr(record, _EXTRA_ATTR, None)
        fields: dict[str, object] = dict(raw) if isinstance(raw, Mapping) else {}
        fields.setdefault("ts", datetime.fromtimestamp(record.created, UTC).isoformat())
        fields.setdefault("level", record.levelname)
        # record.getMessage() and exc_info are deliberately not emitted: they may hold bodies.
        return json.dumps(redact(fields), sort_keys=True, separators=(",", ":"))


def log_event(
    logger: logging.Logger, event: str, level: int = logging.INFO, **fields: object
) -> None:
    """Emit one structured event; unknown fields are dropped by the formatter's guard."""
    logger.log(level, event, extra={_EXTRA_ATTR: {"event": event, **fields}})


def log_call(  # noqa: PLR0913 - the documented call-log fields, all keyword-only
    logger: logging.Logger,
    *,
    request_id: str,
    key_prefix_: str,
    scope_path: str,
    model: str,
    deployment: str,
    outcome: Outcome,
    input_tokens: int,
    output_tokens: int,
    cost: Money,
    latency_ms: float,
    ttft_ms: float | None = None,
    cached_tokens: int = 0,
    http_status: int | None = None,
    last: AttemptRecord | None = None,
) -> None:
    """The one-line record of a finished call (cost as a decimal string plus currency), with the
    last attempt's upstream facts (ADR-0063): the stated cost is in USD, never charged."""
    amount = cost.format().rsplit(" ", 1)[0]
    stated = None if last is None else last.upstream_cost_nano
    log_event(
        logger,
        "call",
        request_id=request_id,
        key_prefix=key_prefix_[:KEY_PREFIX_LEN],
        scope_path=scope_path,
        model=model,
        deployment=deployment,
        outcome=outcome.value,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        cost=amount,
        currency=cost.currency,
        latency_ms=latency_ms,
        ttft_ms=ttft_ms,
        http_status=http_status,
        cache_hit=last is not None and last.cache_hit,
        upstream_model_id=None if last is None else last.upstream_model_id,
        upstream_cost=None if stated is None else Money(stated, "USD").format().split(" ")[0],
    )


def log_internal(logger: logging.Logger, event: InternalEvent) -> None:
    """A catch-all's redacted trace: class and frames only, never the exception's message."""
    fault = event.fault
    log_event(
        logger,
        INTERNAL_EVENT,
        logging.ERROR,
        request_id=event.request_id,
        where=fault.where,
        error_class=fault.error_class,
        frames=fault.frames_text,
        charged=event.charged,
    )


def configure_json_logging(stream: logging.Handler | None = None) -> logging.Logger:
    """Attach the JSON formatter to the call and budget loggers (idempotent); return the first."""
    handler = stream or logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    for name in (BUDGET_LOGGER, LOGGER_NAME):
        logger = logging.getLogger(name)
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logging.getLogger(LOGGER_NAME)
