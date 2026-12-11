"""What the failover loop (`pipeline.routing.Forwarder`) returns, and how a failed request reads.

Pure values and decisions, no I/O: the result types, and the refusal the client gets when a
request ends without an answer (every candidate tried or cooling, or an error that ends it).
"""

from dataclasses import dataclass, replace
from http import HTTPStatus

from spendgate.core.catalog import Catalog
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.outcomes import Least, Outcome
from spendgate.pipeline.candidates import Cause, Router, Target
from spendgate.pipeline.faults import Fault
from spendgate.pipeline.model import Clock
from spendgate.pipeline.settle import Book, Reading, read_usage, upstream_reading
from spendgate.pipeline.steps import Prepared
from spendgate.pipeline.waiting import Waiting
from spendgate.providers.billing import named_tier, openai_host, promised, reports_usage
from spendgate.providers.port import (
    UNAUTHORIZED_BY_CODE_ONLY,
    CleanRequest,
    Provider,
    UpstreamError,
    UpstreamRequest,
    UpstreamResponse,
)


@dataclass(frozen=True, slots=True)
class Answered:
    """A successful provider answer, already in the client's shape."""

    response: UpstreamResponse


@dataclass(frozen=True, slots=True)
class Failed:
    """The request ended without an answer for the client."""

    refusal: Refusal
    status: int
    should_retry: bool = False
    cool: Cause | None = None  # a charged throttling answer: the loop cools its deployment
    cool_s: int | None = None  # the Retry-After it carried, in seconds
    fault: Fault | None = None  # a catch-all's redacted trace, reported once the call is closed


@dataclass(frozen=True, slots=True)
class Retry:
    """An attempt that was `not_processed`: the loop may fail over."""

    cause: Cause
    retry_after_s: int | None


@dataclass(frozen=True, slots=True)
class Job:
    """Everything the loop needs about one admitted request."""

    request_id: str
    request: CleanRequest
    provider: Provider
    targets: tuple[Target, ...]
    free_statuses: frozenset[int]
    model: str  # catalog id, for events
    waiting: Waiting  # `check` before every attempt: was the call stopped meanwhile?

    @property
    def by_code_only(self) -> bool:
        """Its provider's 401 may answer one request too, so a 401 alone says nothing (ADR-0048)."""
        return self.provider.name in UNAUTHORIZED_BY_CODE_ONLY

    def check_within_hold(self, upstream: UpstreamRequest) -> None:
        """The last check before a send (M-42). Raised before anything left, so the attempt is not
        recorded and the hold is released; our fault, hence `internal_error` with a trace."""
        if len(upstream.body) > self.request.max_sent_bytes:
            raise OutgrewHold


class OutgrewHold(Exception):
    """An adapter's `translate` built a larger body than the one its `render` measured."""


def throttled(provider: str, retry_after_s: int) -> Failed:
    refusal = Refusal(
        ErrorCode.UPSTREAM_THROTTLED,
        "The provider is rate limiting this model; retry later.",
        details={"provider": provider},
        retry_after_seconds=retry_after_s,
    )
    return Failed(refusal, 429, should_retry=True)


def unavailable(provider: str, message: str, status: int, *, retry: bool = False) -> Failed:
    refusal = Refusal(ErrorCode.UPSTREAM_UNAVAILABLE, message, details={"provider": provider})
    return Failed(refusal, status, should_retry=retry)


def exhausted(router: Router, now: Clock, job: Job, book: Book, retries: list[Retry]) -> Failed:
    """Every attempt was not_processed (or none could be made): the hold is released."""
    provider = job.targets[0].provider
    hinted = [r.retry_after_s for r in retries if r.retry_after_s is not None]
    wait = max(hinted) if hinted else router.wait_seconds(job.targets, now())
    if retries:
        if all(r.cause is Cause.QUOTA for r in retries):  # retrying a billing fault is futile
            return unavailable(provider, "The provider could not serve the request.", 502)
        if any(r.cause in (Cause.THROTTLED, Cause.QUOTA) for r in retries):
            return throttled(provider, wait)
        return unavailable(provider, "The provider could not be reached.", 502, retry=True)
    # Nothing was tried: every deployment is cooling or circuit-open.
    if router.all_quota(job.targets):
        book.idle_outcome = Outcome.THROTTLED
        return unavailable(provider, "The provider could not serve the request.", 502)
    if router.all_throttled(job.targets):
        book.idle_outcome = Outcome.THROTTLED
        return throttled(provider, wait)
    book.idle_outcome = Outcome.UNREACHABLE
    refusal = Refusal(
        ErrorCode.UPSTREAM_UNAVAILABLE,
        "Every deployment is temporarily unavailable.",
        details={"provider": provider},
        retry_after_seconds=wait,
    )
    return Failed(refusal, 503, should_retry=True)


def job_for(
    request_id: str, prepared: Prepared, targets: tuple[Target, ...], waiting: Waiting
) -> Job:
    """The loop's view of an admitted request; `promised` takes back what its hosts do not cover."""
    free = promised(prepared.free_statuses, (t.deployment.base_url for t in targets))
    route = prepared.route.catalog_id
    return Job(request_id, prepared.request, prepared.provider, targets, free, route, waiting)


def worth(
    catalog: Catalog, job: Job, book: Book, target: Target, response: UpstreamResponse
) -> tuple[Reading, Least, str | None]:
    """What a complete answer reports, the least it may cost (M-28), and, when it has no usable
    usage, the service tier it names: its hold is charged at that tier, as a stream's (M-46)."""
    usage = job.provider.usage(job.request, response)
    least = job.provider.least(job.request, target.deployment, response)
    host = openai_host(target.deployment.base_url)
    reading = read_usage(catalog, book.pricing.entry, usage, openai_host=host)
    said = response.headers, response.status
    reading = upstream_reading(reading, book.pricing, target.deployment, *said)
    return reading, least, named_tier(response) if reading.cost is None else None


def free_statuses(job: Job, response: UpstreamResponse) -> frozenset[int]:
    """Usage on an error means work was done, so not even a 429 is free then (M-28)."""
    return frozenset() if reports_usage(response) else job.free_statuses


def failure_for(err: UpstreamError, provider: str) -> Failed:
    """The client's view of an answered provider error that did not fail over: it was charged.

    A throttling answer gets here when it is not free: `free_statuses` leaves it out, it reported
    usage, or it came on another status (Bedrock's ThrottlingException on a 400). The SDKs retry a
    429 by default and each retry would be charged again, so they are told not to.
    """
    failed = _failure_for(err, provider)
    busy = err.code is ErrorCode.UPSTREAM_THROTTLED
    if not busy and err.status != HTTPStatus.TOO_MANY_REQUESTS:
        return failed
    failed = replace(failed, should_retry=False)
    if err.status is None or err.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        return failed  # a charged 529 is a 5xx: the breaker counts it
    cause = Cause.THROTTLED if busy else Cause.QUOTA
    # The cooldown is every key's, so only a real 429 may ask for a long one: a throttle on another
    # status cools for the short random draw a 429 without Retry-After gets.
    hint = err.retry_after_seconds if err.status == HTTPStatus.TOO_MANY_REQUESTS else None
    return replace(failed, cool=cause, cool_s=hint)


def _failure_for(err: UpstreamError, provider: str) -> Failed:
    code = err.code
    if code is ErrorCode.INVALID_REQUEST:
        return Failed(Refusal(code, "The provider rejected the request."), 400)
    if code is ErrorCode.REQUEST_TOO_LARGE:
        return Failed(Refusal(code, "The request is too large for the model."), 413)
    if code is ErrorCode.UPSTREAM_THROTTLED:
        return throttled(provider, err.retry_after_seconds or 1)
    if code is ErrorCode.UPSTREAM_UNAVAILABLE:
        return unavailable(provider, "The provider could not serve the request.", 502)
    return Failed(Refusal(ErrorCode.INTERNAL_ERROR, "The provider rejected the gateway."), 500)
