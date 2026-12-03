"""A half-open probe (T-BRK, ADR-0043) that the provider throttles, and is charged for it (M-28).

A charged throttle cools its deployment as a free one does, inside the attempt's permit, and tells
the breaker nothing else. So a probe that meets one trips the breaker again: it does not close it,
puts nothing in the failure window, keeps the busy streak, gives its place back, and the next
cooldown again lets one probe through.
"""

import pytest

from spendgate.core.health import HealthState
from tests.integration.harness import CHAT, async_test
from tests.integration.test_breaker_streams import BUFFERED, half_open
from tests.integration.test_breaker_with_the_ledger_rules import gateway, health_of, heard

THROTTLED: dict[str, object] = BUFFERED | {"messages": [{"role": "user", "content": "429"}]}
CHARGED = "providers:\n  openai: {free_statuses: []}\n"


@pytest.mark.parametrize("override", [CHARGED, ""], ids=["charged", "free"])
@async_test
async def test_t_brk_01_m28_a_throttled_probe_trips_again_to_one_probe(
    tmp_path: object, override: str
) -> None:
    async with gateway(tmp_path, catalog_override=override) as (s, up, _):  # type: ignore[arg-type]
        await half_open(s, up)
        health = health_of(s)
        health._streak = 2  # two busy cooldowns before: an answer would have reset it
        before, _ = await s.totals()  # the failures that opened it were charged
        answer = await s.post(CHAT, THROTTLED)
        assert answer.status_code == 429
        attempt = s.observer.attempts[-1]
        assert attempt.status == 429 and attempt.cooldown_ms
        spent, held = await s.totals()
        spent -= before
        if override:  # charged: the hold, never retried
            assert answer.headers["x-should-retry"] == "false"
            assert not attempt.not_processed and spent > 0 and held == 0
        else:
            assert attempt.not_processed and (spent, held) == (0, 0)
        assert health.state is HealthState.OPEN and not health.busy
        assert heard(s) == (0, 0) and health._streak == 2
        assert health._probe is None  # the place was given back
        s.clock.advance(ms=health.retry_after(s.clock.now()))
        probe = health.allow(s.clock.now(), beside=False)
        assert probe is not None and health_of(s).state is HealthState.HALF_OPEN
        assert health.allow(s.clock.now(), beside=False) is None  # one probe
        health.leave(probe)
