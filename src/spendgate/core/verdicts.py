"""What the end of one upstream attempt says about its deployment (ADR-0043).

A deployment's circuit breaker is shared by every key, so it may only hear what is true for every
caller. `BROKEN`: the provider, the way to it or our credential failed. `WORKING`: it did its part,
even if the answer was "no" to this one request. `SILENT`: the attempt ended for a reason of our own
or the caller's (it was never sent, the client left, the answer it asked for is too big for us),
which is no news about the provider. The tables are total over their enums (a test checks it), so a
new way to end cannot be added without deciding what it says.
"""

from collections.abc import Mapping
from enum import StrEnum

from spendgate.core.failures import AttemptError, CallErrorCode

_OK = 200
_REDIRECT = 300
_CLIENT_ERROR = 400
_UNAUTHORIZED = 401  # about our credential, unless the provider says `by_code_only` (ADR-0048)
_TIMEOUT = 408
_SERVER_ERROR = 500


class Verdict(StrEnum):
    WORKING = "working"
    BROKEN = "broken"
    SILENT = "silent"


ATTEMPT_VERDICTS: Mapping[AttemptError, Verdict] = {
    # Our own connection pool was full, whoever filled it: the provider was never asked.
    AttemptError.POOL_TIMEOUT: Verdict.SILENT,
    # The size of an answer, a line or an event follows what the caller sent or asked for.
    AttemptError.RESPONSE_TOO_LARGE: Verdict.SILENT,
    AttemptError.STREAM_LIMIT_EXCEEDED: Verdict.SILENT,
    # Our code could not handle the answer: a bug of ours that one caller's text may reach.
    AttemptError.RELAY_ERROR: Verdict.SILENT,
    AttemptError.ADAPTER_ERROR: Verdict.SILENT,
    # The way to the provider, or the provider's side of the exchange, failed.
    AttemptError.CONNECT_ERROR: Verdict.BROKEN,
    AttemptError.CONNECT_TIMEOUT: Verdict.BROKEN,
    AttemptError.PROXY_ERROR: Verdict.BROKEN,
    AttemptError.UNSUPPORTED_PROTOCOL: Verdict.BROKEN,
    AttemptError.WRITE_ERROR: Verdict.BROKEN,
    AttemptError.WRITE_TIMEOUT: Verdict.BROKEN,
    AttemptError.READ_ERROR: Verdict.BROKEN,
    AttemptError.READ_TIMEOUT: Verdict.BROKEN,
    AttemptError.CLOSE_ERROR: Verdict.BROKEN,
    AttemptError.REMOTE_PROTOCOL_ERROR: Verdict.BROKEN,
    AttemptError.LOCAL_PROTOCOL_ERROR: Verdict.BROKEN,
    AttemptError.DECODING_ERROR: Verdict.BROKEN,
    AttemptError.TOO_MANY_REDIRECTS: Verdict.BROKEN,
    AttemptError.TRANSPORT_ERROR: Verdict.BROKEN,
    AttemptError.UNEXPECTED_ERROR: Verdict.BROKEN,
    AttemptError.STREAM_MALFORMED: Verdict.BROKEN,
}


def of_status(status: int, *, by_code_only: bool = False) -> Verdict:
    """What a status says by itself: a 5xx, a 408, a 401, or a 1xx or 3xx we never asked for.

    `by_code_only`: the provider also answers 401 about one request (ElevenLabs), so its 401 says
    nothing by itself; only the code the adapter reads can make it count (ADR-0048).
    """
    unexpected = status < _OK or _REDIRECT <= status < _CLIENT_ERROR
    ours = status == _UNAUTHORIZED and not by_code_only
    if unexpected or status >= _SERVER_ERROR or status == _TIMEOUT or ours:
        return Verdict.BROKEN
    return Verdict.WORKING


def of_answer(status: int, *, deployment_fault: bool, by_code_only: bool) -> Verdict:
    """A sent, answered attempt. `deployment_fault` is the adapter's reading of the provider's code.

    Any 4xx without one, a 403 or 404 included, answered this one request: counting it would let
    one key take the deployment away from every other key (ADR-0033). With `by_code_only` a 401 is
    such a 4xx too (T-PRV-01, ADR-0048).
    """
    if deployment_fault:
        return Verdict.BROKEN
    return of_status(status, by_code_only=by_code_only)


def of_error(code: AttemptError, status: int | None = None, *, by_code_only: bool) -> Verdict:
    """An attempt that failed on the wire or in the gateway. A status that says the deployment is
    broken still says it when the body was too big, or our adapter choked on it; without a body
    read, a 401 of a provider that answers 401 about one request too says nothing (ADR-0048)."""
    verdict = ATTEMPT_VERDICTS[code]
    if verdict is not Verdict.SILENT or status is None:
        return verdict
    return (
        Verdict.BROKEN
        if of_status(status, by_code_only=by_code_only) is Verdict.BROKEN
        else verdict
    )


def of_stream(code: CallErrorCode | None) -> Verdict:
    """What the end of a stream adds to its 2xx head, which was an answer and counted as one.

    `BROKEN` takes that answer back: the provider cut or garbled the stream. Every other end (it
    finished, we or its client stopped it, it crossed a limit, our relay raised) adds nothing.
    """
    if isinstance(code, AttemptError):
        return ATTEMPT_VERDICTS[code]
    return Verdict.SILENT
