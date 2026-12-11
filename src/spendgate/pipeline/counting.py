"""`POST /v1/messages/count_tokens`: a free count, relayed, never held or charged (M-53, ADR-0062).

Anthropic does not bill token counting, so nothing here reaches a price, a hold or a charge. The
call is admitted as a message would be up to its pricing: the key, the model and its route, the
labels and session header, a catalog entry whose mode serves messages, and the adapter's allowlist.
The kill switches and disabled scopes are read as a hold reads them, and the key's request rate and
concurrency limits apply (its token rate does not: a count produces no tokens). One deployment is
asked, the first one not cooling; its answer changes no breaker. A count is relayed only when the
answer carries one: every failure is an error, never a made-up number.
"""

import asyncio
import contextlib
from dataclasses import replace

from spendgate.config import Route, Settings
from spendgate.core.catalog import ModelNotPriced
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.estimate import RequestKind
from spendgate.core.modes import serves
from spendgate.core.money import Money
from spendgate.core.policy import Limits
from spendgate.core.sent import max_sent_bytes
from spendgate.ledger.key_types import Principal
from spendgate.ledger.port import Refused, StopQuery
from spendgate.pipeline import replies, steps
from spendgate.pipeline.answers import INTERNAL, LEDGER_DOWN
from spendgate.pipeline.assembly import Parts
from spendgate.pipeline.candidates import Target
from spendgate.pipeline.forward_results import Failed, failure_for, unavailable
from spendgate.pipeline.model import Inbound, Reply
from spendgate.pipeline.transport import SendError, exchange
from spendgate.providers.port import CleanRequest, Provider, Untranslatable, count_of, load_json

# A count is a few dozen bytes; a larger answer is not one.
_MAX_ANSWER_BYTES = 64 * 1024
_TOO_LARGE = Refusal(
    ErrorCode.REQUEST_TOO_LARGE, "The request grows too large for the provider's format."
)


class Counter:
    """Serves count_tokens for a `Pipeline`, from the parts the pipeline was built with."""

    def __init__(self, parts: Parts) -> None:
        self._ledger, self._providers, self._router = parts.ledger, parts.providers, parts.router
        self._sender, self._store, self._now = parts.sender, parts.limits, parts.now
        self._max_s = parts.max_request_s
        self._ledger_s = parts.holder.seconds  # a hold's bound on the ledger, for the same reads

    async def count(
        self, settings: Settings, inbound: Inbound, rid: str, who: Principal
    ) -> Reply | Refusal:
        """The provider's count, or why not; a `Refusal` is answered by the pipeline."""
        try:
            return await self._count(settings, inbound, rid, who)
        except Exception:  # nothing is held: refuse rather than answer with a 500 trace
            return INTERNAL

    async def _count(
        self, settings: Settings, inbound: Inbound, rid: str, who: Principal
    ) -> Reply | Refusal:
        now = self._now()
        routed = steps.route_call(settings, inbound, who.policy, now)
        if isinstance(routed, Refusal):
            return routed
        checked = self._checked(settings, inbound, routed, now)
        if isinstance(checked, Refusal):
            return checked
        provider, clean = checked
        targets = self._router.targets(routed.route.alias)
        if (stop := await self._stopped(settings, who, routed.route, targets)) is not None:
            return stop
        limits = steps.key_limits(routed.plan.limits, settings)
        admit = await steps.admit_limits(
            self._store, who.key_id, Limits(limits.rpm, None, limits.max_concurrent), 1, now
        )
        if isinstance(admit, Refusal):
            return admit
        try:
            return await self._send(settings, provider, clean, targets, rid)
        finally:  # the rate stays counted for its window, as a sent message's does
            if admit is not None:
                with contextlib.suppress(Exception):
                    await self._store.complete(admit)

    def _checked(
        self, settings: Settings, inbound: Inbound, routed: steps.Routed, now: int
    ) -> tuple[Provider, CleanRequest] | Refusal:
        """The allowlisted request with its rendered body, as `steps.prepare` builds a message's."""
        route = routed.route
        try:
            entry = route.price(settings.catalog, now)
        except ModelNotPriced as exc:
            return exc.refusal()
        if not serves(entry.mode, RequestKind.MESSAGES):
            message = f"Model {routed.name} does not serve {inbound.endpoint.path}."
            return Refusal(ErrorCode.INVALID_REQUEST, message, "model")
        provider = self._providers[route.catalog_id.partition("/")[0]]
        headers = {k: v for k, v in inbound.headers.items() if k not in steps.SECRET_HEADERS}
        # A count prices nothing, so a cache mark costs nothing here either.
        clean = CleanRequest(
            inbound.endpoint.path,
            routed.name,
            dict(inbound.body),
            headers=headers,
            cache_write_priced=True,
            cache_write_one_hour=True,
        )
        if (refusal := provider.validate(clean)) is not None:
            return refusal
        try:
            wire = provider.render(clean).wire
        except Untranslatable as refused:
            return refused.refusal
        if len(wire) > max_sent_bytes(inbound.size):
            return _TOO_LARGE
        return provider, replace(clean, wire=wire)

    async def _stopped(
        self, settings: Settings, who: Principal, route: Route, targets: tuple[Target, ...]
    ) -> Refusal | None:
        """What would stop a message to the same route: a kill switch or a disabled scope."""
        providers = tuple(sorted({t.provider for t in targets}))
        keys = steps.route_keys(settings.routes, route.catalog_id)
        query = StopQuery(who.policy, route.catalog_id, providers, keys)
        try:
            async with asyncio.timeout(self._ledger_s):
                stopped = await self._ledger.stopped(query)
        except Exception:  # nobody can say that the call may run: fail closed
            return LEDGER_DOWN
        return stopped.refusal if isinstance(stopped, Refused) else None

    async def _send(
        self,
        settings: Settings,
        provider: Provider,
        clean: CleanRequest,
        targets: tuple[Target, ...],
        rid: str,
    ) -> Reply:
        zero = Money.zero(settings.ledger_currency)
        now = self._now()
        target = next((t for t in targets if t.shared.health.retry_after(now) == 0), None)
        if target is None:
            refusal = Refusal(
                ErrorCode.UPSTREAM_UNAVAILABLE, "Every deployment is temporarily unavailable."
            )
            return _failed(Failed(refusal, 503, should_retry=True), rid, zero)
        try:
            async with asyncio.timeout(self._max_s):
                await provider.prepare(target.deployment)
                upstream = provider.translate(clean, target.deployment)
                answer = await exchange(self._sender, upstream, max_bytes=_MAX_ANSWER_BYTES)
        except (SendError, TimeoutError) as exc:
            timeout = isinstance(exc, TimeoutError) or exc.failure.timeout
            message = "The provider timed out." if timeout else "The provider connection failed."
            return _failed(unavailable(provider.name, message, 504 if timeout else 502), rid, zero)
        if not 200 <= answer.status < 300:  # noqa: PLR2004 - only a 2xx carries a count
            return _failed(failure_for(provider.error(answer), provider.name), rid, zero)
        data = load_json(answer.body)
        if not isinstance(data, dict) or count_of(data.get("input_tokens")) is None:
            unread = unavailable(provider.name, "The provider answer could not be read.", 502)
            return _failed(unread, rid, zero)
        return replies.success_reply(answer, rid, zero)


def _failed(failed: Failed, rid: str, zero: Money) -> Reply:
    return replies.error_reply(
        failed.refusal,
        "anthropic",
        rid,
        status=failed.status,
        charged=zero,
        should_retry=failed.should_retry,
    )
