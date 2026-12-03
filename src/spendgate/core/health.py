"""Deployment health: cooldown and circuit breaker in one tracker.

Time is integer epoch milliseconds throughout, like the rest of ``spendgate.core``.

One ``DeploymentHealth`` per deployment. Pure state: every method takes ``now`` and nothing
sleeps or schedules, so routing simply asks ``allow(now)`` before picking a deployment. The answer
is a ``Permit``, and everything an attempt tells the tracker goes through it (ADR-0043).

closed --(failure share >= threshold over >= min_requests in the window)--> open
closed/half_open --(429)--> open, for Retry-After when given, else a short random interval
open --(breaker cooldown elapsed)--> half_open, which lets exactly one probe through
open --(a 429 cooldown from closed elapsed)--> closed: the provider was busy, not broken
half_open --probe success--> closed;  probe failure --> open again
half_open --(the probe ended and said nothing)--> half_open, with room for the next probe
half_open --(a probe unanswered for cooldown_ms)--> half_open, with room for one more beside it

Breaker defaults follow LiteLLM's: 5 s cooldown, 50 % failures, at least 5 requests. A 429 without
Retry-After cools for only 250 to 500 ms (ADR-0021): one throttled call must not take a busy
deployment away from every other caller for seconds, and the jitter keeps the deployments of one
model from coming back in the same instant. A deployment that throttles again each time it comes
back is a storm in the making, so each such 429 doubles the draw, up to ``cooldown_ms``, until a
success resets it. A busy cooldown keeps the failure window: 429s must not hide 5xx answers from
the breaker.
"""

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from types import TracebackType

_MAX_DOUBLINGS = 16  # far past any cooldown_ms; keeps the shift small

type Draw = Callable[[int, int], int]
"""A random integer in ``[low, high]`` inclusive, like ``random.Random.randint``."""


def _longest(low: int, high: int) -> int:
    """The default ``Draw``: deterministic (core holds no entropy source); routing injects one."""
    return max(low, high)


class HealthState(StrEnum):
    """Breaker states."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True, slots=True)
class HealthConfig:
    """Breaker tuning; ``max_cooldown_ms`` stops a hostile Retry-After parking a deployment."""

    cooldown_ms: int = 5_000  # breaker opens only; a 429 uses the throttle bounds or Retry-After
    failure_threshold_pct: int = 50
    min_requests: int = 5
    window_ms: int = 60_000
    max_cooldown_ms: int = 300_000
    throttle_min_ms: int = 250
    throttle_max_ms: int = 500


@dataclass(slots=True)
class Result:
    """One attempt's entry in the failure window."""

    at: int
    ok: bool
    counted: bool = True  # until it leaves the window, or its stream is cut (a failure of its own)


class Permit:
    """One admitted call: perhaps the half-open place, and one entry in the failure window.

    The attempt runs inside ``with permit:``. Leaving that block gives the half-open place back,
    whatever ended it (a return, an exception, a cancel), so no ending has to remember to. Saying
    nothing is allowed. A stream speaks at its head, like any other answer; if the provider breaks
    it later, that entry is withdrawn for a failure dated then, so it is never counted twice.
    """

    __slots__ = ("_health", "epoch", "result", "sent", "told")

    def __init__(self, health: "DeploymentHealth") -> None:
        self._health, self.epoch, self.told = health, health.epoch, False
        self.result: Result | None = None  # the success it may still take back
        self.sent = False  # set when the request goes out: only then was a place really used

    def __enter__(self) -> "Permit":
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        exc: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self._health.leave(self)


class DeploymentHealth:
    """Cooldown plus circuit breaker for one deployment."""

    def __init__(self, config: HealthConfig | None = None, draw: Draw = _longest) -> None:
        self._config = config or HealthConfig()
        self._draw = draw
        self._state = HealthState.CLOSED
        self._results: deque[Result] = deque()
        self._good = self._bad = 0  # how many of them are counted, by result
        self._open_until = 0
        self.epoch = 0  # counts breaker trips: a failure from before the latest one is old news
        self._probe: Permit | None = None  # the half-open place, and the call that decides
        self._placed_at: int | None = None  # when half-open last let a call through
        self._placed: Permit | None = None  # and which one
        self._busy_only = False  # open only because of 429s from closed: no probe needed after
        self._streak = 0  # busy cooldowns in a row with no success in between
        self._tripped_at = 0  # when the latest busy cooldown started

    @property
    def state(self) -> HealthState:
        """Current state (``open`` stays reported until ``allow`` moves it to half-open)."""
        return self._state

    def allow(self, now: int, *, beside: bool = True) -> Permit | None:
        """A permit to use this deployment, or None. Half-open gives out one at a time, and with
        ``beside`` one more each cooldown while the probe has not ended."""
        self._expire(now)
        if self._state is HealthState.OPEN:
            return None
        permit = Permit(self)
        if self._state is HealthState.HALF_OPEN:
            if self._probe is None:
                self._probe = permit
            elif not beside or self._place_taken(now):
                return None
            # Else the probe is slow, hung or lost: one more beside it, at the pace at which a
            # failing deployment is probed anyway, so an attempt that never ends blocks nobody.
            self._placed_at, self._placed = now, permit
        return permit

    def leave(self, permit: Permit) -> None:
        """The attempt is over, however it ended: the half-open place is free if it held it. So is
        the place beside a probe if nothing was sent, unless a later call has taken it since."""
        if self._probe is permit:
            self._probe = None
        elif self._placed is permit and not permit.sent:
            self._placed_at = None

    def _place_taken(self, now: int) -> bool:
        """A call was let through less than a cooldown ago (a clock set back frees the place)."""
        at = self._placed_at
        return at is not None and 0 <= now - at < self._config.cooldown_ms

    @property
    def busy(self) -> bool:
        """Cooling only because the provider was busy (a 429 from closed): worth waiting for."""
        return self._state is HealthState.OPEN and self._busy_only

    @property
    def escalated(self) -> bool:
        """A busy cooldown that already doubled: the deployment came back and was throttled."""
        return self.busy and self._streak > 1

    def retry_after(self, now: int) -> int:
        """Milliseconds until the next attempt may be admitted (0 when allowed or probing)."""
        if self._state is HealthState.OPEN:
            return min(max(self._open_until - now, 0), self._config.max_cooldown_ms)
        return 0

    def record_success(self, permit: Permit, now: int, started: int | None = None) -> bool:
        """The provider answered (for a stream: its head); in half-open that closes the breaker.
        False: ignored (the breaker is open, or this attempt has spoken already).

        An answer is news about now, so one to a call from before a trip counts in half-open too.
        Only a call that ``started`` at or after the latest busy trip resets the escalation: one
        sent before the provider began throttling says nothing about whether it has stopped.
        """
        self._expire_busy(now)
        first, permit.told = not permit.told, True
        if not first or self._state is HealthState.OPEN:
            return False
        if self._state is HealthState.HALF_OPEN:
            self._state, self._probe = HealthState.CLOSED, None
            self._forget()
        permit.result = self._add(now, ok=True)
        if started is None or started >= self._tripped_at:
            self._streak = 0
        return True

    def record_failure(self, permit: Permit, now: int) -> bool:
        """The attempt failed (5xx, timeout, connection error, a stream cut); may open the breaker.

        A success the attempt already had is withdrawn. False: ignored (the breaker is open, or is
        half-open and the attempt is from before it opened, or the attempt has failed already).
        """
        self._expire_busy(now)
        answered, permit.result = permit.result, None
        if permit.told and answered is None:
            return False
        permit.told = True
        if answered is not None:
            self._uncount(answered)
        # A call from before the trip must not undo the probe, but once the breaker has closed a
        # provider that still fails those calls is failing now.
        stale = permit.epoch != self.epoch
        if self._state is HealthState.OPEN or (stale and self._state is HealthState.HALF_OPEN):
            return False
        self._add(now, ok=False)  # dated now: a stream is bad when it breaks, not when it began
        # The probe decides alone. A call let through beside a slow one does not: whoever sends it
        # could otherwise reopen the breaker while a healthy probe is still being answered.
        if permit is self._probe or self._should_trip():
            self._trip(now, self._config.cooldown_ms)
        return True

    def record_throttled(self, permit: Permit, now: int, retry_after_ms: int | None = None) -> int:
        """A 429: cool down at once; returns the cooldown it asked for, in ms (capped).

        Retry-After is honoured as given (up to ``max_cooldown_ms``); without one, or with a
        shorter one, the cooldown is a random draw between the throttle bounds, doubled for each
        earlier busy cooldown with no success since (at most ``cooldown_ms``). Only a 429 that
        starts a cooldown escalates; one that lands while cooling extends it. A stale permit's 429
        counts too: what it asks for is about now, whenever the call was admitted.
        """
        permit.told = True
        self._expire_busy(now)
        c = self._config
        streak = self._streak - 1 if self.busy else self._streak  # an extension adds no doubling
        doublings = min(max(streak, 0), _MAX_DOUBLINGS)
        short = min(self._draw(c.throttle_min_ms, c.throttle_max_ms) << doublings, c.cooldown_ms)
        wanted = self._capped(max(retry_after_ms or 0, short))
        if self._state is HealthState.OPEN:  # extend, never shorten; a breaker open stays one
            self._open_until = max(self._open_until, now + wanted)
        elif self._state is HealthState.CLOSED:  # busy: keep the failure window, no probe after
            self._state, self._open_until = HealthState.OPEN, now + wanted
            self._busy_only = True
            self._streak, self._tripped_at = self._streak + 1, now
        else:  # a throttled probe still owes its probe
            self._trip(now, wanted)
        return wanted

    def _expire(self, now: int) -> None:
        """An elapsed cooldown: a busy one ends closed, a breaker one in half-open (one probe)."""
        if self._state is not HealthState.OPEN:
            return
        # No cooldown is longer than this, so one that looks longer is a clock that was set back.
        self._open_until = min(self._open_until, now + self._config.max_cooldown_ms)
        if now >= self._open_until:
            self._state = HealthState.CLOSED if self._busy_only else HealthState.HALF_OPEN

    def _expire_busy(self, now: int) -> None:
        """A result may end an elapsed busy cooldown; a breaker open waits for its probe in
        ``allow``, so a stale late success can never close it."""
        if self._busy_only:
            self._expire(now)

    def _capped(self, duration_ms: int) -> int:
        return min(duration_ms, self._config.max_cooldown_ms)

    def _trip(self, now: int, duration_ms: int) -> None:
        self._state = HealthState.OPEN
        self._open_until = now + duration_ms
        self._probe = None
        self.epoch += 1
        self._busy_only = False
        self._forget()

    def _add(self, now: int, *, ok: bool) -> Result:
        result = Result(now, ok)
        self._results.append(result)
        self._good, self._bad = self._good + ok, self._bad + (not ok)
        cutoff = now - self._config.window_ms
        while self._results[0].at <= cutoff:
            self._uncount(self._results.popleft())
        return result

    def _uncount(self, result: Result) -> None:
        if result.counted:
            result.counted = False
            self._good, self._bad = self._good - result.ok, self._bad - (not result.ok)

    def _forget(self) -> None:
        while self._results:
            self._uncount(self._results.popleft())

    def _should_trip(self) -> bool:
        total = self._good + self._bad
        if total < self._config.min_requests:
            return False
        return self._bad * 100 >= self._config.failure_threshold_pct * total
