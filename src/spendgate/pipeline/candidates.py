"""Step 4: the candidate deployments of each alias and their shared cooldown bookkeeping.

Candidates are the deployments of one alias (one catalog id) in config order. `DeploymentHealth`
is the only tracker of cooldown and circuit state; `Shared` adds why a deployment is out (the
`Cause`), which decides how a call that finds nothing to try is refused. The failover loop that
uses this lives in `pipeline.routing`.
"""

import math
import random
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum

from spendgate.config import ResolvedDeployment, Route
from spendgate.core.health import DeploymentHealth, Draw, HealthConfig, Permit
from spendgate.core.verdicts import Verdict
from spendgate.providers.port import (
    AuthMode,
    Deployment,
    UpstreamError,
    has_retry_after,
    retry_after_date_ms,
    retry_after_ms_seconds,
)

_MS = 1000
_MAX_DATE_SECONDS = 86_400  # the same cap as a delta-seconds Retry-After


class Cause(StrEnum):
    THROTTLED = "throttled"
    QUOTA = "quota"  # a free 429 that means the account's quota or billing, not a busy model
    UNREACHABLE = "unreachable"
    FAILING = "failing"


@dataclass(slots=True)
class Shared:
    """Health of one real endpoint, shared by every alias that routes to it."""

    health: DeploymentHealth
    cause: Cause | None = None


@dataclass(frozen=True, slots=True)
class Target:
    label: str  # `<alias>/<index>`: stable, free of secrets, written to the calls table
    provider: str
    deployment: Deployment
    shared: Shared


@dataclass(frozen=True, slots=True)
class Admitted:
    """A target health let this call use. The attempt runs inside `with admitted.permit:`."""

    target: Target
    permit: Permit


class Router:
    """Ordered candidates per alias plus the cooldown bookkeeping."""

    def __init__(
        self, routes: Mapping[str, Route], config: HealthConfig, draw: Draw | None = None
    ) -> None:
        self._config = config
        # Cooldown jitter only, never a secret: a seeded `random.Random(n).randint` in tests.
        draw = self._draw = draw or random.Random().randint  # noqa: S311
        shared: dict[ResolvedDeployment, Shared] = {}
        self._targets: dict[str, tuple[Target, ...]] = {}
        for alias, route in routes.items():
            self._targets[alias] = tuple(
                Target(
                    f"{alias}/{i}",
                    d.provider,
                    _deployment(d),
                    shared.setdefault(d, Shared(DeploymentHealth(config, draw))),
                )
                for i, d in enumerate(route.deployments)
            )

    def targets(self, alias: str) -> tuple[Target, ...]:
        return self._targets[alias]

    def reload(self, routes: Mapping[str, Route]) -> Callable[[], None]:
        """Targets with re-read credentials for the same deployments; the result swaps them in.

        Built now (a mismatch raises before anything changes), swapped later in one assignment,
        so a request admitted then sees either the old targets or the new ones, and a request
        already in flight keeps the targets it took. Health stays per label.
        """
        targets = {
            alias: tuple(
                replace(t, deployment=_deployment(routes[alias].deployments[i]))
                for i, t in enumerate(old)
            )
            for alias, old in self._targets.items()
        }

        def swap() -> None:
            self._targets = targets

        return swap

    def pick(
        self, targets: Iterable[Target], tried: set[str], now: int, *, beside: bool = False
    ) -> Admitted | None:
        """The first untried deployment health allows; with `beside`, also one whose probe has not
        ended. That is the last resort: the call may hang as the probe does, and be charged."""
        for target in targets:
            if target.label not in tried:
                admitted = self.again(target, now, beside=beside)
                if admitted is not None:
                    return admitted
        return None

    def again(self, target: Target, now: int, *, beside: bool = False) -> Admitted | None:
        """This one deployment, if health allows it (a half-open place is taken only here)."""
        permit = target.shared.health.allow(now, beside=beside)
        return Admitted(target, permit) if permit is not None else None

    def cool(
        self,
        admitted: Admitted,
        now: int,
        retry_after_s: int | None,
        cause: Cause,
        *,
        unknown: bool = False,
    ) -> int:
        """Put the deployment into cooldown (honouring Retry-After, capped); returns ms.

        A quota or billing fault will not clear in a moment, and a Retry-After nobody can read
        (`unknown`) may have asked for anything: both cool for the full breaker cooldown, as a
        busy deployment's short no-hint cooldown would only invite futile retries.
        """
        hint = retry_after_s * _MS if retry_after_s is not None else 0
        if cause is Cause.QUOTA or unknown:
            hint = max(hint, self._config.cooldown_ms)
        shared = admitted.target.shared
        cooldown = shared.health.record_throttled(admitted.permit, now, hint)
        shared.cause = cause
        return cooldown

    # A result the tracker ignored (the deployment is cooling, or was since) keeps the cause: a
    # call that started before a 429 and answers after it must not turn the cooldown into an outage.
    def tell(self, admitted: Admitted, verdict: Verdict, now: int, started: int) -> None:
        """What an attempt's end says about its deployment; `SILENT` says nothing (ADR-0043)."""
        shared, permit = admitted.target.shared, admitted.permit
        if verdict is Verdict.BROKEN and shared.health.record_failure(permit, now):
            shared.cause = Cause.FAILING
        elif verdict is Verdict.WORKING and shared.health.record_success(permit, now, started):
            shared.cause = None

    def soonest(self, targets: Iterable[Target], tried: set[str], now: int) -> int | None:
        """Ms until the first untried, busy deployment is back from its cooldown; None if none.

        Only a deployment cooling on a first busy 429 is waited for. Never a quota fault
        (waiting will not fix billing), nor a breaker opened on failures (waiting for it would
        hand its half-open probe to this call, a new way to be charged a 5xx), nor an escalated
        cooldown: that deployment was throttled again on its return, so a herd of waiters would
        only meet it again; callers that arrive after it ends try it instead.
        """
        waits = [
            t.shared.health.retry_after(now)
            for t in targets
            if t.label not in tried and t.shared.cause is Cause.THROTTLED and _first_busy(t)
        ]
        return min((ms for ms in waits if ms > 0), default=None)

    def jitter(self) -> int:
        """A few ms (0 to `throttle_min_ms`) added to each wait, so waiters do not wake at once."""
        return self._draw(0, self._config.throttle_min_ms)

    def wait_seconds(self, targets: Iterable[Target], now: int) -> int:
        """Whole seconds until the soonest deployment may be tried again (at least 1)."""
        waits = [t.shared.health.retry_after(now) for t in targets]
        ms = min(waits, default=0) or self._config.cooldown_ms
        return max(math.ceil(ms / _MS), 1)

    def all_throttled(self, targets: Iterable[Target]) -> bool:
        return all(t.shared.cause in (Cause.THROTTLED, Cause.QUOTA) for t in targets)

    def all_quota(self, targets: Iterable[Target]) -> bool:
        return all(t.shared.cause is Cause.QUOTA for t in targets)


def _first_busy(target: Target) -> bool:
    health = target.shared.health
    return health.busy and not health.escalated


def retry_hint(err: UpstreamError, headers: Mapping[str, str], now: int) -> tuple[int | None, bool]:
    """(Retry-After in seconds, unreadable?) for a free 429 or 529.

    The adapter's delta-seconds win. Otherwise an HTTP-date counts as the seconds until it by
    the injected clock (rounded up, capped at a day; a past date is 0, so the short draw), then a
    valid `retry-after-ms` (rounded up) for adapters that do not read it. A hint header that is
    there but none of these is unreadable: `Router.cool` then uses the full `cooldown_seconds`,
    because it may have asked for anything.
    """
    if err.retry_after_seconds is not None:
        return err.retry_after_seconds, False
    at = retry_after_date_ms(headers)
    if at is not None:
        return min(max(math.ceil((at - now) / _MS), 0), _MAX_DATE_SECONDS), False
    millis = retry_after_ms_seconds(headers)  # Azure's header, sent to adapters that ignore it
    if millis is not None:
        return millis, False
    return None, has_retry_after(headers)


def _deployment(d: ResolvedDeployment) -> Deployment:
    return Deployment(
        d.provider,
        d.base_url,
        d.model,
        AuthMode(d.auth),
        d.region,
        d.api_version,
        d.credential.reveal() if d.credential is not None else "",
        d.ambient,
        d.upstream,
        d.relay_headers,
        d.forward_count_tokens,
    )
