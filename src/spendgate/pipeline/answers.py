"""Pure assembly of the answers the pipeline gives: the finished-call reply and the model list."""

from collections.abc import Mapping

from spendgate.config import Settings
from spendgate.core.errors import ErrorCode, LimitName, Refusal
from spendgate.core.failures import StopReason
from spendgate.core.outcomes import Outcome
from spendgate.core.policy import KeyPolicy, model_allowed
from spendgate.pipeline import replies
from spendgate.pipeline.closing import Call
from spendgate.pipeline.forward_results import Answered, Failed
from spendgate.pipeline.model import Reply
from spendgate.pipeline.settle import Book, Closed

_BAD_GATEWAY, _UNAVAILABLE, _PAYMENT_REQUIRED = 502, 503, 402
_LEDGER_RETRY_SECONDS = 5
LEDGER_DOWN = Refusal(
    ErrorCode.LEDGER_UNAVAILABLE,
    "The ledger is unavailable; try again.",
    retry_after_seconds=_LEDGER_RETRY_SECONDS,
)
INTERNAL = Refusal(ErrorCode.INTERNAL_ERROR, "The gateway failed; the request was not completed.")


def finished_reply(
    call: Call,
    result: Answered | Failed | None,
    closed: Closed,
    relayed: Mapping[str, str] | None = None,
) -> Reply:
    """Step 10: the provider's answer or error, with the cost header the ledger booked."""
    if result is None:  # unreachable: a cancel re-raises before this point
        result = Failed(INTERNAL, 500)
    # The cost header states what the ledger booked; if it took nothing, there is no number.
    charged = closed.cost
    if isinstance(result, Failed):
        return replies.error_reply(
            result.refusal,
            call.inbound.endpoint.shape,
            call.id,
            status=result.status,
            charged=charged,
            should_retry=result.should_retry,
        )
    left = closed.remaining
    room, scope = left or (None, None)
    return replies.success_reply(result.response, call.id, charged, room, scope, relayed)


def stopped(book: Book, reason: StopReason) -> tuple[Outcome, Failed]:
    """How a call the heartbeat stopped while it waited ended, and what its client is told."""
    sent = book.sent
    book.stop_code = reason
    outcome = Outcome.STREAM_BROKEN if sent else Outcome.CANCELLED
    if reason is StopReason.KILL_SWITCH:
        message = "A kill switch was engaged before the provider answered."
        return outcome, Failed(Refusal(ErrorCode.KILL_SWITCH, message), _UNAVAILABLE)
    if reason is StopReason.SESSION_TIME:
        message = "The session's time limit passed before the provider answered."
        details = {"limit": LimitName.TIME.value}
        refusal = Refusal(ErrorCode.SESSION_LIMIT_REACHED, message, None, details)
        return outcome, Failed(refusal, _PAYMENT_REQUIRED)
    if not sent:
        return outcome, Failed(LEDGER_DOWN, _UNAVAILABLE, should_retry=True)
    message = "The call was stopped: the ledger could not confirm that it may go on."
    return outcome, Failed(Refusal(ErrorCode.UPSTREAM_UNAVAILABLE, message), _BAD_GATEWAY)


def listable(settings: Settings, key: KeyPolicy, now: int) -> list[str]:
    """Priced aliases the key may use."""
    names: list[str] = []
    for alias, route in settings.routes.items():
        try:
            route.price(settings.catalog, now)
        except LookupError:
            continue
        if model_allowed(key, alias) or model_allowed(key, route.catalog_id):
            names.append(alias)
    return names
